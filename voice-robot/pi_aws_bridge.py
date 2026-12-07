"""Loopback-only browser access to the IAM-authenticated AWS conversation API."""
import argparse
import json
import ssl
import subprocess
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryFile
from threading import Lock
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


CONTENT_TYPES = {
    "/": "text/html; charset=utf-8",
    "/aws-voice": "text/html; charset=utf-8",
    "/aws-voice/fast": "text/html; charset=utf-8",
    "/voice.js": "text/javascript; charset=utf-8",
    "/recorder.js": "text/javascript; charset=utf-8",
    "/voices": "application/json; charset=utf-8",
}


class CloudBridge:
    def __init__(self, config_path):
        config = json.loads(config_path.read_text())
        self.config = config
        self.function = config["function_url"].rstrip("/")
        self.tls = ssl.create_default_context()
        self.tls.load_cert_chain(config_path.parent / "device.crt", config_path.parent / "device.key")
        self.temporary_credentials = None
        self.lock = Lock()

    def credentials(self):
        with self.lock:
            current = self.temporary_credentials
            if current and datetime.fromisoformat(current["expiration"]) > datetime.now(timezone.utc) + timedelta(minutes=1):
                return current
            role_url = f"https://{self.config['credential_endpoint']}/role-aliases/{self.config['alias']}/credentials"
            request = Request(role_url, headers={"x-amzn-iot-thingname": self.config["thing"]})
            with urlopen(request, context=self.tls, timeout=8) as response:
                self.temporary_credentials = json.load(response)["credentials"]
            return self.temporary_credentials

    def call(self, path, body=None):
        token = self.credentials()
        secret = f"{token['accessKeyId']}:{token['secretAccessKey']}"
        # Give curl credentials on a private descriptor, never on the command line.
        settings = [
            f"user = {json.dumps(secret)}",
            f"header = {json.dumps('x-amz-security-token: ' + token['sessionToken'])}",
        ]
        if body is not None:
            settings.extend(['header = "Content-Type: application/json"', 'data-binary = "@-"'])
        with TemporaryFile() as private_config:
            private_config.write(("\n".join(settings) + "\n").encode())
            private_config.seek(0)
            descriptor = private_config.fileno()
            result = subprocess.run(
                [
                    "/usr/bin/curl", "-q", "--config", f"/proc/self/fd/{descriptor}",
                    "--aws-sigv4", f"aws:amz:{self.config['region']}:lambda",
                    "--connect-timeout", "6", "--max-time", "39", "--silent", "--show-error",
                    "--write-out", "\n%{http_code}", self.function + path,
                ],
                input=body if body is not None else b"", capture_output=True, pass_fds=(descriptor,),
                check=True, timeout=41,
            )
        payload, status = result.stdout.rsplit(b"\n", 1)
        return int(status), payload


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--port", type=int, default=18997)
    args = parser.parse_args()
    bridge = CloudBridge(args.config)
    allowed_hosts = {f"localhost:{args.port}", f"127.0.0.1:{args.port}"}

    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, payload, content_type="application/json; charset=utf-8"):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def forward(self, path, content_type, body=None):
            try:
                status, content = bridge.call(path, body)
                self.reply(status, content, content_type if status < 400 else "application/json; charset=utf-8")
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
                print("AWS bridge error:", type(error).__name__, flush=True)
                self.reply(502, json.dumps({"error": "AWSに接続できませんでした。"}).encode())

        def do_GET(self):
            path = urlsplit(self.path).path
            if self.headers.get("Host") not in allowed_hosts or path not in CONTENT_TYPES:
                self.send_error(404)
                return
            self.forward(path, CONTENT_TYPES[path])

        def do_POST(self):
            path = urlsplit(self.path).path
            host = self.headers.get("Host")
            if host not in allowed_hosts or self.headers.get("Origin") != f"http://{host}":
                self.send_error(403)
                return
            if path not in {"/turn", "/line-summary"}:
                self.send_error(404)
                return
            try:
                length = int(self.headers.get("Content-Length", 0))
            except ValueError:
                length = 0
            if not 0 < length <= 600_000 or self.headers.get_content_type() != "application/json":
                self.reply(400, json.dumps({"error": "送信データを読み取れませんでした。"}).encode())
                return
            self.forward(path, "application/json; charset=utf-8", self.rfile.read(length))

        def log_message(self, *_args):
            pass

    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()

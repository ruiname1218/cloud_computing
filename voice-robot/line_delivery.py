import json
import os
import re
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import UUID


SUMMARY_EVENT = "summary_approved"
SUMMARY_TOPIC = "cc26/voice-robot/line-summary"
TOKEN_PARAMETER = "/cc26/voice-robot/line-channel-access-token"


@dataclass(frozen=True)
class LineConfig:
    token: str
    recipient: str | None

    @classmethod
    def read(cls, path, *, broadcast=False):
        lines = path.read_text().strip().splitlines()
        if broadcast:
            if len(lines) != 1 or not lines[0].strip():
                raise ValueError("Broadcast mode requires a file containing only the LINE access token.")
            return cls(lines[0].strip(), None)
        if len(lines) != 2 or not lines[0].strip() or not re.fullmatch(r"U[0-9a-f]{32}", lines[1].strip()):
            raise ValueError("Expected a LINE access token and user ID on two separate lines.")
        return cls(lines[0].strip(), lines[1].strip())


def line_request(url, token, data=None, headers=None):
    request = Request(url, data=data, headers=headers or {})
    request.add_unredirected_header("Authorization", f"Bearer {token}")
    return request


def push_line_message(config, text, retry_key):
    delivery = "broadcast" if config.recipient is None else "push"
    payload = {"messages": [{"type": "text", "text": text[:4500]}]}
    if config.recipient is not None:
        payload["to"] = config.recipient
    request = line_request(
        f"https://api.line.me/v2/bot/message/{delivery}",
        config.token,
        json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        {"Content-Type": "application/json", "X-Line-Retry-Key": str(retry_key)},
    )
    for attempt in range(2):
        try:
            with urlopen(request, timeout=8):
                return
        except HTTPError as error:
            # LINE returns 409 when it accepted an earlier request with the same key.
            if error.code == 409 and error.headers.get("X-Line-Accepted-Request-Id"):
                return
            if error.code < 500 or attempt:
                raise
        except (URLError, TimeoutError):
            if attempt:
                raise


def lambda_handler(event, context):
    if event.get("event_type") != SUMMARY_EVENT:
        raise ValueError("Unexpected notification event.")
    notification_id = UUID(event["notification_id"])
    summary = event.get("summary")
    if notification_id.version != 4 or not isinstance(summary, str) or not summary.strip():
        raise ValueError("Missing a valid notification ID or summary.")

    import boto3

    parameter = boto3.client("ssm").get_parameter(
        Name=os.environ["LINE_TOKEN_PARAMETER"], WithDecryption=True,
    )
    token = parameter["Parameter"]["Value"]
    if event.get("dry_run") is True:
        # Read-only test of the AWS-to-LINE connection. No notification is sent.
        with urlopen(line_request("https://api.line.me/v2/bot/info", token), timeout=8) as response:
            bot = json.load(response)
        print(f"line_dry_run_ok id={notification_id}", flush=True)
        return {"verified": True, "bot": bot.get("displayName")}

    push_line_message(LineConfig(token, None), f"会話の要約\n\n{summary.strip()}", notification_id)
    print(f"line_broadcast_ok id={notification_id}", flush=True)
    return {"sent": True}

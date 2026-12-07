import asyncio
import base64
import binascii
import json
import os
from functools import lru_cache, partial
from uuid import UUID

import boto3
from botocore.config import Config

from aws_conversation import (
    CHUNK_BYTES, DEFAULT_FISH_VOICE, MAX_BYTES, POLLY_VOICE, STATIC, VOICE_PROFILES,
    open_fish_voice, open_polly_voice, reply, result_payload, speak, summarize_for_line, transcribe,
)
from line_delivery import SUMMARY_EVENT, SUMMARY_TOPIC


STATIC_ROUTES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/aws-voice": ("index.html", "text/html; charset=utf-8"),
    "/aws-voice/fast": ("index.html", "text/html; charset=utf-8"),
    "/voice.js": ("voice.js", "text/javascript; charset=utf-8"),
    "/recorder.js": ("recorder.js", "text/javascript; charset=utf-8"),
}
AWS_CONFIG = Config(connect_timeout=5, read_timeout=15, retries={"total_max_attempts": 1})


@lru_cache
def aws_client(service):
    endpoint = os.environ["IOT_DATA_URL"] if service == "iot-data" else None
    return boto3.client(service, endpoint_url=endpoint, config=AWS_CONFIG)


def response(status, value, content_type="application/json; charset=utf-8"):
    return {
        "statusCode": status,
        "headers": {
            "Content-Type": content_type,
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
        "body": json.dumps(value, ensure_ascii=False) if content_type.startswith("application/json") else value,
    }


def exchange_pairs(turns):
    if not isinstance(turns, list):
        raise ValueError
    result = []
    for exchange in turns:
        prompt, answer = exchange["prompt"], exchange["answer"]
        if not isinstance(prompt, str) or not isinstance(answer, str) or not prompt.strip() or not answer.strip():
            raise ValueError
        result.append({"prompt": prompt[:3000], "answer": answer[:1000]})
    return result


def conversation_turn(data):
    voice_id = data.get("voice") or DEFAULT_FISH_VOICE
    if voice_id not in VOICE_PROFILES:
        raise ValueError
    pcm = base64.b64decode(data["pcm"], validate=True)
    if len(pcm) < CHUNK_BYTES or len(pcm) > MAX_BYTES or len(pcm) % 2:
        raise ValueError
    previous = exchange_pairs(data.get("history", []))[-3:]

    async def chunks():
        for start in range(0, len(pcm), CHUNK_BYTES):
            yield pcm[start:start + CHUNK_BYTES]

    prompt = asyncio.run(transcribe(chunks(), None))
    if not prompt:
        return response(422, {"error": "音声を聞き取れませんでした。もう一度話しかけてください。"})
    messages = []
    for pair in previous:
        messages.append({"role": "user", "content": [{"text": pair["prompt"]}]})
        messages.append({"role": "assistant", "content": [{"text": pair["answer"]}]})
    messages.append({"role": "user", "content": [{"text": prompt}]})
    answer = reply(aws_client("bedrock-runtime"), messages, voice_id)
    if not answer:
        raise RuntimeError("Bedrock returned no response text.")
    if voice_id == POLLY_VOICE:
        voice = partial(open_polly_voice, aws_client("polly"))
    else:
        key = aws_client("ssm").get_parameter(Name=os.environ["FISH_TOKEN_PARAMETER"], WithDecryption=True)
        voice = partial(open_fish_voice, key["Parameter"]["Value"], voice_id, low_latency=True)
    return response(200, result_payload(prompt, answer, speak(voice, answer)))


def queue_summary(data):
    key = UUID(data["id"])
    turns = exchange_pairs(data["turns"])
    if key.version != 4 or not turns:
        raise ValueError
    summary = summarize_for_line(aws_client("bedrock-runtime"), turns)
    event = {"event_type": SUMMARY_EVENT, "notification_id": str(key), "summary": summary}
    if data.get("dry_run") is True:
        event["dry_run"] = True
    aws_client("iot-data").publish(topic=SUMMARY_TOPIC, qos=1, payload=json.dumps(event, ensure_ascii=False).encode())
    return response(202, {"queued": True})


def lambda_handler(event, context):
    method, path = event["requestContext"]["http"]["method"], event["rawPath"]
    if method == "GET" and path in STATIC_ROUTES:
        filename, content_type = STATIC_ROUTES[path]
        return response(200, (STATIC / filename).read_text(encoding="utf-8"), content_type)
    if method == "GET" and path == "/voices":
        return response(200, {
            "default": DEFAULT_FISH_VOICE,
            "transport": "buffered",
            "lineSummary": True,
            "lineBroadcast": True,
            "voices": [{"id": key, "label": profile.label} for key, profile in VOICE_PROFILES.items()],
        })
    if method != "POST" or path not in {"/turn", "/line-summary"}:
        return response(404, {"error": "ページが見つかりません。"})
    try:
        raw = event.get("body") or ""
        if event.get("isBase64Encoded"):
            raw = base64.b64decode(raw, validate=True)
        if len(raw) > 600_000:
            return response(413, {"error": "送信データが長すぎます。"})
        data = json.loads(raw)
        return conversation_turn(data) if path == "/turn" else queue_summary(data)
    except (KeyError, TypeError, ValueError, AttributeError, binascii.Error):
        return response(400, {"error": "送信データを読み取れませんでした。"})
    except Exception as error:
        print(type(error).__name__, getattr(error, "code", ""), flush=True)
        return response(502, {"error": "AWSで処理できませんでした。もう一度お試しください。"})

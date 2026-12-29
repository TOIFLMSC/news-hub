"""Topic and image facts only. Never send identifiers, feedback or recommendation scores."""

import base64
import http.client
import io
import json
import re
from copy import deepcopy
from dataclasses import dataclass

from .pilot import TOPICS
from .topic_prompt import ACTIONS, SUBJECTS, TOPIC_RULES

# Standard, short context. Nanodollars per token: input, cached read, output.
PRICES = {
    "gpt-6-luna": (100, 10, 500),
    "gpt-6.1-terra": (1000, 50, 5000),
    "gpt-6.2-sol": (2000, 100, 10000),
}
PROMPT = TOPIC_RULES
TEXT = {"type": "string"}
BOOL = {"type": "boolean"}


def obj(**properties):
    return {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
        "required": list(properties),
    }


SCHEMA = obj(
    category={"type": "string", "enum": list(TOPICS)},
    uncertain=BOOL,
    evidence={"type": "array", "items": {"type": "string", "enum": ["text", "parent", "photo"]}},
    media_summary=TEXT,
    images={"type": "array", "items": obj(index={"type": "integer"}, facts=TEXT, illegible=BOOL)},
)


@dataclass(frozen=True)
class Post:
    text: str
    parent: str = ""
    photos: tuple[bytes, ...] = ()


class Invalid(ValueError):
    """A content-free diagnostic code, safe to count."""


def sanitize(raw):
    # Decode a single still, discard EXIF, comments and profiles.
    from PIL import Image, ImageOps

    if not 0 < len(raw) <= 4_194_304:
        raise Invalid("bytes")
    with Image.open(io.BytesIO(raw), formats=["JPEG", "PNG"]) as frame:
        if frame.width * frame.height > 12_000_000 or getattr(frame, "n_frames", 1) != 1:
            raise Invalid("dimensions")
        clean = ImageOps.exif_transpose(frame).convert("RGB")
        clean.thumbnail((1024, 1024))
        clean.info.clear()
        out = io.BytesIO()
        clean.save(out, "JPEG", quality=87)
        return out.getvalue()


def payload(model, post):
    if model not in PRICES or len(post.photos) > 10:
        raise Invalid("limits")
    if not (post.text.strip() or post.photos or post.parent.strip()):
        raise Invalid("empty")
    message = json.dumps({"text": post.text, "parent": post.parent}, ensure_ascii=False)
    if len(message.encode()) > 30000:
        raise Invalid("length")
    content = [{"type": "input_text", "text": message}]
    for raw in post.photos:
        b64 = base64.b64encode(sanitize(raw)).decode("ascii")
        content.append(
            {"type": "input_image", "image_url": "data:image/jpeg;base64," + b64, "detail": "high"}
        )
    schema = deepcopy(SCHEMA)
    sources = [
        k
        for k, val in (("text", post.text), ("parent", post.parent), ("photo", post.photos))
        if val
    ]
    schema["properties"]["evidence"]["items"]["enum"] = sources
    schema["properties"]["images"].update(minItems=len(post.photos), maxItems=len(post.photos))
    return {
        "model": model,
        "store": False,
        "service_tier": "default",
        "tools": [],
        "reasoning": {"effort": "medium"},
        "max_output_tokens": 1600 + 140 * len(post.photos),
        "instructions": PROMPT,
        "input": [{"role": "user", "content": content}],
        "text": {
            "format": {
                "type": "json_schema",
                "name": "post_topic",
                "strict": True,
                "schema": schema,
            }
        },
    }


def request(key, body):
    # Fixed destination, no proxy, redirects or retries on a potentially billed response.
    connection = http.client.HTTPSConnection("api.openai.com", timeout=70)
    try:
        connection.request(
            "POST",
            "/v1/responses",
            json.dumps(body, ensure_ascii=False).encode(),
            {"Content-Type": "application/json", "Authorization": "Bearer " + key},
        )
        r = connection.getresponse()
        data = json.loads(r.read(2_000_000))
        return r.status, data
    finally:
        connection.close()


def billed(model, reply):
    if not re.fullmatch(re.escape(model) + r"(?:-\d{4}-\d\d-\d\d)?", reply["model"]):
        raise Invalid("unexpected_model")
    u = reply["usage"]
    inp, out = u["input_tokens"], u["output_tokens"]
    cached = (u.get("input_tokens_details") or {}).get("cached_tokens", 0)
    reasoning = (u.get("output_tokens_details") or {}).get("reasoning_tokens", 0)
    if not all(type(v) is int and v >= 0 for v in (inp, out, cached, reasoning)):
        raise Invalid("usage")
    if cached > inp or reasoning > out or inp + out != u["total_tokens"]:
        raise Invalid("usage")
    pi, pc, po = PRICES[model]
    return (inp, cached, out, reasoning, (inp - cached) * pi + cached * pc + out * po)


def parse_object(reply):
    if reply.get("status") != "completed":
        if (reply.get("incomplete_details") or {}).get("reason") == "content_filter":
            raise Invalid("refusal")
        raise Invalid("incomplete")
    parts = [c for entry in reply["output"] if entry["type"] == "message" for c in entry["content"]]
    if len(parts) == 1 and parts[0].get("type") == "refusal":
        raise Invalid("refusal")
    if len(parts) != 1 or parts[0].get("type") != "output_text":
        raise Invalid("malformed")
    result = json.loads(parts[0]["text"])
    if not isinstance(result, dict):
        raise Invalid("schema")
    return result


def rule_payload(model, post):
    body = payload(model, post)
    body["text"]["format"].update(
        name="topic_rule",
        schema=obj(
            action={"type": "string", "enum": ["none", *ACTIONS]},
            subject={"type": "string", "enum": ["none", *SUBJECTS]},
        ),
    )
    return body


def parse_rule(reply):
    result = parse_object(reply)
    if result.keys() != {"action", "subject"}:
        raise Invalid("schema")
    action, subject = result["action"], result["subject"]
    if (action, subject) != ("none", "none") and (action not in ACTIONS or subject not in SUBJECTS):
        raise Invalid("rule")
    return result


def parse(reply, post):
    result = parse_object(reply)
    if result.keys() != SCHEMA["properties"].keys():
        raise Invalid("schema")
    if result["category"] not in TOPICS or type(result["uncertain"]) is not bool:
        raise Invalid("topic")
    evidence = result["evidence"]
    allowed = {
        k for k, v in (("text", post.text), ("parent", post.parent), ("photo", post.photos)) if v
    }
    if not isinstance(evidence, list) or not set(evidence) <= allowed:
        raise Invalid("evidence")
    frames = result["images"]
    if not isinstance(frames, list) or len(frames) != len(post.photos):
        raise Invalid("frames")
    summary = result["media_summary"]
    if not isinstance(summary, str) or len(summary) > 2048 or bool(summary.strip()) != bool(frames):
        raise Invalid("summary")
    for i, row in enumerate(frames, 1):
        if (
            not isinstance(row, dict)
            or set(row) != {"index", "facts", "illegible"}
            or type(row["index"]) is not int
            or row["index"] != i
            or type(row["illegible"]) is not bool
            or not isinstance(row["facts"], str)
            or len(row["facts"]) > 1024
        ):
            raise Invalid("frame")
    return result

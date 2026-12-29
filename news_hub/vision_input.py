"""Only consented originals from the authenticated channel reader enter the cloud request."""

import base64
import re

from .vision import Invalid, Post

SECRET = re.compile(
    r"sk-(?:proj-)?[\w-]{20,}|\bbearer\s+\S+|-----BEGIN.{0,30}PRIVATE KEY"
    r"|(?:password|passwd|access[_ -]?token|secret|пароль|api[_ -]?key|bearer|seed[- ]фраза"
    r"|код доступа|код подтверждения)\s*[\"']?\s*[:=]\s*\S+",
    re.IGNORECASE,
)
MASK = re.compile(
    r"(?:https?://|www\.|t\.me/)\S+|[\w.-]+@[\w.-]+\.\w+|(?<!\w)@\w+|(?<!\w)\+?\d[\d ()-]{8,}\d(?!\w)",
    re.IGNORECASE,
)


def redact(text):
    if SECRET.search(text):
        raise Invalid("sensitive")
    return MASK.sub(" ", text).strip()


def fetch(call, scope, entry, *, local_on_unsupported=False):
    request = {"scope": scope, "key": entry["key"]}
    material = call("vision/get", request)
    if material["key"] != entry["key"] or material["author"] != entry["author"]:
        raise Invalid("mismatch")
    request["stamp"] = material["stamp"]
    try:
        if material.get("localOnly"):
            raise Invalid("unsupported")
        post = Post(
            redact(material["text"]),
            redact(material["parent"]),
            tuple(base64.b64decode(p, validate=True) for p in material["photos"]),
        )
        if not post.text and not post.photos:
            raise Invalid("empty")
    except Invalid:
        if not local_on_unsupported or scope != "feed":
            raise
        post = None

    def guard():
        return call("vision/get", request).get("valid") is True

    return post, request["stamp"], guard

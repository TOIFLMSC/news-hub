"""Read-only traversal of media without switching the active chat or marking views."""

import hashlib
import hmac

from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from .channel_access import can_export
from .dialogs import forum_id
from .reader import media, present, window_id
from .telegram import TelegramError


def _available(r, cid):
    return (
        cid in r.chats and r.chats[cid].get("visibility") != "denied"
        and cid not in r.blocked and cid not in r.dialogs.banned.values()
    )


def check_access(r, cid, epoch=None):
    if not _available(r, cid) or (epoch is not None and epoch != r.playback_epoch.get(cid, 0)):
        raise HTTPException(403)


def scoped(r, cid, topic):
    check_access(r, cid)
    if not (
        (r.opened == cid and r.topic == topic) or (cid in r.active and not topic)
    ):
        raise HTTPException(403)


def _signature(r, cid, mid, topic, file):
    epoch = r.playback_epoch.get(cid, 0)
    data = f"{window_id.get()}:{cid}:{mid}:{topic}:{file}:{epoch}".encode()
    return hmac.digest(r.playback_key, data, "sha256").hex()


def _file(msg):
    if msg["content"]["@type"] not in ("messageVoiceNote", "messageVideoNote"):
        return None
    target = media(msg)
    if target and (target[0].get("size") or target[0].get("expected_size")):
        file = target[0]
        identity = (file.get("remote") or {}).get("unique_id") or file["id"]
        return hashlib.sha256(str(identity).encode()).hexdigest()
    return None


def _grant(r, msg):
    cid, mid, topic = msg["chat_id"], msg["id"], forum_id(msg) or 0
    file = _file(msg)
    return file + "." + _signature(r, cid, mid, topic, file)


def allow_playback(r, msg, item):
    # The grant survives opening another chat, but only for this file in this window.
    cid, topic = msg["chat_id"], forum_id(msg) or 0
    if _available(r, cid) and (
        (cid == r.opened and (not r.topic or topic == r.topic)) or (cid in r.active and not topic)
    ):
        item["playback"] = _grant(r, msg)


def check_playback(r, cid, mid, topic, grant):
    check_access(r, cid)
    file, _, signature = grant.partition(".")
    if (
        len(file) != 64 or not file.isascii()
        or len(signature) != 64 or not signature.isascii()
        or not hmac.compare_digest(signature, _signature(r, cid, mid, topic, file))
    ):
        raise HTTPException(403)


def verify_playback(msg, cid, mid, topic, grant):
    if (
        msg["chat_id"] != cid or msg["id"] != mid or (forum_id(msg) or 0) != topic
        or _file(msg) != grant.partition(".")[0]
    ):
        raise HTTPException(403)


async def next_playback(r, cid, mid, topic, grant):
    check_playback(r, cid, mid, topic, grant)
    verify_playback(await r.message(cid, mid), cid, mid, topic, grant)
    if topic:
        await r.dialogs.topic(cid, topic)
    cursor = mid
    while True:
        check_playback(r, cid, mid, topic, grant)
        args = {"chat_id": cid, "from_message_id": cursor, "offset": -31, "limit": 32}
        try:
            result = await r.read_call(
                "searchChatMessages",
                **args,
                topic_id={"@type": "messageTopicForum", "forum_topic_id": topic} if topic else None,
                query="",
                sender_id=None,
                filter={"@type": "searchMessagesFilterVoiceAndVideoNote"},
            )
            rows = result["messages"]
        except TelegramError as exc:
            if exc.channel_private or exc.code not in (400, 404):
                raise
            if topic:
                rows = (await r.read_call("getForumTopicHistory", **args, forum_topic_id=topic))[
                    "messages"
                ]
            else:
                rows = await r.page(cid, cursor, -31, 32)
        check_playback(r, cid, mid, topic, grant)
        newer = sorted(
            (m for m in rows if m["chat_id"] == cid and m["id"] > cursor),
            key=lambda m: m["id"],
        )
        if not newer:
            return {"next": None}
        for row in newer:
            if (forum_id(row) or 0) != topic or not _file(row):
                continue
            msg = await r.message(cid, row["id"])
            check_playback(r, cid, mid, topic, grant)
            if (
                msg["chat_id"] != cid or msg["id"] != row["id"]
                or (forum_id(msg) or 0) != topic or not _file(msg)
            ):
                raise HTTPException(403)
            item = present(msg)
            return {"next": {
                "source": item["source"], "mid": item["mid"], "topic": topic,
                "kind": item["kind"], "media": item["media"], "playback": _grant(r, msg),
            }}
        cursor = newer[-1]["id"]


async def neighbors(r, cid, anchor, newer, topic, inclusive=False):
    scoped(r, cid, topic)
    if anchor <= 0:
        raise HTTPException(400)
    args = {"chat_id": cid, "from_message_id": anchor, "offset": -31 if newer else 0, "limit": 32}
    total = None
    try:
        for attempt in range(3):
            result = await r.read_call(
                "searchChatMessages",
                **args,
                topic_id={"@type": "messageTopicForum", "forum_topic_id": topic} if topic else None,
                query="",
                sender_id=None,
                filter={"@type": "searchMessagesFilterPhotoAndVideo"},
            )
            total = result.get("total_count")
            rows = result["messages"]
            continuation = result.get("next_from_message_id", 0)
            if (
                newer
                or not 0 < continuation < args["from_message_id"]
                or any(m["id"] < anchor or (inclusive and m["id"] == anchor) for m in rows)
            ):
                break
            if attempt == 2:
                # Leave the inclusive cursor for the following request.
                return {"items": [], "total": total, "cursor": str(continuation), "inclusive": True}
            args["from_message_id"] = continuation
    except TelegramError as exc:
        if exc.channel_private or exc.code not in (400, 404):
            raise
        if topic:
            rows = (await r.call("getForumTopicHistory", **args, forum_topic_id=topic))["messages"]
        else:
            rows = await r.page(cid, anchor, args["offset"], args["limit"])
    items = []
    cursor = anchor
    for msg in rows:
        mid = msg["id"]
        if msg["chat_id"] != cid or (topic and forum_id(msg) != topic):
            continue
        if not (mid > anchor if newer else mid < anchor or (inclusive and mid == anchor)):
            continue
        cursor = (max if newer else min)(cursor, mid)
        target = media(msg)
        if target and target[1].startswith(("image/", "video/")):
            item = r.bundle([msg])
            if item.get("media"):
                items.append(item)
    return {
        "items": sorted(items, key=lambda i: int(i["mid"])),
        "total": total,
        "cursor": str(cursor) if cursor != anchor else None,
    }


async def download(r, cid, mid, topic, block):
    scoped(r, cid, topic)
    epoch = r.playback_epoch.get(cid, 0)
    m = await r.message(cid, mid)
    if topic and forum_id(m) != topic:
        raise HTTPException(403)
    target = media(m)
    if (
        not target
        or not m.get("can_be_saved")
        or m.get("restriction_info")
        or (await r.chat(cid)).get("has_protected_content")
    ):
        raise HTTPException(403)
    parts = [m]
    chat = r.chats[cid]
    if (
        m.get("media_album_id") not in (None, 0, "0")
        and chat.get("channel") and chat.get("visibility") != "public"
    ):
        parts = await r.parts(m)
    properties = await r.read_call("getMessageProperties", chat_id=cid, message_id=mid)
    check_access(r, cid, epoch)
    if not properties.get("can_be_saved") or not can_export(r, parts):
        raise HTTPException(403)
    f, mime, _, _ = target
    if mime == "image/jpeg":
        f = max(
            (
                s
                for s in m["content"]["photo"]["sizes"]
                if s["type"] not in ("i", "t") and s["photo"].get("size")
            ),
            key=lambda s: s["width"] * s["height"],
            default={"photo": f},
        )["photo"]
    size = f.get("size")
    if not size:
        size = (await r.call("getFile", file_id=f["id"])).get("size")
    extension = {
        "image/jpeg": "jpg",
        "image/gif": "gif",
        "video/mp4": "mp4",
        "video/webm": "webm",
    }.get(mime)
    if not size or not extension:
        raise HTTPException(409)

    async def chunks():
        for offset in range(0, size, block):
            check_access(r, cid, epoch)
            data = await r.chunk(f["id"], offset, min(block, size - offset))
            check_access(r, cid, epoch)
            if not can_export(r, parts):
                raise TelegramError(403)
            yield data

    return StreamingResponse(
        chunks(),
        media_type=mime,
        headers={
            "Content-Length": str(size),
            "Content-Disposition": f'attachment; filename="media-{mid}.{extension}"',
            "Cross-Origin-Resource-Policy": "same-origin",
        },
    )

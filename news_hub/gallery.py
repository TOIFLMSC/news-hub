"""Read-only traversal of media without switching the active chat or marking views."""

from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from .dialogs import forum_id
from .reader import media
from .telegram import TelegramError


def scoped(r, cid, topic):
    if cid not in r.chats or not (
        (r.opened == cid and r.topic == topic) or (cid in r.active and not topic)
    ):
        raise HTTPException(403)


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
    properties = await r.read_call("getMessageProperties", chat_id=cid, message_id=mid)
    if not properties.get("can_be_saved"):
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
            yield await r.chunk(f["id"], offset, min(block, size - offset))

    return StreamingResponse(
        chunks(),
        media_type=mime,
        headers={
            "Content-Length": str(size),
            "Content-Disposition": f'attachment; filename="media-{mid}.{extension}"',
            "Cross-Origin-Resource-Policy": "same-origin",
        },
    )

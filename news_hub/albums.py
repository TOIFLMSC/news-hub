"""TDLib emits one message per album item. Keep identifiers as decimal strings."""

import asyncio


def key(m):
    aid = str(m.get("media_album_id") or 0)
    return (m["chat_id"], aid) if aid != "0" else None


def parent(parts):
    """A forwarded origin or a URL in a caption is not a reply edge."""
    if any(p.get("forward_info") for p in parts):
        return None
    targets = set()
    for p in parts:
        reply = p.get("reply_to")
        if not reply:
            continue
        mid = reply.get("message_id", 0)
        if (
            reply.get("@type") != "messageReplyToMessage"
            or not reply.get("chat_id")
            or reply["chat_id"] != p["chat_id"]
            or not 0 < mid < parts[0]["id"]
        ):
            return None
        targets.add(mid)
    return targets.pop() if len(targets) == 1 else None


def groups(messages):
    output = {}
    for msg in sorted(messages, key=lambda m: m["id"]):
        output.setdefault(key(msg) or (msg["chat_id"], None, msg["id"]), {})[msg["id"]] = msg
    return [list(items.values()) for items in output.values()]


async def around(msg, fetch, directions=(False, True)):
    """Extend both edges, including when TDLib first returns only its last cached item."""
    target = key(msg)
    if not target:
        return [msg]
    found = {msg["id"]: msg}
    for newer in directions:
        for _ in range(10):
            edge = max(found) if newer else min(found)
            rows = await fetch(edge, -10 if newer else 0)
            rows = sorted(
                (m for m in rows if (m["id"] > edge if newer else m["id"] < edge)),
                key=lambda m: m["id"],
                reverse=not newer,
            )
            if not rows:
                break
            for row in rows:
                if key(row) != target:
                    break
                found[row["id"]] = row
            else:
                if len(found) < 10:
                    continue
            break
    return [found[mid] for mid in sorted(found)]


async def complete_edges(messages, fetch):
    if not messages:
        return []
    merged = {m["id"]: m for m in messages}
    edges = [(merged[min(merged)], False), (merged[max(merged)], True)]
    for extra in await asyncio.gather(
        *(around(m, fetch, (newer,)) for m, newer in edges if key(m))
    ):
        for other in extra:
            merged[other["id"]] = other
    return [merged[mid] for mid in sorted(merged, reverse=True)]

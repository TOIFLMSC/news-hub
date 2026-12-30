"""Telegram channel analysis is independent of permission to redistribute a message."""

from .forum_reads import published


def paid_post(m):
    return bool(m.get("is_paid_star_suggested_post") or m.get("is_paid_gram_suggested_post"))


def can_analyze(reader, cid):
    chat = reader.chats.get(cid, {})
    return bool(
        chat.get("channel") and cid not in getattr(reader, "blocked", ())
        and chat.get("visibility") != "denied"
        and (not chat.get("protected") or chat.get("visibility") == "private")
    )


def can_process(reader, msg):
    cid = msg.get("chat_id")
    content = msg.get("content") or {}
    return bool(
        can_analyze(reader, cid)
        and published(msg, cid)
        and msg.get("is_channel_post")
        and not msg.get("is_outgoing")
        and not msg.get("self_destruct_type")
        and not msg.get("self_destruct_in")
        and not msg.get("restriction_info")
        and not paid_post(msg)
        and not content.get("is_secret")
        and content.get("@type") not in (None, "messageUnsupported", "messagePaidMedia")
        and (
            msg.get("can_be_saved") is True
            or (msg.get("can_be_saved") is False and reader.chats[cid].get("visibility") == "private")
        )
    )


def can_export(reader, parts):
    """Keep ordinary forwarding rights separate from the private analysis exception."""
    cid = parts[-1]["chat_id"]
    chat = reader.chats.get(cid, {})
    return (
        cid not in reader.blocked
        and chat.get("visibility") != "denied"
        and not chat.get("protected")
        and not (
            chat.get("channel") and chat.get("visibility") != "public"
            and any(m.get("can_be_saved") is False for m in parts)
        )
    )


def track_private(db, parts, *, protected=False):
    """Call after ingest, in the same transaction, once all parts are authorized."""
    if protected or any(m.get("can_be_saved") is False for m in parts):
        m = parts[-1]
        db.execute(
            "INSERT OR IGNORE INTO private_posts(source,mid) VALUES(?,?)",
            (str(m["chat_id"]), m["id"]),
        )

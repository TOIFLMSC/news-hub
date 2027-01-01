"""Telegram history stays in TDLib. Only selected channel originals enter SQLite."""

import asyncio
import base64
import logging
import secrets
import shutil
import time
from contextlib import suppress
from contextvars import ContextVar
from heapq import nlargest
from pathlib import Path
from weakref import WeakValueDictionary

from . import albums, experiment, feed_state, interactions, pilot, rich, source_health, store
from .channel_access import can_analyze, can_export, can_process, track_private
from .dialogs import Dialogs, forum_id, topic_summary
from .forum_reads import ForumReads, published
from .telegram import TelegramError

FIRST_FILL_SECONDS = 0.65
log = logging.getLogger(__name__)
window_id = ContextVar("window_id", default="local")


def channel(chat):
    kind = chat["type"]
    return bool(kind.get("is_channel") and kind.get("@type") == "chatTypeSupergroup")


def body(msg):
    if msg.get("restriction_info"):
        return "Содержимое ограничено Telegram"
    data = msg.get("content", {})
    if doc := rich.document(msg):
        return rich.plain(doc)
    field = data.get("text") or data.get("caption") or {}
    if isinstance(field, dict) and field.get("text"):
        return field["text"]
    if data.get("@type") == "messagePoll":
        p = data["poll"]
        return "\n".join([p["question"]["text"], *["• " + o["text"]["text"] for o in p["options"]]])
    if data.get("@type") == "messageDocument":
        return data["document"].get("file_name", "")
    if data.get("@type") == "messageSticker":
        return data["sticker"].get("emoji", "")
    if data.get("@type") == "messageAnimatedEmoji":
        return data.get("emoji", "")
    return ""


def media(msg):
    c = msg["content"]
    if c.get("is_secret") or msg.get("self_destruct_type") or msg.get("restriction_info"):
        return None
    if c["@type"] == "messagePhoto":
        sizes = [s for s in c["photo"]["sizes"] if s["type"] not in ("i", "t")]
        if sizes:
            size = max(sizes, key=lambda s: min(1280, s["width"]))
            return size["photo"], "image/jpeg", size["width"], size["height"]
    for kind, mime in (
        ("video", "video/mp4"),
        ("video_note", "video/mp4"),
        ("animation", "video/mp4"),
        ("audio", "audio/mpeg"),
        ("voice_note", "audio/ogg"),
    ):
        file_key = {"video_note": "video", "voice_note": "voice"}.get(kind, kind)
        if kind in c and c[kind] and file_key in c[kind]:
            data = c[kind]
            if kind == "video_note":
                return data["video"], mime, data["length"], data["length"]
            mt = data.get("mime_type", mime)
            if kind == "animation" and mt == "image/gif":
                return data[file_key], mt, data.get("width", 0), data.get("height", 0)
            if mt not in (
                "video/mp4",
                "video/webm",
                "audio/ogg",
                "audio/mp4",
                "audio/mpeg",
                "audio/wav",
            ):
                mt = mime
            return data[file_key], mt, data.get("width", 0), data.get("height", 0)
    return None


def video_poster(msg):
    """Use only a small still image attached to the same accessible video."""
    content = msg["content"]
    if content["@type"] != "messageVideo" or not media(msg):
        return None
    thumb = content["video"].get("thumbnail") or {}
    file = thumb.get("file") or {}
    size = file.get("size") or file.get("expected_size") or 0
    if (
        (thumb.get("format") or {}).get("@type") == "thumbnailFormatJpeg"
        and 0 < size <= 1024 * 1024
        and file.get("id")
        and file["id"] != content["video"]["video"]["id"]
    ):
        return file
    return None


def link_media(msg):
    """Use only files included in Telegram's link preview, never a remote player URL."""
    content = msg["content"]
    if content.get("is_secret") or msg.get("self_destruct_type") or msg.get("restriction_info"):
        return None
    kind = (content.get("link_preview") or {}).get("type") or {}
    if kind.get("media"):
        kind = kind["media"][0]
    for key in ("video", "animation", "video_note"):
        obj = kind.get(key)
        if obj:
            video = media({"content": {"@type": "preview", key: obj}})
            if video and (video[0].get("size") or video[0].get("expected_size")):
                return video
    for key in ("photo", "cover", "thumbnail"):
        photo = kind.get(key)
        if photo and photo.get("sizes"):
            return media({"content": {"@type": "messagePhoto", "photo": photo}})
    return None


def link_card(msg):
    content = msg["content"]
    link = content.get("link_preview")
    if (
        not link
        or msg.get("restriction_info")
        or msg.get("self_destruct_type")
        or content.get("is_secret")
    ):
        return None
    card = {
        "url": link["url"],
        "site": link.get("site_name") or link.get("author"),
        "title": link.get("title"),
        "description": (link.get("description") or {}).get("text", "")[:1200],
        "above": link.get("show_above_text"),
        "mediaFirst": link.get("show_media_above_description"),
        "small": link.get("show_large_media") is False,
        "confirm": not link.get("skip_confirmation"),
    }
    target = link_media(msg)
    if target:
        f, mime, w, h = target
        if f.get("size") or f.get("expected_size"):
            card["media"] = {"mime": mime, "width": w, "height": h, "key": str(f["id"])}
    return card


def present(msg):
    data = msg["content"]
    result = {
        "mid": str(msg["id"]),
        "source": str(msg["chat_id"]),
        "published": msg["date"],
        "body": body(msg),
        "kind": data["@type"],
        "album": str(msg.get("media_album_id", "0")),
        "out": msg.get("is_outgoing", False),
        "saveable": bool(msg.get("can_be_saved") and not msg.get("restriction_info")),
        "topic": forum_id(msg),
        "entities": (data.get("text") or data.get("caption") or {}).get("entities", [])
        if not msg.get("restriction_info")
        and isinstance(data.get("text") or data.get("caption"), dict)
        else [],
    }
    if doc := rich.document(msg):
        rows = result["blocks"] = []
        for item, content in rich.blocks(doc):
            if content:
                media_item = present(dict(msg, content=content))
                if not media_item.get("media"):
                    item["body"] = "Медиа недоступно"
                else:
                    item.update(media=media_item["media"], mediaKind=content["@type"])
            rows.append(item)
        result["partial"] = not doc.get("is_full", True)
        result["rtl"] = doc.get("is_rtl", False)
    media_info = media(msg)
    if card := link_card(msg):
        result["link"] = card
    if media_info:
        file, mime, w, h = media_info
        size = file.get("size") or file.get("expected_size")
        if size:
            result["media"] = {
                "mime": mime,
                "width": w,
                "height": h,
                "duration": (
                    data.get("video_note") or data.get("voice_note") or data.get("video")
                    or data.get("animation") or {}
                ).get("duration", 0),
                "spoiler": data.get("has_spoiler", False),
            }
            if video_poster(msg):
                result["media"]["poster"] = True
    return result


def folder_key(cl):
    if cl["@type"] == "chatListFolder":
        return str(cl["chat_folder_id"])
    return "archive" if cl["@type"] == "chatListArchive" else "main"


def combined(parts):
    return "\n".join(dict.fromkeys(body(m) for m in parts if body(m)))


def remember_reply(db, parts):
    parent = albums.parent(parts)
    if parent:
        m = parts[-1]
        db.execute(
            """INSERT OR REPLACE INTO topic_replies
            SELECT p.source,p.mid,? FROM posts p JOIN jobs j USING(source,mid)
            WHERE p.source=? AND p.mid=? AND p.revision=? AND NOT p.seen""",
            (
                parent,
                str(m["chat_id"]),
                m["id"],
                max(p.get("edit_date") or p["date"] for p in parts),
            ),
        )


def original(db, parts, *, protected=False):
    m = parts[-1]
    src = str(m["chat_id"])
    if albums.key(m):
        # A partially delivered album may already have an earlier representative.
        db.executemany(
            "DELETE FROM posts WHERE source=? AND mid=? AND seen=0",
            [(src, p["id"]) for p in parts[:-1]],
        )
    text = combined(parts)
    revision = max(p.get("edit_date") or p["date"] for p in parts)
    store.ingest(
        db,
        str(m["chat_id"]),
        m["id"],
        parts[0]["date"],
        text,
        revision,
        kind="channel",
    )
    track_private(db, parts, protected=protected)
    db.execute(
        "INSERT OR REPLACE INTO tags VALUES(?,?,?)",
        (src, m["id"], int(m["content"]["@type"] != "messageText")),
    )
    feed_state.current(db, src, m["id"], revision, interactions.message_stamp(parts), body=text)
    experiment.identify(db, parts)
    remember_reply(db, parts)
    db.execute("DELETE FROM album_parts WHERE (source,mid)=(?,?)", (src, m["id"]))
    if albums.key(m):
        db.executemany(
            "INSERT OR REPLACE INTO album_parts VALUES(?,?,?)",
            [(src, p["id"], m["id"]) for p in parts],
        )


def invalidate_album(db, cid, part):
    src = str(cid)
    match = db.execute(
        """SELECT mid, min(part) FROM album_parts
        WHERE source=? AND mid=(SELECT mid FROM album_parts WHERE source=? AND part=?)
        GROUP BY mid""",
        (src, src, part),
    ).fetchone()
    if not match:
        return False
    # Drop the score and outstanding lease immediately. Rescan only unread originals.
    db.execute("DELETE FROM posts WHERE source=? AND mid=? AND seen=0", (src, match[0]))
    db.execute(
        "UPDATE scans SET cursor=0,high=0,synced=min(synced,?) WHERE source=?", (match[1] - 1, src)
    )
    return True


class Reader:
    def __init__(self, tg):
        self.tg = tg
        self.path = tg.path
        self.call = tg.call
        self.file_locks = WeakValueDictionary()
        self.file_slots = asyncio.Semaphore(3)
        self.chat_lock = asyncio.Lock()
        self.preview_slots = asyncio.Semaphore(2)
        self.rich_slots = asyncio.Semaphore(3)
        self.cloud = None
        self.clear()

    def clear(self):
        from .forward import Forwards
        from .origins import Origins

        self.forwards = Forwards(self)
        self.origins = Origins(self)
        self.dialogs = Dialogs(self)
        self.forums = ForumReads(self)
        self.interactions = interactions.Interactions(self)
        self.views = {}
        self.playback_key = secrets.token_bytes(32)
        self.playback_epoch = {}
        self.folders = {}
        self.main_position = 0
        self.read_revision = 0
        self.read_changes = {}
        self.previews = {}
        self.content_versions = {}
        self.feed_epoch = secrets.token_hex(8)
        self.feed_removed = set()
        self.prompt_epoch = object()
        self.prompt_verified = set()
        self.prompt_retry = {}
        self.prompt_origins = set()
        self.read_event = asyncio.Event()
        self.warming = False
        self.chats = {}
        self.channel_groups = {}
        self.pending_protection = {}
        self.memberships = {}
        self.active = set()
        self.excluded = set()
        self.checked = set()
        self.blocked = set()
        self.pending_checks = set()
        self.pending_recovery_log = set()
        self.access_epoch = {}
        self.left = set()
        self.completed_scans = set()
        self.scan_tokens = {}
        self.due = {}
        self.paused = False
        self.full = set()
        self.loads = set()

    def start(self):
        self.reset_prompt_proofs()
        for cid in self.active:
            self.access_changed(cid)
        self.checked.clear()
        self.completed_scans.clear()
        self.scan_tokens.clear()
        for cid, c in self.chats.items():
            c["saved"] = cid == self.tg.me
        with store.transaction(self.path) as db:
            self.active = {int(r[0]) for r in db.execute("SELECT id FROM sources WHERE active")}
            self.excluded = {int(r[0]) for r in db.execute("SELECT id FROM sources WHERE excluded")}
            self.left = {int(r[0]) for r in db.execute("SELECT id FROM left_channels")}
            blocked, self.pending_checks = source_health.restore(db, self.active)
            self.blocked.update(blocked)
        for cid in self.left:
            self.chats.pop(cid, None)
            self.memberships.pop(cid, None)
            self.origins.recheck(cid)
        self.due = dict.fromkeys(self.active, 0)
        for cid in self.active | self.excluded:
            self.check_protection(cid)
        for key in ("main", "archive"):
            self.tg.background(self.load(key))
        self.warm_folders()
        self.tg.background(self.forums.run())
        self.tg.background(self.sync())

    def warm_folders(self):
        # TDLib doesn't provide folder totals with the message database disabled.
        if self.folders and not self.warming and self.tg.state == "ready":
            self.warming = True
            self.tg.background(self.load_folders())

    def reset_prompt_proofs(self):
        self.prompt_epoch = object()
        self.prompt_verified.clear()
        self.prompt_retry.clear()
        self.prompt_origins.clear()

    async def load_folders(self):
        attempted = set()
        try:
            while self.tg.state == "ready":
                key = next(
                    (k for k in self.folders if k not in attempted and k not in self.full), None
                )
                if not key:
                    break
                attempted.add(key)
                await self.load(key)
                await asyncio.sleep(0.15)
        finally:
            self.warming = False

    def read_changed(self, cid):
        self.read_revision += 1
        self.read_changes[cid] = self.read_revision
        self.read_event.set()

    def feed_revision(self):
        return max((self.read_changes.get(cid, 0) for cid in self.active), default=0)

    def folder_counts(self):
        counts = dict.fromkeys(["main", "archive", "active", *self.folders], 0)
        for cid, c in self.chats.items():
            if not (self.forums.badge(cid) or c.get("marked")):
                continue
            counts["active"] += int(cid in self.active)
            for key in self.chat_lists(cid):
                if key in counts:
                    counts[key] += 1
        return counts

    def chat_lists(self, cid):
        # A temporary position (e.g. promoted chat) need not be a membership.
        if cid in self.memberships:
            return self.memberships[cid]
        return {key for key, order in self.chats[cid].get("positions", {}).items() if order}

    def next_channels(self, *, limit=8):
        # Include the current channel and allow for several pending read receipts.
        candidates = (
            (cid, c)
            for cid, c in self.chats.items()
            if c.get("channel")
            and cid not in self.dialogs.banned.values()
            and not (cid in self.blocked and cid in self.active)
            and c.get("unread", 0) > 0
            and c.get("date")
            and int(c.get("lastMid", 0)) > (c.get("boundary") or 0)
            and (lists := self.chat_lists(cid))
            and "archive" not in lists
        )
        fields = ("id", "name", "avatar", "channel", "unread", "date", "lastMid", "protected")
        return [
            dict({key: c[key] for key in fields}, active=cid in self.active,
                 analyzable=can_analyze(self, cid))
            for cid, c in nlargest(limit, candidates, key=lambda item: (item[1]["date"], item[0]))
        ]

    def latest_changes(self, after, folder):
        latest = {}
        for cid, rev in self.read_changes.items():
            if rev <= after or cid not in self.chats:
                continue
            c = self.chats[cid]
            included = cid in self.active if folder == "active" else c.get("positions", {}).get(folder)
            if included:
                latest[str(cid)] = self.forums.last_message(cid)
            if c.get("channel") and "lastMid" in c:
                # An open channel can be outside the displayed folder.
                latest.setdefault(str(cid), {})["lastMid"] = c["lastMid"]
        return latest

    async def unread(self, after, folder="main"):
        if after == self.read_revision:
            self.read_event.clear()
            try:
                await asyncio.wait_for(self.read_event.wait(), 12)
            except TimeoutError:
                return {"readRevision": after, "changed": {}}
        # Coalesce a burst of position changes or viewMessages acknowledgements.
        await asyncio.sleep(0.06)
        return {
            "readRevision": self.read_revision,
            "feedRevision": self.feed_revision(),
            "counts": self.folder_counts(),
            "nextChannels": self.next_channels(),
            "marked": {
                str(cid): self.chats[cid]["marked"]
                for cid, rev in self.read_changes.items()
                if rev > after and cid in self.chats
            },
            "topicPages": {
                str(cid): page
                for cid, page in self.forums.heads.items()
                if self.read_changes.get(cid, 0) > after
                and self.chats.get(cid, {}).get("positions", {}).get(folder)
            },
            "latest": self.latest_changes(after, folder),
            "changed": {
                str(cid): self.forums.badge(cid)
                for cid, rev in self.read_changes.items()
                if rev > after and cid in self.chats
            },
            "topics": {
                str(cid): counts
                for cid, counts in self.forums.counts.items()
                if self.read_changes.get(cid, 0) > after
            },
        }

    def preview(self, m, group):
        if not m:
            return ""
        typ = m["content"]["@type"]
        text = body(m) or {
            "messagePhoto": "Фото",
            "messageVideo": "Видео",
            "messageAudio": "Аудио",
            "messageVideoNote": "Видеосообщение",
            "messageVoiceNote": "Голосовое сообщение",
            "messageAnimation": "GIF",
            "messageDocument": "Документ",
            "messageSticker": "Стикер",
        }.get(typ, "")
        if albums.key(m):
            text = "Альбом" + (" · " + text if body(m) else "")
        if m.get("forward_info"):
            text = "↪ " + (text or "Пересланное сообщение")
        author = self.dialogs.author(m.get("sender_id") or {}) if group else None
        name = "Вы" if m.get("is_outgoing") else (author or {}).get("name")
        return ((name + " · " if name else "") + text)[:90]

    def remember(self, c, *, reason="getChat"):
        cid = c["id"]
        if cid in self.left:
            if channel(c) and c["type"].get("supergroup_id"):
                self.dialogs.group_chats[c["type"]["supergroup_id"]] = cid
            return
        if c["type"]["@type"] == "chatTypeSecret":
            return
        meta = self.dialogs.metadata(c)
        previous = self.chats.get(cid)
        gid = c["type"].get("supergroup_id")
        if channel(c) and gid:
            self.channel_groups[cid] = gid
        else:
            self.channel_groups.pop(cid, None)
        pending = self.pending_protection.pop(cid, False)
        protected = c.get("has_protected_content", pending)
        if (
            previous and previous.get("channel") and previous.get("boundary") is not None
            and c.get("last_read_inbox_message_id") is not None
            and c["last_read_inbox_message_id"] < previous["boundary"]
        ):
            # A stale getChat response can arrive after a newer inbox update.
            c = dict(
                c, last_read_inbox_message_id=previous["boundary"], unread_count=previous["unread"]
            )
        old_lists = self.memberships.get(cid)
        if "chat_lists" in c:
            self.memberships[cid] = {folder_key(cl) for cl in c["chat_lists"]}
        self.chats[cid] = {
            **meta,
            "id": str(cid),
            "name": c["title"],
            "channel": channel(c),
            "private": c["type"]["@type"] == "chatTypePrivate",
            "supergroup": c["type"]["@type"] == "chatTypeSupergroup",
            "protected": protected,
            "visibility": self.dialogs.visibility.get(gid),
            "saved": self.tg.me is not None and c["type"].get("user_id") == self.tg.me,
            "unread": c["unread_count"],
            "marked": c.get("is_marked_as_unread", False),
            "boundary": c.get("last_read_inbox_message_id"),
            "positions": {folder_key(p["list"]): int(p["order"]) for p in c.get("positions", [])},
            "preview": self.preview(c.get("last_message"), meta["group"]),
            "date": (c.get("last_message") or {}).get("date", 0),
            "lastMid": str((c.get("last_message") or {}).get("id", 0)),
            "replyMarkup": str(c.get("reply_markup_message_id") or 0),
        }
        if (
            not previous
            or old_lists != self.memberships.get(cid)
            or previous.get("unread") != c["unread_count"]
            or previous.get("date") != self.chats[cid]["date"]
            or previous.get("lastMid") != self.chats[cid]["lastMid"]
            or previous.get("boundary") != self.chats[cid]["boundary"]
            or previous.get("name") != self.chats[cid]["name"]
            or previous.get("avatar") != self.chats[cid]["avatar"]
            or previous.get("preview") != self.chats[cid]["preview"]
            or previous.get("positions") != self.chats[cid]["positions"]
            or previous.get("marked") != self.chats[cid]["marked"]
            or previous.get("protected") != protected
            or previous.get("visibility") != self.chats[cid]["visibility"]
        ):
            self.read_changed(cid)

        if not previous or any(
            previous.get(k) != self.chats[cid].get(k) for k in ("channel", "protected", "visibility")
        ):
            self.check_protection(cid, invalidate=previous is not None, reason=reason)

    def change_visibility(self, cid, visibility):
        self.chats[cid]["visibility"] = visibility
        self.read_changed(cid)
        self.check_protection(cid, reason="updateSupergroup")

    def check_protection(self, cid, *, invalidate=True, reason="updateChatHasProtectedContent"):
        chat = self.chats.get(cid)
        if not chat:
            return
        if invalidate:
            self.previews.pop(cid, None)
            self.content_versions[cid] = self.content_versions.get(cid, 0) + 1
        if chat.get("protected"):
            self.forwards.revoke(cid)
        if chat.get("visibility") == "denied":
            denial = self.dialogs.denials.get(self.channel_groups.get(cid), "updateSupergroup")
            self.unavailable(cid, reason=denial)
            return
        if getattr(self.tg, "state", None) != "ready" or cid not in self.active | self.excluded:
            return
        if chat.get("protected") and chat.get("visibility") == "public":
            self.revoke(cid, reason=reason)
        else:
            if chat.get("visibility") in ("public", "private"):
                with store.transaction(self.path) as db:
                    if chat["visibility"] == "public":
                        store.suspend_private(db, str(cid))
                    else:
                        store.restore_private(db, str(cid))
                        if chat.get("protected"):
                            db.execute(
                                """INSERT OR IGNORE INTO private_posts(source,mid)
                                   SELECT source,mid FROM posts WHERE source=?""",
                                (str(cid),),
                            )
            if invalidate:
                self.access_changed(cid)
                self.checked.discard(cid)
                self.invalidate_scan(cid)
                if cid in self.active:
                    self.due[cid] = 0

    def update(self, e):
        if e["@type"] == "updateChatJoinResult":
            self.origins.join_update(e)
            return
        self.interactions.update(e)
        self.forwards.update(e)
        self.dialogs.update(e)
        self.forums.update(e)
        typ = e["@type"]
        if typ == "updateChatFolders":
            self.main_position = e.get("main_chat_list_position", 0)
            self.folders = {str(f["id"]): f["name"]["text"]["text"] for f in e["chat_folders"]}
            self.full.intersection_update({"main", "archive", *self.folders})
            self.warm_folders()
        if typ == "updateNewChat":
            self.remember(e["chat"], reason=typ)
            self.origins.recheck(e["chat"]["id"])
        cid = e.get("chat_id") or (e.get("message") or {}).get("chat_id")
        if typ == "updateSupergroup":
            group = e["supergroup"]
            if group.get("is_channel"):
                known = self.dialogs.group_chats.get(group["id"])
                if known is None and (group.get("status") or {}).get("@type") in (
                    "chatMemberStatusMember", "chatMemberStatusAdministrator", "chatMemberStatusCreator"
                ):
                    # After restart a private channel can be known only by its chat ID.
                    for left in self.left:
                        self.origins.recheck(left)
                else:
                    self.origins.recheck(known)
        elif typ == "updateChatAddedToList":
            self.origins.recheck(cid)
        c = self.chats.get(cid)
        if c:
            if (
                typ == "updateChatReadInbox" and c.get("channel")
                and e["last_read_inbox_message_id"] < (c.get("boundary") or 0)
            ):
                return
            if typ in ("updateChatAddedToList", "updateChatRemovedFromList"):
                keys = self.memberships.setdefault(
                    cid, {k for k, order in c["positions"].items() if order}
                )
                key = folder_key(e["chat_list"])
                if typ == "updateChatAddedToList":
                    keys.add(key)
                else:
                    keys.discard(key)
                self.read_changed(cid)
            if c.get("channel") and (
                typ
                in (
                    "updateNewMessage",
                    "updateMessageEdited",
                    "updateMessageContent",
                    "updateChatLastMessage",
                    "updateChatIsMarkedAsUnread",
                    "updateChatReadInbox",
                )
                or (typ == "updateDeleteMessages" and not e.get("from_cache"))
            ):
                self.previews.pop(cid, None)
                self.content_versions[cid] = self.content_versions.get(cid, 0) + 1
            if typ == "updateChatIsMarkedAsUnread":
                c["marked"] = e["is_marked_as_unread"]
                self.read_changed(cid)
            if typ in ("updateChatPosition", "updateChatDraftMessage") and (
                c.get("unread") or c.get("marked") or c.get("forum")
            ):
                self.read_changed(cid)
            if typ == "updateChatReplyMarkup":
                c["replyMarkup"] = str((e.get("reply_markup_message") or {}).get("id", 0))
            if typ == "updateChatHasProtectedContent":
                c["protected"] = e["has_protected_content"]
                self.check_protection(cid)
            if typ == "updateChatPosition":
                p = e["position"]
                c["positions"][folder_key(p["list"])] = int(p["order"])
            if typ == "updateChatDraftMessage":
                c["positions"] = {folder_key(p["list"]): int(p["order"]) for p in e["positions"]}
            if typ == "updateChatLastMessage":
                c["preview"] = self.preview(e.get("last_message"), c["group"])
                c["date"] = (e.get("last_message") or {}).get("date", 0)
                c["lastMid"] = str((e.get("last_message") or {}).get("id", 0))
                c["positions"] = {folder_key(p["list"]): int(p["order"]) for p in e["positions"]}
                self.read_changed(cid)
            if typ == "updateChatTitle":
                c["name"] = e["title"]
            if c.get("channel") and typ in (
                "updateChatTitle",
                "updateChatPhoto",
                "updateChatHasProtectedContent",
            ):
                self.read_changed(cid)
            if typ == "updateChatReadInbox":
                c.update(boundary=e["last_read_inbox_message_id"], unread=e["unread_count"])
                self.read_changed(cid)
        if typ == "updateChatHasProtectedContent" and not c:
            self.pending_protection[cid] = e["has_protected_content"]
            self.access_changed(cid)
            self.checked.discard(cid)
            self.invalidate_scan(cid)
            if cid in self.active:
                self.due[cid] = 0
        if self.tg.state != "ready":
            return
        if typ == "updateDeleteMessages" and e.get("is_permanent") and not e.get("from_cache"):
            if cid in self.active or cid in self.excluded:
                self.purge_deleted(cid, e["message_ids"])
        elif typ == "updateMessageEdited" and (cid in self.active or cid in self.excluded):
            with store.transaction(self.path) as db:
                self.invalidate_original(db, str(cid), e["message_id"])
        elif typ == "updateMessageContent" and (cid in self.active or cid in self.excluded):
            self.changed_content(cid, e["message_id"])
        elif cid not in self.active:
            return
        elif typ == "updateNewMessage":
            self.due[cid] = 0
        elif typ == "updateChatReadInbox" and can_analyze(self, cid):
            with store.transaction(self.path) as db:
                store.read_to(db, str(cid), e["last_read_inbox_message_id"])

    def invalidate_scan(self, cid):
        self.completed_scans.discard(cid)
        self.scan_tokens.pop(cid, None)

    def access_changed(self, cid):
        self.access_epoch[cid] = self.access_epoch.get(cid, 0) + 1

    @property
    def denied_sources(self):
        return {
            cid for cid in self.active & self.blocked
            if self.chats.get(cid, {}).get("visibility") == "denied"
            or cid in self.dialogs.banned.values()
        }

    @property
    def transient_sources(self):
        return self.active & (self.blocked | self.pending_checks) - self.denied_sources

    def check_failed(self, cid, method, code):
        # A failed initial scan can delay ranking even without a channel denial.
        if cid in self.active and cid not in self.checked and cid not in self.blocked:
            self.pending_checks.add(cid)
            source_health.journal(self.path, cid, "transient", method, code, blocking=False)

    def unavailable(self, cid, *, reason="unavailable", code=None):
        # Loss of access is reversible. Keep the subscription, queue and watermark.
        self.access_changed(cid)
        self.playback_epoch[cid] = self.playback_epoch.get(cid, 0) + 1
        self.blocked.add(cid)
        self.pending_checks.discard(cid)
        self.checked.discard(cid)
        self.invalidate_scan(cid)
        self.forwards.revoke(cid)
        self.previews.pop(cid, None)
        self.content_versions[cid] = self.content_versions.get(cid, 0) + 1
        if cid in self.active:
            self.due[cid] = time.monotonic() + 300
            kind = "denied" if cid in self.denied_sources else "transient"
            source_health.journal(self.path, cid, kind, reason, code)
        src = str(cid)
        self.prompt_origins = {proof for proof in self.prompt_origins if proof[0] != src}
        if self.prompt_verified or self.prompt_retry:
            with store.transaction(self.path) as db:
                for (key,) in db.execute("SELECT id FROM prompt_decisions WHERE source=?", (src,)):
                    self.prompt_verified.discard(key)
                    self.prompt_retry.pop(key, None)

    async def read_call(self, method, *, chat_id, **kwargs):
        if chat_id in self.left and method != "getChat":
            raise TelegramError(403)
        if chat_id in self.dialogs.banned.values():
            raise TelegramError(403, channel_private=True)
        try:
            result = await self.call(method, chat_id=chat_id, **kwargs)
        except TelegramError as exc:
            if exc.channel_private or (
                exc.code == 403 and method in (
                    "getChat", "getChatHistory", "getForumTopicHistory", "getMessage"
                )
            ):
                self.unavailable(chat_id, reason=method, code=exc.code)
            raise
        if chat_id in self.dialogs.banned.values():
            raise TelegramError(403, channel_private=True)
        return result

    @staticmethod
    def invalidate_original(db, src, mid):
        db.execute(
            """DELETE FROM feed_reads WHERE source=? AND
               (mid=? OR ? IN (SELECT value FROM json_each(parts)))""",
            (src, mid, mid),
        )
        store.invalidate_prompt(db, src, mid)
        album = db.execute(
            "SELECT mid FROM album_parts WHERE source=? AND part=?", (src, mid)
        ).fetchone()
        if album and album[0] != mid:
            store.invalidate_prompt(db, src, album[0])
        store.invalidate_origin(db, src, album[0] if album else mid)
        return album

    def changed_content(self, cid, mid):
        with store.transaction(self.path) as db:
            src = str(cid)
            album = self.invalidate_original(db, src, mid)
            if self.clear_annotations(db, [(src, album[0] if album else mid)]):
                store._refresh(db)
            if cid not in self.active:
                return
            if cid in self.scan_tokens:
                self.invalidate_scan(cid)
                self.due[cid] = 0
            if invalidate_album(db, cid, mid):
                self.invalidate_scan(cid)
                self.due[cid] = 0
                return
            # TDLib supplies the real edit_date on the message, not in this event.
            # Re-fetch through the normal unread scan instead of inventing a revision.
            if db.execute(
                "DELETE FROM posts WHERE source=? AND mid=? AND seen=0", (str(cid), mid)
            ).rowcount:
                db.execute(
                    "UPDATE scans SET cursor=0,high=0,synced=min(synced,?) WHERE source=?",
                    (mid - 1, str(cid)),
                )
                self.invalidate_scan(cid)
                self.due[cid] = 0

    @staticmethod
    def clear_annotations(db, keys):
        changes = db.executemany("DELETE FROM corrections WHERE source=? AND mid=?", keys).rowcount
        changes += db.executemany(
            "DELETE FROM ad_exceptions WHERE source=? AND mid=?", keys
        ).rowcount
        return bool(changes)

    def purge_deleted(self, cid, mids):
        if cid in self.active and cid in self.scan_tokens:
            self.invalidate_scan(cid)
            self.due[cid] = 0
        src = str(cid)
        with store.transaction(self.path) as db:
            affected = set(mids)
            corrected = False
            for mid in mids:
                part = self.invalidate_original(db, src, mid)
                if part:
                    affected.add(part[0])
                    corrected |= self.clear_annotations(db, [(src, part[0])])
                    if cid in self.active and invalidate_album(db, cid, mid):
                        self.invalidate_scan(cid)
                        self.due[cid] = 0
            keys = [(src, mid) for mid in affected]
            feed_state.forget(db, keys)
            graded = db.executemany("DELETE FROM ratings WHERE source=? AND mid=?", keys).rowcount
            corrected |= self.clear_annotations(db, keys)
            db.executemany("DELETE FROM posts WHERE source=? AND mid=?", keys)
            db.executemany("DELETE FROM audit WHERE source=? AND mid=?", keys)
            db.executemany("DELETE FROM bookmarks WHERE source=? AND mid=?", keys)
            if graded or corrected:
                self.reset_predictions(db)
        # A skipped post may have been compacted already. Keep only identifiers,
        # including album parts, for tabs still displaying the previous feed.
        self.feed_removed.update((src, str(mid)) for mid in affected)
        if len(self.feed_removed) > 512:
            self.feed_epoch = secrets.token_hex(8)
            self.feed_removed.clear()

    @staticmethod
    def reset_predictions(db):
        db.execute("DELETE FROM predictions")
        db.execute("UPDATE jobs SET score=NULL,model=NULL")
        db.execute("UPDATE pilot SET requested=1,model=NULL,samples=0")
        store._refresh(db)

    def revoke(self, cid, *, reason="updateChatHasProtectedContent"):
        was_active = cid in self.active
        self.access_changed(cid)
        self.playback_epoch[cid] = self.playback_epoch.get(cid, 0) + 1
        self.forwards.revoke(cid)
        self.active.discard(cid)
        self.pending_checks.discard(cid)
        self.excluded.add(cid)
        self.invalidate_scan(cid)
        self.checked.discard(cid)
        self.due.pop(cid, None)
        with store.transaction(self.path) as db:
            src = str(cid)
            count = source_health.snapshot(db, src) if was_active else None
            store.suspend_private(db, src)
            store.exclude(db, src, temporary=True)
            db.execute(
                """DELETE FROM posts WHERE source=? AND NOT EXISTS(
                   SELECT 1 FROM private_posts x WHERE x.source=posts.source AND x.mid=posts.mid)""",
                (src,),
            )
            db.execute("DELETE FROM audit WHERE source=?", (src,))
            db.execute(
                """DELETE FROM bookmarks WHERE source=? AND NOT EXISTS(
                   SELECT 1 FROM private_posts x WHERE x.source=bookmarks.source
                   AND x.mid=bookmarks.mid)""",
                (src,),
            )
            self.reset_predictions(db)
        if was_active:
            source_health.journal(self.path, cid, "denied", reason, outcome="revoked", count=count)

    def left_channel(self, cid):
        """Keep owner decisions, but remove content and stale access after a confirmed exit."""
        src = str(cid)
        with store.transaction(self.path) as db:
            count = source_health.snapshot(db, src)
            store.exclude(db, src)
            db.execute("UPDATE sources SET excluded=0 WHERE id=?", (src,))
            db.execute("INSERT OR IGNORE INTO left_channels VALUES(?)", (src,))
            db.execute("UPDATE posts SET body='' WHERE source=?", (src,))
            db.execute("DELETE FROM audit WHERE source=?", (src,))
            self.reset_predictions(db)
        self.left.add(cid)
        self.active.discard(cid)
        self.excluded.discard(cid)
        self.due.pop(cid, None)
        self.unavailable(cid)
        self.chats.pop(cid, None)
        self.memberships.pop(cid, None)
        for window, (opened, _) in list(self.views.items()):
            if opened == cid:
                del self.views[window]
        self.read_changed(cid)
        source_health.journal(self.path, cid, "left", "leaveChat", outcome="left", count=count)

    def restore_channel(self, cid):
        if cid in self.left:
            with store.transaction(self.path) as db:
                db.execute("DELETE FROM left_channels WHERE id=?", (str(cid),))
            self.left.discard(cid)
            self.blocked.discard(cid)

    async def load(self, key):
        if key in self.loads or key in self.full:
            return
        self.loads.add(key)
        try:
            cl = {"@type": "chatListArchive" if key == "archive" else "chatListMain"}
            if key not in ("main", "archive"):
                cl = {"@type": "chatListFolder", "chat_folder_id": int(key)}
            while self.tg.state == "ready":
                await self.call("loadChats", chat_list=cl, limit=100)
                await asyncio.sleep(0.3)
        except TelegramError as exc:
            if exc.code == 404:
                self.full.add(key)
            elif exc.code in (401, 429):
                raise
        finally:
            self.loads.discard(key)

    def directory(self, key):
        if key == "unread":
            return {
                "nextChannels": self.next_channels(limit=len(self.chats)),
                "readRevision": self.read_revision,
            }
        if key == "targets":
            rows = sorted(
                self.chats.values(),
                key=lambda c: (c["saved"], max(c["positions"].values(), default=0)),
                reverse=True,
            )
            return {
                "chats": [
                    {
                        k: c[k]
                        for k in ("id", "name", "avatar", "saved", "group", "forum", "channel")
                    }
                    for c in rows
                    if c["saved"] or any(c["positions"].values())
                ]
            }
        if key not in ("active", "main", "archive") and key not in self.folders:
            raise TelegramError(404)
        if key != "active" and key not in self.full:
            self.tg.background(self.load(key))
        rows = []
        for cid, c in self.chats.items():
            pos = c["positions"].get(key, 0)
            included = cid in self.active if key == "active" else bool(pos)
            if c.get("forum") and (included or any(c["positions"].values())):
                self.forums.watch(cid, background=not included)
            if not included:
                continue
            row = dict(c, active=cid in self.active, analyzable=can_analyze(self, cid))
            if c.get("forum"):
                row.update(
                    self.forums.last_message(cid),
                    chatUnread=c["unread"],
                    unread=self.forums.badge(cid),
                    topicUnread=self.forums.counts.get(cid),
                    topicPage=self.forums.heads.get(cid),
                )
            rows.append(row)
        rows.sort(key=lambda c: (c["positions"].get(key, 0), int(c["id"])), reverse=True)
        order = list(self.folders)
        order.insert(self.main_position, "main")
        return {
            "chats": rows,
            "order": order,
            "folders": self.folders,
            "counts": self.folder_counts(),
            "nextChannels": self.next_channels(),
            "readRevision": self.read_revision,
            "feedRevision": self.feed_revision(),
            "total": len(self.active),
            "paused": self.paused,
            "loading": key != "active" and key not in self.full,
        }

    async def chat(self, cid):
        version = self.content_versions.get(cid, 0)
        chat = await self.read_call("getChat", chat_id=cid)
        if version != self.content_versions.get(cid, 0):
            raise TelegramError(409)
        if chat["id"] != cid or chat["type"]["@type"] == "chatTypeSecret":
            raise TelegramError(403)
        self.remember(chat)
        if cid in self.dialogs.banned.values() or self.chats.get(cid, {}).get("visibility") == "denied":
            raise TelegramError(403, channel_private=True)
        return chat

    async def confirm_visibility(self, cid):
        gid = self.channel_groups.get(cid)
        if not gid or self.chats[cid].get("visibility") is not None:
            return
        version = self.content_versions.get(cid, 0)
        try:
            group = await self.call("getSupergroup", supergroup_id=gid)
        except TelegramError as exc:
            if exc.channel_private:
                self.unavailable(cid, reason="getSupergroup", code=exc.code)
            raise
        if group.get("id") != gid or version != self.content_versions.get(cid, 0):
            raise TelegramError(409)
        self.dialogs.update({"@type": "updateSupergroup", "supergroup": group})

    async def message(self, cid, mid):
        return await self.read_call("getMessage", chat_id=cid, message_id=mid)

    async def expand_rich(self, msg):
        doc = rich.document(msg)
        if not doc or doc.get("is_full", True):
            return msg
        async with self.rich_slots:
            full = await self.read_call(
                "getFullRichMessage", chat_id=msg["chat_id"], message_id=msg["id"]
            )
        return dict(msg, content=dict(msg["content"], message=full))

    async def read_all(self, cid, scope="channel", through=None):
        current = await self.chat(cid)
        if current["id"] != cid or current["type"]["@type"] not in (
            "chatTypeSupergroup", "chatTypeBasicGroup", "chatTypePrivate"
        ):
            raise TelegramError(403)
        expected = "channel" if channel(current) else "forum" if self.chats[cid]["forum"] else "chat"
        if scope != expected or (through is not None and (scope != "channel" or through <= 0)):
            raise TelegramError(403)
        boundary = current.get("last_read_inbox_message_id") or 0
        if scope == "forum":
            await self.forums.read_all(cid)
        elif current["unread_count"] and (not through or through > boundary):
            last = current.get("last_message")
            if through:
                # A newer post can arrive between the tap and getChat.
                if not last or last["id"] != through:
                    last = await self.message(cid, through)
                if not published(last, cid) or last["id"] != through:
                    raise TelegramError(409)
            elif not published(last, cid):
                last = next((m for m in await self.page(cid, limit=20) if published(m, cid)), None)
            if not last:
                raise TelegramError(409)
            await self.read_call(
                "viewMessages",
                chat_id=cid,
                message_ids=[last["id"]],
                source={"@type": "messageSourceChatHistory"},
                force_read=True,
            )
            boundary = max(boundary, last["id"])
        if current.get("is_marked_as_unread"):
            await self.call("toggleChatIsMarkedAsUnread", chat_id=cid, is_marked_as_unread=False)
        self.previews.pop(cid, None)
        return boundary

    @property
    def opened(self):
        return self.views.get(window_id.get(), (None, 0))[0]

    @opened.setter
    def opened(self, cid):
        self.views[window_id.get()] = (cid, self.topic)

    @property
    def topic(self):
        return self.views.get(window_id.get(), (None, 0))[1]

    @topic.setter
    def topic(self, topic):
        self.views[window_id.get()] = (self.opened, topic)

    async def release(self, key):
        async with self.chat_lock:
            previous = self.views.pop(key, (None, 0))[0]
            if previous and not any(c == previous for c, _ in self.views.values()):
                with suppress(TelegramError):
                    await self.call("closeChat", chat_id=previous)

    async def switch(self, cid, topic=0):
        async with self.chat_lock:
            info = await self.dialogs.topic(cid, topic) if topic else None
            await self._switch(cid)
            self.topic = topic
            return info

    async def _switch(self, cid):
        if cid == self.opened:
            return
        if cid and not any(c == cid for c, _ in self.views.values()):
            await self.chat(cid)
            await self.read_call("openChat", chat_id=cid)
        previous = self.opened
        self.opened = cid or None
        if previous and not any(c == previous for c, _ in self.views.values()):
            with suppress(TelegramError):
                await self.call("closeChat", chat_id=previous)

    async def page(self, cid, start=0, offset=0, limit=40):
        reply = await self.read_call(
            "getChatHistory",
            chat_id=cid,
            from_message_id=start,
            offset=offset,
            limit=limit,
            only_local=False,
        )
        return reply["messages"]

    async def parts(self, m):
        return await albums.around(
            m, lambda anchor, offset: self.page(m["chat_id"], anchor, offset, 22)
        )

    def reply_preview(self, m, index=None):
        reply = m.get("reply_to")
        if not reply or m.get("restriction_info") or reply.get("@type") == "messageReplyToStory":
            return None
        cid, mid = reply.get("chat_id", 0), reply.get("message_id", 0)
        original = (index or {}).get((cid, mid))
        target = original or reply
        author = self.dialogs.author(reply.get("origin") or target.get("sender_id") or {})
        quote = ((reply.get("quote") or {}).get("text") or {}).get("text", "")
        if (
            target.get("restriction_info")
            or target.get("self_destruct_type")
            or (target.get("content") or {}).get("is_secret")
        ):
            text = "Сообщение недоступно"
        else:
            content = target.get("content") or {}
            text = quote or (body(target) if content else "")
            if not text and content:
                text = {
                    "messagePhoto": "Фото",
                    "messageVideo": "Видео",
                    "messageVoiceNote": "Голосовое сообщение",
                    "messageVideoNote": "Видеосообщение",
                    "messageAnimation": "GIF",
                    "messageAudio": "Аудио",
                    "messageSticker": "Стикер",
                }.get(content.get("@type"), "Вложение")
        return {
            "source": str(cid),
            "mid": str(mid),
            "via": str(m["id"]),
            "author": (author or {}).get("name"),
            "text": text[:240],
            "pending": bool(mid and not original and (not author or not text)),
        }

    def bundle(self, parts, index=None):
        m = parts[-1]
        info = next((x["forward_info"] for x in parts if x.get("forward_info")), None)
        forward = None
        if info:
            origin = info["origin"]
            forward = self.dialogs.author(origin) or {
                "name": "Канал" if origin["@type"] == "messageOriginChannel" else "Скрытый источник"
            }
            forward["person"] = origin["@type"] in ("messageOriginUser", "messageOriginHiddenUser")
            if origin["@type"] == "messageOriginChannel" and origin.get("message_id"):
                forward = dict(
                    forward, chat=str(origin["chat_id"]), mid=str(origin["message_id"]),
                    ref=self.origins.reference(parts),
                )
            signature = origin.get("author_signature")
            if signature:
                forward = dict(forward, signature=signature)
        author = self.dialogs.author(m.get("sender_id") or {})
        reply = self.reply_preview(next((p for p in parts if p.get("reply_to")), m), index)
        result = dict(
            present(m),
            revision=max(p.get("edit_date") or p["date"] for p in parts),
            **interactions.summary(m, self.dialogs),
            menuStamp=interactions.message_stamp(parts),
            author=author,
            forwarded=forward,
            reply=(reply or {}).get("text", ""),
            replyTo=reply,
            signature=m.get("author_signature"),
            first=str(parts[0]["id"]),
        )
        if result.get("media") and result["kind"] in ("messageVoiceNote", "messageVideoNote"):
            from . import gallery

            gallery.allow_playback(self, m, result)
        if len(parts) > 1:
            target = next(
                (
                    x
                    for x in parts
                    if (x.get("interaction_info") or {}).get("reactions") or x.get("reply_markup")
                ),
                parts[0],
            )
            result.update(
                interactions.summary(target, self.dialogs), interactionId=str(target["id"])
            )
            result["pinned"] = bool(parts[0].get("is_pinned"))
            result["parts"] = [present(x) for x in parts]
            result["body"] = combined(parts)
        result["rateable"] = all(can_process(self, x) for x in parts)
        result["exportable"] = can_export(self, parts)
        if not result["exportable"]:
            result["saveable"] = False
            for part in result.get("parts", []):
                part.update(saveable=False, exportable=False)
        return result

    async def preview_channel(self, cid):
        if not self.chats.get(cid, {}).get("channel"):
            raise TelegramError(403)
        if self.preview_slots.locked():
            raise TelegramError(429)
        async with self.preview_slots:
            try:
                async with asyncio.timeout(2):
                    return await self.history(cid, 0, "first", preview=True)
            except TimeoutError:
                raise TelegramError(504) from None

    async def history(
        self, cid, anchor, direction, topic=0, topic_info=None, *, preview=False, tail=False
    ):
        revision = self.interactions.revision
        if cid not in self.chats:
            raise TelegramError(404)
        epoch = self.playback_epoch.get(cid, 0)
        open_history = not preview and direction != "inspect"

        def check_history_access():
            if (
                cid in self.dialogs.banned.values()
                or self.chats.get(cid, {}).get("visibility") == "denied"
                or self.playback_epoch.get(cid, 0) != epoch
            ):
                raise TelegramError(403, channel_private=True)
            if open_history and (cid, topic) != (self.opened, self.topic):
                raise TelegramError(409)

        check_history_access()
        c = dict(self.chats[cid])
        if tail and (preview or direction != "first" or topic or not c["channel"] or anchor <= 0):
            raise TelegramError(403)
        if topic:
            info = topic_summary(topic_info or await self.dialogs.topic(cid, topic))
            c.update(boundary=int(info["boundary"]), unread=info["unread"])
        if not anchor and direction == "first" and c["unread"]:
            anchor = c["boundary"] or 0
        newer = direction == "after"
        initial = direction == "first" and not topic and c.get("channel") and not tail
        version = (
            self.content_versions.get(cid, 0),
            c["boundary"],
            c["unread"],
            c.get("date"),
            c.get("protected"),
        )
        cached = self.previews.get(cid) if initial and cid not in self.blocked else None
        if cached and (cached[0] != version or cached[1] < time.monotonic()):
            self.previews.pop(cid, None)
            cached = None
        if preview and (c["protected"] or cid in self.blocked):
            raise TelegramError(403)

        async def page(start, offset):
            if not topic:
                if preview:
                    return await self.page(cid, start, offset, limit=12)
                return await self.page(cid, start, offset)
            result = await self.read_call(
                "getForumTopicHistory",
                chat_id=cid,
                forum_topic_id=topic,
                from_message_id=start,
                offset=offset,
                limit=40,
            )
            return [m for m in result["messages"] if forum_id(m) == topic]

        offset = -39 if newer else 0
        if anchor and direction == "first" and not tail:
            offset = -6 if preview else -20
        msgs = cached[2] if cached else await page(anchor, offset)
        if not newer and not cached:
            # TDLib may initially return just the one cached last message.
            for _ in range(1 if direction == "first" else 3):
                if not msgs or len(msgs) >= (6 if preview else 18):
                    break
                low = min(m["id"] for m in msgs)
                if direction == "first":
                    # Extra history is optional. Do not hold back an available
                    # message for the entire network timeout. Album edges are
                    # still resolved below before presenting the result.
                    try:
                        async with asyncio.timeout(FIRST_FILL_SECONDS):
                            older = await page(low, 0)
                    except TimeoutError:
                        break
                else:
                    older = await page(low, 0)
                extra = [m for m in older if m["id"] < low]
                if not extra:
                    break
                msgs.extend(extra)
        if not cached:
            msgs = await albums.complete_edges(msgs, page)
        if tail:
            if cid != self.opened or self.topic:
                raise TelegramError(409)
            msgs = [m for m in msgs if m["id"] <= anchor]
            if not any(m["id"] == anchor and published(m, cid) for m in msgs):
                raise TelegramError(409)
        if preview and not cached:
            if (
                version[0] != self.content_versions.get(cid, 0)
                or not msgs
                or (c["unread"] and (not anchor or not any(m["id"] > anchor for m in msgs)))
            ):
                raise TelegramError(409)
            if len(self.previews) >= 6:
                self.previews.pop(next(iter(self.previews)))
            expires = time.monotonic() + 12
            self.previews[cid] = (version, expires, msgs)

            def expire():
                if cid in self.previews and self.previews[cid][1] == expires:
                    self.previews.pop(cid)

            asyncio.get_running_loop().call_later(12, expire)
        elif cached and not preview:
            self.previews.pop(cid, None)
        if direction in ("after", "before"):
            msgs = [m for m in msgs if (m["id"] > anchor if newer else m["id"] < anchor)]
        if c["channel"] and (c["protected"] or any(m.get("can_be_saved") is False for m in msgs)):
            await self.confirm_visibility(cid)
        check_history_access()
        # Only a fresh page in the open chat can lift a temporary media denial.
        # Active sources still require scan() to restore their processing proofs.
        if (
            cid in self.blocked and cid not in self.active
            and open_history and not cached
            and msgs and all(m["chat_id"] == cid for m in msgs)
        ):
            self.blocked.discard(cid)
        groups = albums.groups(msgs)
        mids = [parts[-1]["id"] for parts in groups]
        placeholders = ",".join("?" for _ in mids)
        with store.transaction(self.path) as db:
            ratings = (
                {
                    r["mid"]: r["label"]
                    for r in db.execute(
                        f"SELECT mid,label FROM ratings WHERE source=? AND mid IN ({placeholders})",
                        (str(cid), *mids),
                    )
                }
                if mids
                else {}
            )
            blocked = db.execute("SELECT excluded FROM sources WHERE id=?", (str(cid),)).fetchone()
        index = {(x["chat_id"], x["id"]): x for x in msgs}
        messages = [
            dict(self.bundle(parts, index), label=ratings.get(parts[-1]["id"])) for parts in groups
        ]
        if open_history:
            await self.interactions.prepare(groups, messages, topic, revision)
            check_history_access()
        return {
            "revision": revision,
            "replyMarkup": c.get("replyMarkup"),
            "gap": direction == "first" and not tail
            and c["unread"] > 0
            and not c["boundary"]
            and len(msgs) < c["unread"],
            "messages": messages,
            "excluded": bool(blocked and blocked[0]),
            "boundary": str(c["boundary"] or 0),
            "unread": c["unread"],
        }

    async def decide(self, cid, mid, label, *, impression=None):
        version = self.content_versions.get(cid, 0)
        epoch = self.prompt_epoch
        chat = await self.chat(cid)
        if self.chats[cid].get("protected"):
            await self.confirm_visibility(cid)
        if not can_analyze(self, cid):
            raise TelegramError(403)
        proof = self.content_versions.get(cid, 0)
        m = await self.message(cid, mid)
        if not published(m, cid) or m["id"] != mid:
            raise TelegramError(403)
        parts = await self.parts(m)
        if proof != self.content_versions.get(cid, 0) and not (impression and impression.stamp):
            raise TelegramError(409)
        if any(x.get("can_be_saved") is False for x in parts):
            await self.confirm_visibility(cid)
        if parts[-1]["id"] != mid or not all(
            x["chat_id"] == cid and can_process(self, x) for x in parts
        ):
            raise TelegramError(403)
        if impression and impression.stamp:
            from .feed_reads import verify

            verify(self, cid, impression, parts, version, epoch)
        elif (impression and impression.revision is not None
              and impression.revision != max(p.get("edit_date") or p["date"] for p in parts)):
            feed_state.conflict()
        with store.transaction(self.path) as db:
            if not store.room(db, self.path):
                raise TelegramError(507)
            if impression and impression.mode:
                from .feed_reads import members

                _, row, _, replay = feed_state.validate(db, impression)
                if replay:
                    return feed_state.apply(db, impression, self)
                if row["present"] and members(db, str(cid), mid) != [p["id"] for p in parts]:
                    feed_state.conflict()
                boundary = self.chats[cid].get("boundary") or 0
                if mid <= boundary:
                    if impression.mode != "saved" and label in ("seen", "exposed", "unread"):
                        feed_state.conflict()
                    store.read_to(db, str(cid), boundary)
                if mid <= max(boundary, row["read_until"] or 0) and label in (*store.LABELS, "remove"):
                    # The inbox may already have compacted the card or its album.
                    # Rebuild only from the freshly verified original, below the boundary.
                    original(db, parts, protected=self.chats[cid].get("protected", False))
                    store.mark(db, str(cid), mid)
                return feed_state.apply(db, impression, self)
            if chat.get("last_read_inbox_message_id") is not None:
                store.read_to(db, str(cid), chat["last_read_inbox_message_id"])
            original(db, parts, protected=self.chats[cid].get("protected", False))
            feed_state.manual(db, str(cid), mid, label,
                              revision=impression.revision if impression else None,
                              stamp=impression.stamp if impression else None)
        self.active.add(cid)
        self.due[cid] = 0

    async def sync(self):
        while self.tg.state == "ready" and not self.tg.stopping:
            try:
                await self.origins.check_pending()
            except TelegramError as exc:
                if exc.code in (401, 429):
                    await asyncio.sleep(60)
                    continue
            now = time.monotonic()
            cid = min(self.due, key=self.due.get, default=None)
            if cid is None or self.due[cid] > now:
                await asyncio.sleep(1)
                continue
            self.due[cid] = now + 300
            try:
                with store.transaction(self.path) as db:
                    self.paused = not store.room(db, self.path)
                if self.paused:
                    self.due[cid] = now + 30
                    await asyncio.sleep(10)
                    continue
                await self.scan(cid)
            except TelegramError as exc:
                if exc.code == 401:
                    for source in self.checked:
                        self.access_changed(source)
                    self.checked.clear()
                    self.completed_scans.clear()
                    self.scan_tokens.clear()
                    self.reset_prompt_proofs()
                if exc.code in (400, 404) and not exc.channel_private:
                    self.due[cid] = time.monotonic() + 15
                if exc.code in (401, 429):
                    log.warning("Telegram synchronization paused (code %d)", exc.code)
                    await asyncio.sleep(60)
            await asyncio.sleep(0.45)

    async def scan_step(self, cid, token, method, request):
        try:
            return await request
        except TelegramError as exc:
            if self.scan_tokens.get(cid) is token:
                self.check_failed(cid, method, exc.code)
            raise

    async def scan_history(self, cid, cursor):
        msgs = await self.page(cid, cursor, limit=64)
        if any(msg["chat_id"] != cid for msg in msgs):
            raise TelegramError(409)
        return await albums.complete_edges(
            msgs, lambda anchor, offset: self.page(cid, anchor, offset, 22)
        )

    async def scan(self, cid):
        # A cached getChat alone cannot establish access to the history.
        self.completed_scans.discard(cid)
        token = self.scan_tokens[cid] = object()
        chat = await self.scan_step(cid, token, "getChat", self.chat(cid))
        if self.scan_tokens.get(cid) is not token:
            return
        src = str(cid)
        boundary = chat.get("last_read_inbox_message_id")
        if not self.chats[cid].get("channel") or boundary is None or cid not in self.active:
            return
        if self.chats[cid].get("visibility") is None:
            with store.transaction(self.path) as db:
                pending = db.execute(
                    "SELECT 1 FROM private_posts WHERE source=? LIMIT 1", (src,)
                ).fetchone()
            if pending or self.chats[cid].get("protected"):
                await self.scan_step(cid, token, "getSupergroup", self.confirm_visibility(cid))
                if self.chats[cid].get("visibility") is None:
                    return
        if self.scan_tokens.get(cid) is not token:
            return
        with store.transaction(self.path) as db:
            db.execute("INSERT OR IGNORE INTO scans(source) VALUES(?)", (src,))
            cursor, high, synced = db.execute(
                "SELECT cursor,high,synced FROM scans WHERE source=?", (src,)
            ).fetchone()
        scan_start = (cursor, high, synced)
        msgs = await self.scan_step(cid, token, "getChatHistory", self.scan_history(cid, cursor))
        latest = (chat.get("last_message") or {}).get("id", 0)
        missing_head = False
        if cursor and not msgs and cid not in self.checked:
            # A cached cursor can outlive access. Verify the head, then retry the
            # same page. A verified empty tail or the anchor alone ends the scan.
            if self.scan_tokens.get(cid) is not token:
                return
            head = await self.scan_step(cid, token, "getChatHistory", self.scan_history(cid, 0))
            if self.scan_tokens.get(cid) is not token:
                return
            missing_head = latest > max((msg["id"] for msg in head), default=0)
            if not missing_head:
                msgs = await self.scan_step(
                    cid, token, "getChatHistory", self.scan_history(cid, cursor)
                )
                # The head can already include the missing interval even if the
                # repeated cursor lookup returns an empty tail.
                merged = {msg["id"]: msg for msg in head if msg["id"] < cursor}
                merged.update((msg["id"], msg) for msg in msgs)
                msgs = [merged[mid] for mid in sorted(merged, reverse=True)]
        if any(msg.get("can_be_saved") is False for msg in msgs):
            await self.scan_step(cid, token, "getSupergroup", self.confirm_visibility(cid))
            if self.chats[cid].get("visibility") is None:
                return
        if (
            cid not in self.active
            or self.tg.state != "ready"
            or self.scan_tokens.get(cid) is not token
        ):
            return
        if cursor:
            msgs = [m for m in msgs if m["id"] < cursor]
        high = max([high, *[m["id"] for m in msgs]])
        low = min((m["id"] for m in msgs), default=0)
        with store.transaction(self.path) as db:
            state = db.execute(
                "SELECT cursor,high,synced FROM scans WHERE source=?", (src,)
            ).fetchone()
            if not state or tuple(state) != scan_start:
                return
            row = db.execute(
                "SELECT read_until FROM sources WHERE id=? AND active", (src,)
            ).fetchone()
            if not row or not store.room(db, self.path):
                return
            stop = max(row[0] or 0, boundary, synced)
            incomplete = missing_head or not cursor and (
                latest > max(stop, high) or (latest and not msgs and cid not in self.checked)
            )
            if incomplete:
                # An empty cached page cannot confirm access to a known head.
                self.due[cid] = time.monotonic() + 15
            else:
                restored = cid in self.blocked or cid in self.pending_checks
                self.blocked.discard(cid)
                store.read_to(db, src, boundary)
                for parts in albums.groups(msgs):
                    if not all(can_process(self, x) and x["chat_id"] == cid for x in parts):
                        continue
                    if parts[-1]["id"] > stop:
                        original(db, parts, protected=self.chats[cid].get("protected", False))
                    else:
                        # Learn edges of already queued posts on the next ordinary scan.
                        remember_reply(db, parts)
                store.compact(db, src)
                if low <= stop:
                    db.execute(
                        "UPDATE scans SET cursor=0,high=0,synced=? WHERE source=?",
                        (max(high, synced), src),
                    )
                else:
                    db.execute("UPDATE scans SET cursor=?,high=? WHERE source=?", (low, high, src))
                    self.due[cid] = time.monotonic()
        if incomplete:
            self.check_failed(cid, "incompleteHistory", None)
            return
        if restored:
            self.pending_checks.discard(cid)
            self.access_changed(cid)
            self.pending_recovery_log.add(cid)
        self.checked.add(cid)
        if cid in self.pending_recovery_log and source_health.journal(
            self.path, cid, outcome="recovered"
        ):
            self.pending_recovery_log.discard(cid)
        from .feed_reads import flush

        # A new impression need only verify its target, even during a long initial scan.
        await flush(self, cid, complete=low <= stop)
        if low <= stop and (
            self.scan_tokens.get(cid) is token
            and cid in self.checked
            and cid in self.active
            and self.tg.state == "ready"
        ):
            if latest > max(high, stop):
                self.due[cid] = 0
            else:
                self.completed_scans.add(cid)
        if self.scan_tokens.get(cid) is token:
            self.scan_tokens.pop(cid, None)

    async def examples(self, known, *, offset=0, semantic=False, topics=False, ads=False):
        with store.transaction(self.path) as db:
            version = pilot.config(db)["version"]
            rows = pilot.examples(db, topics and semantic, offset, ads and semantic)
        keys = {}
        fresh = {}
        meta = {}
        proofs = {}
        edited = {}
        processed = 0
        for r in rows:
            if semantic and len(fresh) >= 16:
                break
            processed += 1
            key = pilot.identity(r)["key"]
            if r["context_stamp"]:
                key = pilot.token(key, r["context_stamp"])
            cid = int(r["source"])
            chat = self.chats.get(cid)
            if (
                cid in self.left or cid in self.blocked or cid in self.pending_checks
                or cid in self.dialogs.banned.values()
            ):
                continue
            if r["excluded"] and (not chat or key not in known):
                continue
            if chat and not can_analyze(self, cid):
                continue
            if r["private"] and (not chat or chat.get("visibility") != "private"):
                continue
            if not semantic and (not chat or r["label"] in ("repeat", "style", "ad")):
                continue
            proofs[key] = (
                cid, self.content_versions.get(cid, 0), cid in self.checked,
                self.access_epoch.get(cid, 0),
            )
            keys[key] = r["label"]
            meta[key] = pilot.identity(r)
            meta[key]["key"] = key
            if topics and r["topic"]:
                meta[key]["broadTopic" if r["broad"] else "topic"] = r["topic"]
            if ads and r["not_ad"]:
                meta[key]["notAd"] = True
            if key in known or len(fresh) >= 16 or not chat or not r["active"]:
                continue
            if (r["private"] or chat.get("protected")) and int(r["source"]) not in self.checked:
                continue
            try:
                m = await self.message(int(r["source"]), r["mid"])
                if m.get("chat_id") != cid or m.get("id") != r["mid"]:
                    continue
                parts = await self.parts(m)
                if not parts or parts[-1]["id"] != r["mid"] or not all(
                    p["chat_id"] == int(r["source"]) and can_process(self, p) for p in parts
                ):
                    continue
                revision = max(p.get("edit_date") or p["date"] for p in parts)
                if revision > r["revision"] and any(p.get("edit_date") == revision for p in parts):
                    if parts[0]["date"] == r["published"] and all(
                        albums.key(p) == albums.key(m) for p in parts
                    ):
                        edited[key] = r, [p["id"] for p in parts], bool(albums.key(m))
                elif revision == r["revision"]:
                    if r["vote_stamp"] and (
                        interactions.message_stamp(parts) != r["vote_stamp"]
                    ):
                        continue
                    text = combined(parts)
                    if r["context_stamp"]:
                        if not self.cloud or interactions.message_stamp(parts) != r["context_stamp"]:
                            continue
                        summary = self.cloud.cipher.decrypt(r["context_data"]).decode()
                        text = "\n".join(filter(None, (text, summary)))
                    fresh[key] = text
            except TelegramError as exc:
                if exc.code in (401, 429):
                    raise
                continue
        # An update while fetching a later example can invalidate every earlier
        # label, metadata record and body from the same source.
        for key, (cid, proof, checked, epoch) in proofs.items():
            if (
                self.content_versions.get(cid, 0) != proof
                or self.access_epoch.get(cid, 0) != epoch
                or (checked and cid not in self.checked)
                or cid in self.blocked
                or (cid in self.chats and not can_analyze(self, cid))
            ):
                keys.pop(key)
                meta.pop(key)
                fresh.pop(key, None)
                edited.pop(key, None)
        if edited:
            with store.transaction(self.path) as db:
                if pilot.config(db)["version"] == version and self.tg.state == "ready":
                    for key, (row, parts, album) in edited.items():
                        cid = int(row["source"])
                        if cid not in self.active or cid not in self.checked:
                            continue
                        if pilot.mark_stale(db, row, parts, album):
                            keys.pop(key)
                            meta.pop(key)
        if semantic:
            return {
                "version": version,
                "labels": keys,
                "meta": meta,
                "texts": fresh,
                "next": offset + processed if len(rows) == 256 or processed < len(rows) else None,
            }
        return {"labels": keys, "texts": fresh}

    async def chunk(self, file_id, start, count, avatar=False):
        lock = self.file_locks.setdefault(file_id, asyncio.Lock())
        async with lock, asyncio.Lock() if avatar else self.file_slots:
            if shutil.disk_usage(Path(self.tg.config["files_directory"])).free < 16 * 1024**2:
                raise TelegramError(507)
            try:
                await self.call(
                    "downloadFile",
                    file_id=file_id,
                    priority=4 if avatar else 16,
                    offset=start,
                    limit=count,
                    synchronous=True,
                    timeout=40,
                )
                part = await self.call("readFilePart", file_id=file_id, offset=start, count=count)
                data = base64.b64decode(part["data"])
                if count and len(data) != count:
                    raise TelegramError(502)
                return data
            except (TelegramError, asyncio.CancelledError):
                with suppress(TelegramError):
                    await self.call("cancelDownloadFile", file_id=file_id, only_if_pending=False)
                raise
            finally:
                with suppress(TelegramError):
                    await self.call("deleteFile", file_id=file_id)

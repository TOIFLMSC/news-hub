import asyncio
import gzip
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException, Request

from news_hub import albums, store
from news_hub.api import create_app
from news_hub.forward import Draft, Story, fingerprint
from news_hub.http_reader import Access, register
from news_hub.reader import Reader, link_media, original, present
from news_hub.telegram import TelegramError


def msg(mid, album="0", chat=101):
    return {
        "id": mid,
        "chat_id": chat,
        "date": mid,
        "media_album_id": album,
        "sender_id": {"@type": "messageSenderUser", "user_id": 4},
        "content": {"@type": "messageText", "text": {"text": "demo " + str(mid)}},
    }


def chat(cid):
    return {
        "id": cid,
        "title": "Demo",
        "type": {"@type": "chatTypePrivate", "user_id": cid},
        "view_as_topics": True,
        "unread_count": 0,
    }


class ReaderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.db"
        store.migrate(self.path)
        self.r = Reader(SimpleNamespace(me=5, path=self.path, state="ready", call=AsyncMock()))
        self.r.remember(chat(101))
        self.r.opened = 101

    async def test_reply_with_id_only_and_other_chat(self):
        r = self.r
        r.update({"@type": "updateUser", "user": {"id": 4, "first_name": "Marina"}})
        answer = dict(msg(2), reply_to={"chat_id": 101, "message_id": 1})
        index = {(101, 1): msg(1)}
        result = r.bundle([answer], index)
        self.assertEqual(result["reply"], "demo 1")
        self.assertEqual(result["replyTo"]["author"], "Marina")
        answer["reply_to"]["chat_id"] = 102
        external = r.bundle([answer], index)
        self.assertFalse(external["reply"])
        self.assertTrue(external["replyTo"]["pending"])

    async def test_unread_deltas(self):
        r = self.r
        r.full.add("main")
        r.folders = {"2": "Two", "3": "Other"}
        r.chats[101].update(unread=8, positions={"main": 1, "2": 12, "3": 0})
        d = r.directory("main")
        self.assertEqual(d["counts"]["2"], 1)
        self.assertEqual(d["counts"]["3"], 0)
        r.update(
            {
                "@type": "updateChatReadInbox",
                "chat_id": 101,
                "last_read_inbox_message_id": 7,
                "unread_count": 0,
            }
        )
        delta = await r.unread(d["readRevision"])
        self.assertEqual(delta["counts"]["2"], 0)
        self.assertEqual(delta["changed"]["101"], 0)

    async def test_unread_membership_is_independent_of_position(self):
        r = self.r
        main = {"@type": "chatListMain"}
        archive = {"@type": "chatListArchive"}
        r.remember(dict(chat(101), unread_count=1, positions=[{"list": main, "order": 4}],
                        chat_lists=[archive]))
        self.assertEqual(r.folder_counts()["main"], 0)
        self.assertEqual(r.folder_counts()["archive"], 1)
        rev = r.read_revision
        r.update({"@type": "updateChatRemovedFromList", "chat_id": 101, "chat_list": archive})
        r.update({"@type": "updateChatAddedToList", "chat_id": 101, "chat_list": main})
        self.assertGreater(r.read_revision, rev)
        self.assertEqual(r.folder_counts()["main"], 1)
        self.assertEqual(r.folder_counts()["archive"], 0)
        r.update({"@type": "updateChatPosition", "chat_id": 101,
                  "position": {"list": main, "order": 0}})
        self.assertEqual(r.folder_counts()["main"], 1)
        r.update({"@type": "updateChatRemovedFromList", "chat_id": 101, "chat_list": main})
        self.assertEqual(r.folder_counts()["main"], 0)

    async def test_next_channels_are_global_and_follow_unread_posts(self):
        r = self.r
        r.full.add("main")
        main = {"@type": "chatListMain"}
        archive = {"@type": "chatListArchive"}
        custom = {"@type": "chatListFolder", "chat_folder_id": 7}

        def add(cid, date, lists, unread=1, pinned=False, channel=True):
            r.remember({
                **chat(cid),
                "type": {"@type": "chatTypeSupergroup", "supergroup_id": cid, "is_channel": channel},
                "view_as_topics": False,
                "last_message": dict(msg(20, chat=cid), date=date),
                "unread_count": unread,
                "is_marked_as_unread": not unread,
                "last_read_inbox_message_id": 19,
                "chat_lists": lists,
                "positions": [{"list": main, "order": 10000 if pinned else 10}],
            })

        r.remember(dict(chat(101), unread_count=2, last_message=msg(999), chat_lists=[main]))
        add(102, 80, [main], pinned=True)
        add(103, 90, [custom])
        add(104, 100, [custom])
        add(105, 110, [main], unread=0)
        add(106, 120, [])
        add(107, 130, [archive])
        add(108, 140, [archive, custom])
        add(109, 150, [main], channel=False)
        r.active.add(103)
        d = r.directory("main")
        self.assertEqual([c["id"] for c in d["nextChannels"]], ["104", "103", "102"])
        self.assertTrue(d["nextChannels"][1]["active"])
        self.assertNotIn("preview", d["nextChannels"][0])
        self.assertEqual(r.directory("active")["nextChannels"], d["nextChannels"])
        r.update({
            "@type": "updateChatLastMessage", "chat_id": 103,
            "last_message": dict(msg(21, chat=103), date=90),
            "positions": [{"list": custom, "order": 10}],
        })
        r.update({
            "@type": "updateChatReadInbox", "chat_id": 104,
            "unread_count": 0, "last_read_inbox_message_id": 20,
        })
        delta = await r.unread(d["readRevision"])
        self.assertEqual([c["id"] for c in delta["nextChannels"]], ["103", "102"])
        self.assertEqual(delta["nextChannels"][0]["lastMid"], "21")
        self.assertEqual(delta["latest"]["103"], {"lastMid": "21"})
        r.update({"@type": "updateChatAddedToList", "chat_id": 103, "chat_list": archive})
        moved = await r.unread(delta["readRevision"])
        self.assertEqual([c["id"] for c in moved["nextChannels"]], ["102"])
        r.update({"@type": "updateChatRemovedFromList", "chat_id": 103, "chat_list": archive})
        self.assertEqual(r.directory("main")["nextChannels"], delta["nextChannels"])
        for cid in range(110, 125):
            add(cid, cid, [custom])
        top = r.directory("main")["nextChannels"]
        self.assertEqual([int(c["id"]) for c in top], list(range(124, 116, -1)))
        full = r.directory("unread")
        self.assertEqual(full["readRevision"], r.read_revision)
        self.assertEqual(full["nextChannels"][:8], top)
        self.assertEqual([c["id"] for c in full["nextChannels"][-2:]], ["103", "102"])
        r.call.assert_not_awaited()

    async def test_lazy_original_and_deleted_target(self):
        app = FastAPI()
        register(app, SimpleNamespace(state="ready", reader_state=self.r), Access())
        endpoint = next(route.endpoint for route in app.routes if route.name == "reply_preview")
        self.r.update({"@type": "updateUser", "user": {"id": 4, "first_name": "Alice"}})
        self.r.message = AsyncMock(
            return_value=dict(msg(20), reply_to={"chat_id": 101, "message_id": 3})
        )
        self.r.call.return_value = msg(3)
        preview = await endpoint(101, 20)
        self.r.call.assert_awaited_once_with("getRepliedMessage", chat_id=101, message_id=20)
        self.assertEqual((preview["author"], preview["text"]), ("Alice", "demo 3"))
        self.r.call.side_effect = TelegramError(404)
        self.assertFalse((await endpoint(101, 20))["pending"])
        with self.assertRaises(HTTPException):
            await endpoint(102, 20)

    def test_embedded_video_preview_files_only(self):
        m = msg(3)
        player = {
            "@type": "linkPreviewTypeEmbeddedVideoPlayer",
            "url": "https://example.org/player",
            "thumbnail": {
                "sizes": [
                    {"type": "y", "width": 800, "height": 450, "photo": {"id": 4, "size": 25}}
                ]
            },
        }
        m["content"]["link_preview"] = {
            "url": "https://example.org",
            "site_name": "Video",
            "title": "Preview",
            "type": player,
            "description": {"text": "Info"},
        }
        card = present(m)["link"]
        self.assertEqual(card["description"], "Info")
        self.assertEqual(card["media"]["width"], 800)
        self.assertNotIn("media", present(m))
        self.assertNotIn("player", str(card))
        player["video"] = {"width": 360, "height": 640, "video": {"id": 34, "size": 4000}}
        self.assertEqual(link_media(m)[0]["id"], 34)
        self.assertEqual(present(m)["link"]["media"]["mime"], "video/mp4")
        m["restriction_info"] = {"reason": "blocked"}
        self.assertNotIn("link", present(m))
        self.assertIsNone(link_media(m))

    async def test_visible_batch_scoped_to_current_chat(self):
        app = FastAPI()
        register(app, SimpleNamespace(state="ready", reader_state=self.r), Access())
        endpoint = next(route.endpoint for route in app.routes if route.name == "visible")
        for args in [(102, 30, 0, "1,30"), (101, 30, 1, "1,30"), (101, 30, 0, "30,1")]:
            with self.assertRaises(HTTPException):
                await endpoint(*args)
        self.r.call.assert_not_awaited()
        await endpoint(101, 30, 0, ",".join(map(str, range(1, 31))))
        self.assertEqual(self.r.call.await_args.kwargs["message_ids"], list(range(1, 31)))

    async def test_compressed_directory_preserves_order(self):
        r = self.r
        r.folders = {"9": "One", "3": "Two"}
        r.main_position = 1
        r.full.add("main")
        for i in range(200, 250):
            r.remember(dict(chat(i), positions=[{"list": {"@type": "chatListMain"}, "order": i}]))
        app = FastAPI()
        register(app, SimpleNamespace(state="ready", reader_state=r), Access())
        endpoint = next(route.endpoint for route in app.routes if route.name == "directory")
        request = Request({"type": "http", "headers": [(b"accept-encoding", b"gzip, br")]})
        response = await endpoint(request)
        self.assertEqual(response.headers["content-encoding"], "gzip")
        result = json.loads(gzip.decompress(response.body))
        self.assertEqual(result["order"], ["9", "main", "3"])
        self.assertEqual(result, r.directory("main"))

    async def test_warming_feed_does_not_remove_unavailable_posts(self):
        tg = self.r.tg
        tg.status = lambda: {"state": "ready"}
        app = create_app(self.path, "test", tg)
        r = tg.reader_state
        auth = next(route.endpoint for route in app.routes if route.name == "auth")
        self.assertEqual((await auth())["sources"], 0)
        r.checked.add(101)
        r.active.add(101)
        r.remember(chat(101))
        r.chats[101]["channel"] = True
        self.assertEqual((await auth())["sources"], 1)
        with store.transaction(self.path) as db:
            store.read_to(db, "101", 1)
            for n in range(2, 12):
                store.ingest(db, "101", n, n, "demo", 1, kind="channel")
            store.rate(db, "101", 2, "like")
        timeline = next(route.endpoint for route in app.routes if route.name == "timeline")
        pending = set()

        async def missing(cid, mid):
            pending.add(mid)
            try:
                await asyncio.sleep(0 if mid == 3 else 1)
                raise TelegramError(404)
            finally:
                pending.remove(mid)

        r.message = missing
        with self.assertRaises(TelegramError):
            await timeline(prefetch=True)
        self.assertFalse(pending)
        with store.transaction(self.path) as db:
            self.assertEqual(store.status(db)["queued"], 9)
        r.message = AsyncMock(side_effect=TelegramError(404))
        self.assertEqual((await timeline())["queued"], 0)

    async def test_worker_keeps_jobs_after_channel_loss_during_frozen_run(self):
        from news_hub import pilot
        from news_hub.recommendations import Pulse, Report, Run, Score, Scores, Version

        tg = self.r.tg
        app = create_app(self.path, "test", tg)
        api = {route.name: route.endpoint for route in app.routes if route.path.startswith("/worker/v2/")}
        r = tg.reader_state
        with store.transaction(self.path) as db:
            for cid in (101, 202):
                r.active.add(cid)
                r.checked.add(cid)
                r.completed_scans.add(cid)
                r.chats[cid] = {"channel": True, "protected": False}
                store.read_to(db, str(cid), 0)
                db.execute("UPDATE sources SET active=1 WHERE id=?", (str(cid),))
                store.ingest(db, str(cid), 1, 1, "original", 1, kind="channel")

        for losing_access in (True, False):
            start = await api["begin"](Version(version=1))
            run = Run(version=1, run=start["run"])
            if losing_access:
                r.unavailable(101)
            self.assertTrue((await api["pulse"](Pulse()))["warming"])
            item, = (await api["claim"](run))["items"]
            self.assertEqual(item["key"], pilot.token("202", 1, 1))
            score = Score(lease=item["lease"], score=0.8, category="science", model="local", event="1" * 64)
            batch = Scores(**run.model_dump(), items=[score])
            self.assertEqual(api["complete"](batch)["accepted"], 1)
            self.assertEqual(api["complete"](batch)["accepted"], 0)
            self.assertFalse((await api["claim"](run))["items"])
            report = Report(**run.model_dump(), model="local", samples=1, elapsed=1, peak=1)
            if losing_access:
                with self.assertRaises(HTTPException) as caught:
                    await api["publish"](report)
                self.assertEqual(caught.exception.status_code, 409)
                api["abort"](run)
            else:
                self.assertIsNone((await api["publish"](report))["cleanup"])

        with store.transaction(self.path) as db:
            jobs = db.execute("SELECT source,mid,pending,score FROM jobs ORDER BY source").fetchall()
            self.assertEqual([tuple(row) for row in jobs], [("101", 1, 1, None), ("202", 1, 0, 0.8)])
        self.assertEqual((await api["pulse"](Pulse()))["requested"], 0)

    async def test_late_verified_channel_requeues_only_skipped_batch(self):
        from news_hub.recommendations import Pulse, Report, Run, Version

        tg = self.r.tg
        app = create_app(self.path, "test", tg)
        reader = tg.reader_state
        reader.active.add(101)
        reader.remember(chat(101))
        reader.chats[101]["channel"] = True
        endpoints = {route.name: route.endpoint for route in app.routes}
        with store.transaction(self.path) as db:
            store.read_to(db, "101", 0)
            db.execute("UPDATE sources SET active=1")
            store.ingest(db, "101", 1, 1, "original", 1, kind="channel")
            db.execute("UPDATE jobs SET score=0.7,model='old',pending=0")
        started = await endpoints["begin"](Version(version=1))
        await endpoints["publish"](
            Report(version=1, run=started["run"], model="new", samples=1, elapsed=1, peak=1)
        )
        idle = await endpoints["pulse"](Pulse())
        self.assertEqual((idle["queued"], idle["requested"]), (1, 0))
        reader.checked.add(101)
        self.assertEqual((await endpoints["pulse"](Pulse()))["requested"], 1)
        retry = await endpoints["begin"](Version(version=1))
        endpoints["abort"](Run(version=1, run=retry["run"]))
        self.assertEqual((await endpoints["pulse"](Pulse()))["requested"], 1)
        final = await endpoints["begin"](Version(version=1))
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT score FROM jobs").fetchone()[0], 0.7)
            store.mark(db, "101", 1)
            store.ingest(db, "101", 2, 2, "later", 2, kind="channel")
        await endpoints["publish"](
            Report(version=1, run=final["run"], model="new", samples=1, elapsed=1, peak=1)
        )
        self.assertEqual((await endpoints["pulse"](Pulse()))["requested"], 0)

    async def test_live_topic_rejects_edit_after_seen(self):
        from news_hub.recommendations import Change

        tg = self.r.tg
        app = create_app(self.path, "test", tg)
        reader = tg.reader_state
        reader.active.add(101)
        reader.checked.add(101)
        reader.remember(chat(101))
        reader.chats[101]["channel"] = True
        with store.transaction(self.path) as db:
            store.read_to(db, "101", 0)
            db.execute("UPDATE sources SET active=1")
            store.ingest(db, "101", 7, 7, "original", 7, kind="channel")
            store.mark(db, "101", 7)
        topic = next(route.endpoint for route in app.routes if route.path == "/api/pilot/topic")
        change = Change(items=[{"source": "101", "mid": 7, "revision": 7, "category": "ai"}])
        m = dict(msg(7), is_channel_post=True, can_be_saved=True)
        reader.message = AsyncMock(return_value=m)
        await topic(change)
        snap = await reader.examples(set(), semantic=True, topics=True)
        self.assertEqual(list(snap["texts"].values()), ["demo 7"])
        m["edit_date"] = 12
        reader.update(
            {"@type": "updateMessageContent", "chat_id": 101, "message_id": 7, "new_content": {}}
        )
        with self.assertRaises(HTTPException) as exc:
            await topic(change)
        self.assertEqual(exc.exception.status_code, 409)
        self.assertFalse((await reader.examples(set(), semantic=True, topics=True))["meta"])
        self.assertEqual(exc.exception.detail["revision"], 12)
        self.assertEqual(exc.exception.detail["preview"], "demo 7")
        change.items[0].revision = 12
        change.items[0].category = "economy"
        change.items[0].stamp = exc.exception.detail["stamp"]
        m["content"]["text"]["text"] = "Second edit in the same second"
        with self.assertRaises(HTTPException) as exc:
            await topic(change)
        self.assertEqual(exc.exception.detail["preview"], "Second edit in the same second")
        change.items[0].stamp = exc.exception.detail["stamp"]
        await topic(change)
        snap = await reader.examples(set(), semantic=True, topics=True)
        self.assertEqual(next(iter(snap["meta"].values()))["topic"], "economy")
        with store.transaction(self.path) as db:
            self.assertEqual(tuple(db.execute("SELECT seen,body FROM posts").fetchone()), (1, ""))

    async def test_topic_on_live_card_after_read_compaction(self):
        from news_hub.recommendations import Change

        tg = self.r.tg
        app = create_app(self.path, "test", tg)
        r = tg.reader_state
        r.active.add(101)
        r.checked.add(101)
        r.remember(chat(101))
        r.chats[101]["channel"] = True
        m = dict(msg(7), is_channel_post=True, can_be_saved=True, edit_date=11)
        r.message = AsyncMock(return_value=m)
        with store.transaction(self.path) as db:
            db.execute("INSERT OR IGNORE INTO owner VALUES(1,'test')")
            store.read_to(db, "101", 0)
            db.execute("UPDATE sources SET active=1")
            store.ingest(db, "101", 7, 7, "old", 7, kind="channel")
        routes = {route.path: route.endpoint for route in app.routes}
        card, = (await routes["/api/timeline"]())["items"]
        self.assertEqual(card["revision"], 11)
        with store.transaction(self.path) as db:
            store.read_to(db, "101", 7)
            self.assertIsNone(db.execute("SELECT mid FROM posts").fetchone())
        change = Change(items=[dict(card, category="economy")])
        topic = routes["/api/pilot/topic"]
        r.chats[101]["protected"] = True
        with self.assertRaises(HTTPException):
            await topic(change)
        r.chats[101]["protected"] = False
        await topic(change)
        with store.transaction(self.path) as db:
            self.assertEqual(tuple(db.execute("SELECT seen,body FROM posts").fetchone()), (1, ""))
            self.assertIsNone(db.execute("SELECT mid FROM jobs").fetchone())
            self.assertEqual(db.execute("SELECT category FROM corrections").fetchone()[0], "economy")

        # A missing row above the read boundary may just be waiting for a rescan.
        newer = dict(m, id=8)
        r.message = AsyncMock(return_value=newer)
        change.items[0].mid = 8
        await topic(change)
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT mid FROM jobs").fetchone()[0], 8)
        change.items.append(change.items[0].model_copy(update={"mid": 9}))
        change.items[0].category = "tech"

        async def race(cid, mid):
            if mid == 9:
                r.update({"@type": "updateMessageEdited", "chat_id": cid, "message_id": 8})
                newer["edit_date"] = 12
            return dict(newer, id=mid, edit_date=11 if mid == 9 else newer["edit_date"])

        r.message = race
        with self.assertRaises(HTTPException) as exc:
            await topic(change)
        self.assertEqual(exc.exception.detail["revision"], 12)
        with store.transaction(self.path) as db:
            self.assertEqual(db.execute("SELECT category FROM corrections WHERE mid=8").fetchone()[0], "economy")

    async def test_feed_resolves_in_parallel_and_rechecks_seen(self):
        tg = self.r.tg
        app = create_app(self.path, "test", tg)
        r = tg.reader_state
        r.checked.add(101)
        r.active.add(101)
        r.remember(dict(chat(101), type={
            "@type": "chatTypeSupergroup", "supergroup_id": 101, "is_channel": True,
        }))
        with store.transaction(self.path) as db:
            store.read_to(db, "101", 1)
            for n in range(2, 10):
                store.ingest(db, "101", n, n, "demo", 1, kind="channel")
            store.rate(db, "101", 2, "like")
            db.execute("UPDATE jobs SET score=1")
        pending = peak = 0

        async def message(cid, mid):
            nonlocal pending, peak
            pending += 1
            peak = max(peak, pending)
            await asyncio.sleep((10 - mid) * 0.001)
            if mid == 9:
                with store.transaction(self.path) as db:
                    store.mark(db, "101", 4)
            pending -= 1
            return dict(msg(mid), is_channel_post=True, can_be_saved=True)

        r.message = message
        endpoint = next(route.endpoint for route in app.routes if route.name == "feed")
        rows = await endpoint()
        self.assertEqual([row["mid"] for row in rows], ["3", "5", "6", "7", "8", "9"])
        self.assertEqual(peak, 4)
        with store.transaction(self.path) as db:
            for n in range(10, 33):
                store.ingest(db, "101", n, n, "demo", 1, kind="channel")
            db.execute("UPDATE jobs SET score=1")

        async def during_read(cid, mid):
            if mid == 20:
                with store.transaction(self.path) as db:
                    store.read_to(db, "101", 27)
            return dict(msg(mid), is_channel_post=True, can_be_saved=True)

        r.message = during_read
        self.assertEqual([m["mid"] for m in await endpoint()], ["28", "29", "30", "31", "32"])

    async def test_album_edge_and_sender(self):
        r = self.r
        r.update({"@type": "updateUser", "user": {"id": 4, "first_name": "Marina"}})
        r.remember(chat(5))
        self.assertFalse(r.chats[5]["forum"])
        self.assertTrue(r.directory("targets")["chats"][0]["saved"])
        aid = "9007199254740993"
        messages = [msg(i, aid) for i in range(2, 5)]
        messages[0]["forward_info"] = {
            "origin": {"@type": "messageOriginChannel", "chat_id": 101, "message_id": 20}
        }
        messages[-1]["reply_to"] = {"quote": {"text": {"text": "quoted"}}}

        async def page(cid, start, offset):
            if not start:
                return messages[-1:]
            if offset:
                return [p for p in messages if p["id"] > start]
            return [p for p in [msg(1), *messages] if p["id"] < start]

        r.page = page

        async def properties(method, **kwargs):
            mid = kwargs["message_id"]
            if method == "getMessageProperties":
                return {"can_be_saved": mid != 3, "can_get_link": mid == 2}
            if method == "getMessageLink":
                self.assertTrue(kwargs["for_album"])
                return {"link": "https://t.me/example/2"}
            self.assertEqual(method, "getMessageAvailableReactions")
            return {"top_reactions": [{"type": {"@type": "reactionTypeEmoji", "emoji": "👍"}}]}

        r.call = properties
        first, bundle = (await r.history(101, 0, "first"))["messages"]
        self.assertTrue(first["menu"]["copy"])
        self.assertFalse(bundle["menu"]["copy"])
        self.assertEqual(bundle["menu"]["ids"], ["2", "3", "4"])
        self.assertEqual(bundle["menu"]["stamp"], bundle["menuStamp"])
        self.assertEqual(bundle["menu"]["link"], "https://t.me/example/2")
        self.assertEqual(bundle["quick"], ["👍"])
        self.assertEqual(first["mid"], "1")
        self.assertEqual(bundle["album"], aid)
        self.assertEqual([p["mid"] for p in bundle["parts"]], ["2", "3", "4"])
        self.assertEqual(bundle["author"]["name"], "Marina")
        self.assertEqual(bundle["reply"], "quoted")
        self.assertEqual(bundle["forwarded"]["mid"], "20")
        self.assertEqual(len(albums.groups([*messages, msg(2, aid, 102)])), 2)
        hidden = dict(
            msg(5),
            is_outgoing=True,
            forward_info={"origin": {"@type": "messageOriginHiddenUser", "sender_name": "Author"}},
        )
        self.assertEqual(r.bundle([hidden])["forwarded"], {"person": True, "name": "Author"})
        self.assertTrue(r.bundle([hidden])["out"])

    async def test_slow_menu_does_not_block_history(self):
        self.r.page = AsyncMock(return_value=[msg(8), msg(9)])

        async def slow(method, **kwargs):
            if method == "getMessageProperties" and kwargs["message_id"] == 8:
                return {"can_be_pinned": True}
            await asyncio.sleep(10)
            self.fail("late metadata")

        self.r.call = slow
        data = await asyncio.wait_for(self.r.history(101, 0, "first"), 1)
        ready, pending = data["messages"]
        self.assertTrue(ready["menu"]["pin"])
        self.assertNotIn("menu", pending)
        self.assertNotIn("quick", ready)

    async def test_slow_properties_leave_quick_reactions_available(self):
        self.r.page = AsyncMock(return_value=[msg(i) for i in range(1, 11)])

        async def slow(method, **kwargs):
            if method == "getMessageAvailableReactions":
                return {"top_reactions": [{"type": {"@type": "reactionTypeEmoji", "emoji": "👍"}}]}
            await asyncio.sleep(10)
            self.fail("late properties")

        self.r.call = slow
        data = await asyncio.wait_for(self.r.history(101, 0, "first"), 1)
        self.assertEqual(len(data["messages"]), 10)
        for item in data["messages"]:
            self.assertEqual(item["quick"], ["👍"])
            self.assertNotIn("menu", item)

    async def test_slow_optional_history_does_not_block_available_text(self):
        async def page(cid, start, offset):
            if not start:
                return [msg(8)]
            await asyncio.sleep(10)
            self.fail("optional fill must be bounded")

        self.r.page = page
        self.r.call.return_value = {}
        with patch("news_hub.reader.FIRST_FILL_SECONDS", 0.01):
            data = await asyncio.wait_for(self.r.history(101, 0, "first"), 1)
        self.assertEqual([x["mid"] for x in data["messages"]], ["8"])

    async def test_slow_initial_open_has_a_deadline(self):
        app = FastAPI()
        register(app, SimpleNamespace(state="ready", reader_state=self.r), Access())
        endpoint = next(route.endpoint for route in app.routes if route.name == "switch")

        async def blocked(*args):
            await asyncio.sleep(10)

        self.r.history = blocked
        with (
            patch("news_hub.http_reader.FIRST_PAGE_SECONDS", 0.01),
            self.assertRaises(TelegramError) as ctx,
        ):
            await asyncio.wait_for(endpoint(101, 0, True), 1)
        self.assertEqual(ctx.exception.code, 504)

    async def test_link_loads_missing_original_first(self):
        app = FastAPI()
        register(app, SimpleNamespace(state="ready", reader_state=self.r), Access())
        endpoint = next(route.endpoint for route in app.routes if route.name == "original_link")
        self.r.call.side_effect = [msg(4), {"link": "https://t.me/example/4"}]
        self.assertEqual((await endpoint(101, 4))["url"], "https://t.me/example/4")
        self.assertEqual(
            [c.args[0] for c in self.r.call.await_args_list], ["getMessage", "getMessageLink"]
        )

    async def test_avatar_replacement(self):
        d = self.r.dialogs
        self.r.chunk = AsyncMock(return_value=b"image")
        ref = d.photo(101, {"small": {"id": 11, "size": 5}})
        result = await asyncio.gather(d.avatar("101", ref), d.avatar("101", ref))
        self.assertEqual(result, [b"image", b"image"])
        self.r.chunk.assert_awaited_once()
        self.r.update({"@type": "updateChatPhoto", "chat_id": 101, "photo": None})
        with self.assertRaises(TelegramError):
            await d.avatar("101", ref)

    async def test_topic_only(self):
        topic = {
            "info": {
                "chat_id": 101,
                "forum_topic_id": 4,
                "is_closed": False,
                "is_hidden": False,
                "name": "Topic",
                "is_general": False,
            },
            "is_pinned": False,
            "unread_count": 0,
            "last_read_inbox_message_id": 9,
        }
        self.r.topic = 4

        async def call(op, **args):
            if op == "getForumTopic":
                return topic
            if op in ("getMessageProperties", "getMessageAvailableReactions"):
                self.assertEqual(args["message_id"], 4)
                return {}
            self.assertEqual(op, "getForumTopicHistory")
            self.assertEqual(args["forum_topic_id"], 4)
            return {"messages": [dict(msg(i), topic_id={"forum_topic_id": i}) for i in [4, 6]]}

        self.r.call = call
        with self.assertRaises(TelegramError):
            await self.r.history(101, 0, "first", 5)
        out = await self.r.history(101, 0, "first", 4)
        self.assertEqual(out["boundary"], "9")
        self.assertEqual([m["mid"] for m in out["messages"]], ["4"])
        self.assertEqual(out["messages"][0]["menu"]["ids"], ["4"])

    def test_edit_invalidates_album_lease(self):
        self.r.active.add(101)
        with store.transaction(self.path) as db:
            store.read_to(db, "101", 1)
            db.execute("UPDATE sources SET active=1")
            db.execute("INSERT INTO scans(source,synced) VALUES('101',25)")
            original(db, [msg(10, "55")])
            original(db, [msg(10, "55"), msg(11, "55")])
            (job,) = store.claim(db)["items"]
            self.assertIn("demo 10", job["body"])
        self.r.update(
            {"@type": "updateMessageContent", "chat_id": 101, "message_id": 10, "new_content": {}}
        )
        with store.transaction(self.path) as db:
            self.assertFalse(store.finish(db, job["lease"], 1, "test"))
            self.assertLess(db.execute("SELECT synced FROM scans").fetchone()[0], 10)
            self.assertFalse(db.execute("SELECT 1 FROM album_parts").fetchone())

    def test_download_progress(self):
        def stamp(n):
            return fingerprint(
                [
                    (
                        "x",
                        {
                            "@type": "file",
                            "local": {"downloaded_size": n},
                            "remote": {"unique_id": "same"},
                        },
                    )
                ]
            )

        self.assertEqual(stamp(0), stamp(8))

    async def test_story_preview_confirm_revalidation_and_partial_failure(self):
        reader = self.r
        reader.active = {101, 102}
        fw = reader.forwards
        sent = []
        blocked = False
        fail = False
        revoke = False

        async def call(op, **args):
            if op == "getChat":
                return chat(args["chat_id"])
            if op == "getMessage":
                return msg(args["message_id"], chat=args["chat_id"])
            if op == "getMessageProperties":
                return {"can_be_forwarded": not blocked}
            if op == "getUser":
                return {"first_name": "Sender"}
            if op == "getOption":
                if revoke:
                    reader.update(
                        {
                            "@type": "updateChatHasProtectedContent",
                            "chat_id": 101,
                            "has_protected_content": True,
                        }
                    )
                return {"value": 200}
            if op == "getMessageLink":
                return {"link": "https://t.me/example" + str(args["chat_id"]) + "/1"}
            if op == "forwardMessages":
                if fail:
                    raise TelegramError(403)
                sent.append(args["from_chat_id"])
                return {"messages": [{"id": len(sent)}]}
            if op == "sendMessage":
                sent.append(args["input_message_content"]["text"]["text"])
                return {"id": 11}
            self.fail(op)

        reader.call = call
        draft = Story(target=5, originals=[{"source": i, "mids": [1]} for i in (101, 102)])
        p = await fw.preview(draft, b"a")
        blocked = True
        with self.assertRaises(HTTPException):
            await fw.confirm(p["ticket"], b"a")
        self.assertFalse(sent)
        blocked = False
        p = await fw.preview(draft, b"a")
        self.assertEqual(p["count"], 2)
        for _ in range(2):
            self.assertEqual((await fw.confirm(p["ticket"], b"a"))["states"], ["sent", "sent"])
        self.assertEqual(sent, [101, 102])
        fail = True
        p = await fw.preview(draft, b"a")
        self.assertEqual((await fw.confirm(p["ticket"], b"a"))["states"], ["failed", "skipped"])
        draft.article = "Моя заметка"
        p = await fw.preview(draft, b"a")
        self.assertEqual(len(sent), 2)
        self.assertEqual((await fw.confirm(p["ticket"], b"a"))["states"], ["sent"])
        self.assertEqual(sent[-1], p["article"])
        self.assertIn("https://t.me/example102/1", sent[-1])
        p = await fw.preview(draft, b"a")
        revoke = True
        with self.assertRaises(HTTPException):
            await fw.confirm(p["ticket"], b"a")
        self.assertEqual(len(sent), 3)
        revoke = False
        reader.active.add(101)
        draft.article = "x" * 190
        with self.assertRaises(HTTPException):
            await fw.preview(draft, b"a")

    async def test_forward_guard(self):
        r = self.r
        fw = r.forwards
        sent = []
        restricted = False
        editing = False

        async def call(op, **args):
            if op == "getChat":
                return chat(args["chat_id"])
            if op == "getMessage":
                return msg(args["message_id"])
            if op == "getMessageProperties":
                return {"can_be_forwarded": not restricted}
            if op == "getUser":
                if editing:
                    fw.update({"@type": "updateMessageEdited", "chat_id": 101, "message_id": 3})
                return {"first_name": "Sender"}
            if op == "forwardMessages":
                sent.append(args)
                fw.update(
                    {
                        "@type": "updateMessageSendSucceeded",
                        "message": {"chat_id": 5},
                        "old_message_id": 7,
                    }
                )
                return {
                    "messages": [
                        {"id": 7, "sending_state": {"@type": "messageSendingStatePending"}}
                    ]
                }
            self.fail(op)

        r.call = call
        draft = Draft(source=101, target=5, mids=[3, 3])
        ticket = (await fw.preview(draft, b"a"))["ticket"]
        with self.assertRaises(HTTPException):
            await fw.confirm(ticket, b"b")
        restricted = True
        with self.assertRaises(HTTPException):
            await fw.confirm(ticket, b"a")
        restricted = False
        ticket = (await fw.preview(draft, b"a"))["ticket"]
        editing = True
        with self.assertRaises(HTTPException):
            await fw.confirm(ticket, b"a")
        editing = False
        ticket = (await fw.preview(draft, b"a"))["ticket"]
        self.assertFalse(sent)
        for _ in range(2):
            self.assertEqual(await fw.confirm(ticket, b"a"), {"states": ["sent"]})
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["message_ids"], [3])
        self.assertFalse(sent[0]["send_copy"])

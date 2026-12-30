import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException

from news_hub import gallery
from news_hub.forward import Draft, Story, Target, TextMessage
from news_hub.reader import Reader, window_id
from news_hub.telegram import TelegramError


def photo(mid, topic=0):
    return {
        "chat_id": 7,
        "id": mid,
        "date": 1,
        "can_be_saved": True,
        "media_album_id": "321",
        "topic_id": {"forum_topic_id": topic},
        "content": {
            "@type": "messagePhoto",
            "photo": {
                "sizes": [{"type": "w", "width": 20, "height": 10, "photo": {"id": 22, "size": 9}}]
            },
        },
    }


class Messaging(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sent = []
        self.forum = False
        self.allowed = True
        self.closed = False
        self.channel = False
        self.name = "User"
        self.r = Reader(SimpleNamespace(me=9, call=self.call, path=None))
        self.r.opened = 7
        self.r.chats[7] = {"avatar": None}
        self.fw = self.r.forwards

    async def call(self, op, **args):
        if op == "getChat":
            return {
                "id": 7,
                "title": "Chat",
                "unread_count": 0,
                "type": {
                    "@type": "chatTypeSupergroup",
                    "supergroup_id": 88,
                    "is_channel": self.channel,
                },
                "permissions": {"can_send_basic_messages": self.allowed, "can_send_photos": True},
            }
        if op == "getSupergroup":
            return {"is_forum": self.forum, "status": {"@type": "chatMemberStatusMember"}}
        if op == "getForumTopic":
            return {
                "info": {
                    "chat_id": 7,
                    "forum_topic_id": args["forum_topic_id"],
                    "name": "Tests",
                    "is_hidden": False,
                    "is_closed": self.closed,
                    "is_outgoing": False,
                }
            }
        if op == "getUser":
            return {"first_name": self.name}
        if op == "getOption":
            return {"value": 4096}
        if op == "getMessageProperties":
            return {
                "can_be_saved": self.allowed,
                "can_be_forwarded": self.allowed,
                "can_be_replied": self.allowed,
            }
        if op == "getMessage":
            return photo(args["message_id"])
        if op == "sendMessage":
            self.sent.append(args)
            await asyncio.sleep(0)
            return {"id": 100, "sending_state": {"@type": "messageSendingStatePending"}}
        self.fail(op)

    async def draft(self, **changes):
        target = Target(target=7, topic=self.r.topic)
        stamp = (await self.fw.compose(target))["stamp"]
        data = {
            "target": 7,
            "topic": self.r.topic,
            "stamp": stamp,
            "request_id": "f" * 32,
            "text": "text\nsecond",
        }
        return TextMessage(**(data | changes))

    async def test_send_reply(self):
        d = await self.draft(reply_id=23)
        await self.fw.send(d, b"me")
        (sent,) = self.sent
        self.assertEqual(sent["reply_to"]["message_id"], 23)
        self.assertEqual(sent["reply_to"]["@type"], "inputMessageReplyToMessage")
        self.assertFalse(sent["input_message_content"]["link_preview_options"]["is_disabled"])

    async def test_reply_and_send_errors_propagate_without_duplicate_dispatch(self):
        for index, method in enumerate(("getMessage", "getMessageProperties", "sendMessage")):
            for code in (401, 429):
                with self.subTest(method=method, code=code):
                    self.r.call = self.call
                    request = await self.draft(reply_id=23, request_id=f"{index}{code}".zfill(32))

                    async def call(op, method=method, code=code, **args):
                        if op == method:
                            raise TelegramError(code)
                        return await self.call(op, **args)

                    self.r.call = AsyncMock(side_effect=call)
                    with self.assertRaises(TelegramError) as caught:
                        await self.fw.send(request, b"me")
                    self.assertEqual(caught.exception.code, code)
                    self.assertFalse(self.sent)
                    if method != "sendMessage":
                        self.assertNotIn("text-" + request.request_id, self.fw.tickets)
                        continue
                    calls = self.r.call.await_count
                    state = "unknown" if code == 401 else "failed"
                    self.assertEqual((await self.fw.send(request, b"me"))["states"], [state])
                    self.assertEqual(self.r.call.await_count, calls)

    async def test_reject_reply_to_wrong_topic(self):
        self.forum = True
        self.r.topic = 2
        with self.assertRaises(HTTPException):
            await self.fw.send(await self.draft(reply_id=23), b"me")
        self.assertFalse(self.sent)

    async def test_topic_send_once(self):
        self.forum = True
        self.r.topic = 2
        d = await self.draft()
        self.assertEqual(self.sent, [])
        a, b = await asyncio.gather(self.fw.send(d, b"me"), self.fw.send(d, b"me"))
        self.assertEqual(a["ticket"], b["ticket"])
        (msg,) = self.sent
        self.assertEqual(msg["topic_id"]["forum_topic_id"], 2)
        self.assertEqual(msg["options"]["paid_message_star_count"], 0)
        self.assertEqual(msg["input_message_content"]["text"]["text"], d.text)
        self.assertFalse(msg["input_message_content"]["clear_draft"])
        self.fw.update(
            {
                "@type": "updateMessageSendSucceeded",
                "message": {"chat_id": 7},
                "old_message_id": 100,
            }
        )
        self.assertEqual((await self.fw.send(d, b"me"))["states"], ["sent"])
        self.assertEqual(len(self.sent), 1)
        with self.assertRaises(HTTPException):
            await self.fw.send(d, b"other")
        with self.assertRaises(HTTPException):
            await self.fw.send(d.model_copy(update={"text": "other"}), b"me")

    async def test_denied_or_changed_target(self):
        d = await self.draft()
        self.name = "Someone else"
        with self.assertRaises(HTTPException):
            await self.fw.send(d, b"a")
        d = await self.draft()
        self.allowed = False
        with self.assertRaises(HTTPException):
            await self.fw.send(d, b"a")
        self.allowed = True
        self.channel = True
        with self.assertRaises(HTTPException):
            await self.draft()
        self.channel = False
        for text in ("  ", "x" * 4097):
            with self.assertRaises(HTTPException):
                await self.fw.send(await self.draft(text=text), b"a")
        self.r.topic = 2
        self.forum = True
        with self.assertRaises(HTTPException):
            await self.fw.send(d, b"a")
        d = await self.draft()
        self.closed = True
        with self.assertRaises(HTTPException):
            await self.fw.send(d, b"a")
        self.assertEqual(self.sent, [])

    async def test_single_forward_is_explicit(self):
        self.r.parts = AsyncMock(return_value=[photo(1), photo(2)])
        with self.assertRaises(HTTPException):
            await self.fw.preview(Draft(source=7, target=7, mids=[1]), b"me")
        result = await self.fw.preview(Draft(source=7, target=7, mids=[1], single=True), b"me")
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["items"][0]["mid"], "1")
        self.assertEqual(self.sent, [])

    async def test_unknown_channel_album_and_revocation_during_download(self):
        self.channel = True
        self.r.tg.state = "ready"
        self.r.parts = AsyncMock(return_value=[photo(1), dict(photo(2), can_be_saved=False)])
        self.r.chunk = AsyncMock()
        draft = Draft(source=7, target=7, mids=[1], single=True)
        with self.assertRaises(HTTPException):
            await self.fw.preview(draft, b"me")
        with self.assertRaises(HTTPException):
            await gallery.download(self.r, 7, 1, 0, 4)
        self.r.chunk.assert_not_called()
        self.r.parts.return_value = [photo(1), photo(2)]
        response = await gallery.download(self.r, 7, 1, 0, 4)

        def revoke(*args):
            self.r.update({"@type": "updateSupergroup", "supergroup": {
                "id": 88, "is_channel": True, "status": {"@type": "chatMemberStatusLeft"},
            }})
            return b"data"

        self.r.chunk.side_effect = revoke
        with self.assertRaises((HTTPException, TelegramError)):
            await anext(response.body_iterator)

    async def test_private_album_cannot_export_by_choosing_only_the_saveable_photo(self):
        self.channel = True
        self.r.tg.state = "ready"
        self.r.update({"@type": "updateSupergroup", "supergroup": {
            "id": 88, "is_channel": True, "status": {"@type": "chatMemberStatusMember"},
        }})
        self.r.parts = AsyncMock(return_value=[photo(1), dict(photo(2), can_be_saved=False)])
        self.r.chunk = AsyncMock()
        draft = Draft(source=7, target=7, mids=[1], single=True)
        with self.assertRaises(HTTPException):
            await self.fw.preview(draft, b"me")
        with self.assertRaises(HTTPException):
            await gallery.download(self.r, 7, 1, 0, 4)
        self.r.chunk.assert_not_called()
        self.assertFalse(self.sent)
        self.channel = False
        self.assertEqual((await self.fw.preview(draft, b"me"))["count"], 1)

    async def test_forward_properties_block_only_confirmed_private_channel(self):
        self.r.checked.update({7, 8})
        draft = Draft(source=7, target=7, mids=[1], single=True)
        preview = await self.fw.preview(draft, b"me")
        for error in (TelegramError(403), TelegramError(400, channel_private=True)):
            async def call(op, error=error, **args):
                if op == "getMessageProperties":
                    raise error
                return await self.call(op, **args)

            self.r.call = call
            with self.assertRaises(TelegramError):
                await self.fw.preview(draft, b"me")
            self.assertEqual(self.r.checked, {8} if error.channel_private else {7, 8})
        self.r.call = self.call
        with self.assertRaises(HTTPException):
            await self.fw.confirm(preview["ticket"], b"me")
        self.assertFalse(self.sent)

    async def test_story_dispatch_error_preserves_partial_delivery(self):
        self.r.active.update({8, 9, 10})
        story = Story(target=7, originals=[{"source": cid, "mids": [1]} for cid in (8, 9, 10)])

        async def call(op, **args):
            if op == "forwardMessages":
                attempts.append(args["from_chat_id"])
                if len(attempts) == 2:
                    raise TelegramError(code)
                return {"messages": [{"id": 100}]}
            data = await self.call(op, **args)
            if op == "getChat":
                data["id"] = args["chat_id"]
            if op == "getMessage":
                data.update(chat_id=args["chat_id"], media_album_id="0")
            return data

        self.r.call = call
        for code, state in ((401, "unknown"), (429, "failed")):
            attempts = []
            ticket = (await self.fw.preview(story, b"me"))["ticket"]
            with self.assertRaises(TelegramError) as caught:
                await self.fw.confirm(ticket, b"me")
            self.assertEqual(caught.exception.code, code)
            self.assertEqual((await self.fw.confirm(ticket, b"me"))["states"], ["sent", state, "skipped"])
            self.assertEqual(attempts, [8, 9])

    async def test_playback_is_bound_to_window_chat_topic_and_file(self):
        def msg(mid, *, cid=7, topic=4, voice=False):
            file = {"id": mid + 100, "size": 9}
            content = (
                {"@type": "messageVoiceNote", "voice_note": {"voice": file}}
                if voice else
                {"@type": "messageVideoNote", "video_note": {"video": file, "length": 180}}
            )
            return dict(photo(mid, topic), chat_id=cid, content=content)

        r = self.r
        r.topic = 4
        first, second, third = msg(4), msg(9, voice=True), msg(10)
        grant = r.bundle([first])["playback"]
        r.opened, r.topic = 8, 0
        self.assertNotIn("playback", r.bundle([first]))
        for cid, mid, topic in ((8, 4, 4), (7, 4, 0), (7, 9, 4)):
            with self.assertRaises(HTTPException):
                gallery.check_playback(r, cid, mid, topic, grant)
        handle = window_id.set("other")
        try:
            with self.assertRaises(HTTPException):
                gallery.check_playback(r, 7, 4, 4, grant)
        finally:
            window_id.reset(handle)
        r.message = AsyncMock(side_effect=lambda cid, mid: {4: first, 9: second, 10: third}[mid])
        r.dialogs.topic = AsyncMock()
        r.call = AsyncMock(side_effect=[
            {"messages": [msg(5, cid=8), msg(6, topic=5), dict(msg(7), restriction_info=True)]},
            {"messages": [third, second]},
            {"messages": [third, second]},
            {"messages": [third]},
        ])
        for mid, expected in ((4, second), (9, third), (10, None)):
            data = await gallery.next_playback(r, 7, mid, 4, grant)
            if expected:
                item = data["next"]
                self.assertEqual(item["mid"], str(expected["id"]))
                self.assertEqual(item["kind"], expected["content"]["@type"])
                self.assertNotIn("body", item)
                grant = item["playback"]
            else:
                self.assertIsNone(data["next"])
        self.assertEqual([c.kwargs["from_message_id"] for c in r.call.await_args_list], [4, 7, 9, 10])
        for search in r.call.await_args_list:
            self.assertEqual(search.args[0], "searchChatMessages")
            self.assertEqual(search.kwargs["chat_id"], 7)
            self.assertEqual(search.kwargs["topic_id"]["forum_topic_id"], 4)
            self.assertEqual(search.kwargs["filter"]["@type"], "searchMessagesFilterVoiceAndVideoNote")
        self.assertEqual((r.opened, r.topic), (8, 0))
        third["content"]["video_note"]["video"]["id"] = 123
        with self.assertRaises(HTTPException):
            await gallery.next_playback(r, 7, 10, 4, grant)
        r.blocked.add(7)
        with self.assertRaises(HTTPException):
            gallery.check_playback(r, 7, 10, 4, grant)
        r.unavailable(7)
        r.blocked.remove(7)
        with self.assertRaises(HTTPException):
            gallery.check_playback(r, 7, 10, 4, grant)

    async def test_gallery_topic_boundaries_and_fallback(self):
        self.r.topic = 4
        batch = [photo(i, 4) for i in (6, 5, 4, 3)] + [photo(8, 5)]
        self.r.call = AsyncMock(return_value={"messages": batch})
        for newer, expected in [(True, ["5", "6"]), (False, ["3"])]:
            result = await gallery.neighbors(self.r, 7, 4, newer, 4)
            self.assertEqual([x["mid"] for x in result["items"]], expected)
            self.assertEqual(self.r.call.await_args.kwargs["topic_id"]["forum_topic_id"], 4)
        with self.assertRaises(HTTPException):
            await gallery.neighbors(self.r, 7, 4, True, 5)
        self.r.call = AsyncMock(side_effect=[TelegramError(400), {"messages": [photo(3, 4)]}])
        self.assertEqual((await gallery.neighbors(self.r, 7, 4, False, 4))["cursor"], "3")
        self.assertEqual(self.r.call.await_args.args[0], "getForumTopicHistory")

    async def test_gallery_private_channel_does_not_fall_back_to_history(self):
        self.r.checked.update({7, 8})
        self.r.call = AsyncMock(
            side_effect=[TelegramError(400, channel_private=True), {"messages": [photo(3)]}]
        )
        with self.assertRaises(TelegramError):
            await gallery.neighbors(self.r, 7, 4, False, 0)
        self.r.call.assert_awaited_once()
        self.assertEqual(self.r.checked, {8})

    async def test_empty_search_continuation_and_restrictions(self):
        hidden = dict(photo(9), restriction_info={"has_sensitive_content": True})
        self.r.call = AsyncMock(
            side_effect=[
                {"messages": [], "next_from_message_id": 9},
                {"messages": [hidden, photo(8)]},
            ]
        )
        result = await gallery.neighbors(self.r, 7, 10, False, 0)
        self.assertEqual(self.r.call.await_args.kwargs["from_message_id"], 9)
        self.assertEqual([m["mid"] for m in result["items"]], ["8"])

    async def test_download_range_and_permissions(self):
        self.r.chunk = AsyncMock(side_effect=lambda f, s, n: b"x" * n)
        resp = await gallery.download(self.r, 7, 2, 0, 4)
        self.assertEqual([len(x) async for x in resp.body_iterator], [4, 4, 1])
        self.assertEqual(resp.headers["content-length"], "9")
        self.allowed = False
        with self.assertRaises(HTTPException):
            await gallery.download(self.r, 7, 2, 0, 4)

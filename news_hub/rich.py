"""Turn TDLib rich messages into text entities and ordered blocks. Never pass HTML through."""

STYLES = {
    "Bold": "Bold",
    "Italic": "Italic",
    "Underline": "Underline",
    "Strikethrough": "Strikethrough",
    "Spoiler": "Spoiler",
    "Marked": "Marked",
    "Superscript": "Superscript",
    "Subscript": "Subscript",
    "Fixed": "Code",
    "Url": "TextUrl",
    "Mention": "Mention",
    "ReferenceLink": "TextUrl",
    "AnchorLink": "TextUrl",
    "Button": "TextUrl",
}
MEDIA = {
    "Photo": "photo",
    "Video": "video",
    "Animation": "animation",
    "Audio": "audio",
    "VoiceNote": "voice_note",
}


def document(msg):
    data = msg.get("content", {})
    if (
        data.get("@type") == "messageRichMessage"
        and not msg.get("restriction_info")
        and not msg.get("self_destruct_type")
        and not data.get("is_secret")
    ):
        return data.get("message")
    return None


def inline(text):
    parts, entities = [], []
    offset = 0

    def visit(node):
        nonlocal offset
        if not node:
            return
        if isinstance(node, str):
            parts.append(node)
            offset += len(node.encode("utf-16-le")) // 2
            return
        kind = node.get("@type", "").removeprefix("richText")
        start = offset
        if "texts" in node:
            for part in node["texts"]:
                visit(part)
            return
        button = node.get("button") or {}
        visit(
            node.get("text")
            or node.get("alternative_text")
            or node.get("expression")
            or button.get("text")
        )
        style = STYLES.get(kind)
        if not style or start == offset:
            return
        spec = {"@type": "textEntityType" + style}
        if style == "TextUrl":
            url = node.get("url") or button.get("type", {}).get("url")
            if not url:
                return
            spec["url"] = url
        entities.append({"offset": start, "length": offset - start, "type": spec})

    visit(text)
    return {"body": "".join(parts), "entities": entities}


def blocks(doc):
    """Yield (presentation, optional TDLib media content) in reading order."""

    def walk(rows):
        for row in rows:
            kind = row["@type"].removeprefix("pageBlock")
            if kind == "List":
                ordered = any(x.get("type") or x.get("value") for x in row["items"])
                yield {"kind": "list", "ordered": ordered}, None
                for item in row["items"]:
                    label = (
                        ("☑" if item.get("is_checked") else "☐")
                        if item.get("has_checkbox")
                        else item.get("label") or "•"
                    )
                    yield (
                        {
                            "kind": "item",
                            "label": label,
                            "value": item.get("value", 0),
                            "numbering": item.get("type", ""),
                        },
                        None,
                    )
                    yield from walk(item["blocks"])
                    yield {"kind": "end"}, None
                yield {"kind": "end"}, None
                continue
            if kind in ("BlockQuote", "ExpandableBlockQuote", "Details"):
                yield (
                    dict(
                        inline(row.get("header")),
                        kind="quote" if kind == "BlockQuote" else "details",
                        open=row.get("is_open", False),
                    ),
                    None,
                )
                yield from walk(row.get("blocks", []))
                if row.get("credit"):
                    yield dict(inline(row["credit"]), kind="credit"), None
                yield {"kind": "end"}, None
                continue
            if kind == "Cover":
                yield from walk([row["cover"]])
                continue
            if kind == "ButtonRow":
                for btn in row["buttons"]:
                    target = btn["type"]
                    url = (
                        target.get("url")
                        if target["@type"] == "inlineKeyboardButtonTypeUrl"
                        else None
                    )
                    yield dict(inline(btn["text"]), kind="button", url=url), None
                continue
            if kind in MEDIA:
                key = MEDIA[kind]
                if row.get(key):
                    yield (
                        {"kind": "media", "body": ""},
                        {
                            "@type": "message" + kind,
                            key: row[key],
                            "has_spoiler": row.get("has_spoiler", False),
                        },
                    )
            if kind == "Divider":
                yield {"kind": "divider", "body": ""}, None
            if kind == "Table":
                cells = [
                    [
                        dict(
                            inline(cell.get("text")),
                            header=cell.get("is_header", False),
                            cols=cell.get("colspan", 1),
                            rows=cell.get("rowspan", 1),
                            align=(cell.get("align") or {})
                            .get("@type", "")
                            .removeprefix("pageBlockHorizontalAlignment")
                            .lower(),
                        )
                        for cell in cells
                        if cell.get("text") is not None
                    ]
                    for cells in row["cells"]
                ]
                caption = inline(row.get("caption"))
                lines = ["  ·  ".join(x["body"] for x in line) for line in cells]
                yield (
                    {
                        "kind": "table",
                        "cells": cells,
                        "caption": caption,
                        "body": "\n".join(filter(None, [caption["body"], *lines])),
                    },
                    None,
                )
                continue
            for key in (
                "text",
                "title",
                "header",
                "subheader",
                "subtitle",
                "author",
                "kicker",
                "footer",
                "expression",
            ):
                if row.get(key):
                    item = inline(row[key])
                    if kind in ("Title", "Header", "Subheader", "SectionHeading", "Subtitle"):
                        item["kind"] = "heading"
                        item["level"] = row.get("size") or {
                            "Title": 1,
                            "Header": 2,
                            "Subheader": 3,
                        }.get(kind, 4)
                    if kind == "Preformatted":
                        item["kind"] = "code"
                        item["language"] = row.get("language", "")
                    if kind in ("Footer", "AuthorDate", "Kicker"):
                        item["kind"] = "credit"
                    if kind == "PullQuote":
                        item["kind"] = "pull"
                    yield item, None
                    break
            if kind == "Document" and row.get("document"):
                yield {"body": row["document"].get("file_name") or "Документ"}, None
            if row.get("blocks"):
                yield from walk(row["blocks"])
            caption = row.get("caption") or {}
            caption_kind = "mediaCaption" if kind in MEDIA else "credit"
            if caption.get("@type") == "pageBlockCaption" or "credit" in caption:
                for field in ("text", "credit"):
                    if caption.get(field):
                        yield dict(inline(caption[field]), kind=caption_kind), None
            elif caption:
                yield dict(inline(caption), kind=caption_kind), None
            if row.get("credit"):
                yield inline(row["credit"]), None

    yield from walk(doc.get("blocks", []))


def plain(doc):
    lines = []
    prefix = ""
    for item, _ in blocks(doc):
        if item.get("kind") == "end":
            prefix = ""
        if item.get("kind") == "item":
            prefix = item["label"] + " "
        if item.get("body"):
            lines.append(prefix + item["body"])
            prefix = ""
    return "\n".join(lines)


def attachment(msg, index):
    doc = document(msg)
    if doc and index >= 0:
        for n, (_, content) in enumerate(blocks(doc)):
            if n == index:
                return content
    return None

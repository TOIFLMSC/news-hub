"""Turn TDLib rich messages into text entities and ordered blocks. Never pass HTML through."""

STYLES = {
    "Bold": "Bold",
    "Italic": "Italic",
    "Underline": "Underline",
    "Strikethrough": "Strikethrough",
    "Spoiler": "Spoiler",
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

    def walk(rows, prefix=""):
        for row in rows:
            kind = row["@type"].removeprefix("pageBlock")
            if kind == "List":
                for item in row["items"]:
                    label = (
                        ("☑" if item.get("is_checked") else "☐")
                        if item.get("has_checkbox")
                        else item.get("label") or "•"
                    )
                    yield from walk(item["blocks"], label + " ")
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
                for cells in row["cells"]:
                    yield (
                        {"body": "  ·  ".join(inline(cell.get("text"))["body"] for cell in cells)},
                        None,
                    )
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
                    if prefix:
                        item["body"] = prefix + item["body"]
                        for entity in item["entities"]:
                            entity["offset"] += len(prefix.encode("utf-16-le")) // 2
                        prefix = ""
                    if kind in ("Title", "Header", "Subheader", "SectionHeading", "Subtitle"):
                        item["kind"] = "heading"
                    if kind == "Preformatted":
                        item["kind"] = "code"
                    yield item, None
                    break
            if kind == "Document" and row.get("document"):
                yield {"body": row["document"].get("file_name") or "Документ"}, None
            if row.get("blocks"):
                yield from walk(row["blocks"])
            caption = row.get("caption") or {}
            if caption.get("@type") == "pageBlockCaption" or "credit" in caption:
                for field in ("text", "credit"):
                    if caption.get(field):
                        yield inline(caption[field]), None
            elif caption:
                yield inline(caption), None
            if row.get("credit"):
                yield inline(row["credit"]), None

    yield from walk(doc.get("blocks", []))


def plain(doc):
    return "\n".join(item["body"] for item, _ in blocks(doc) if item.get("body"))


def attachment(msg, index):
    doc = document(msg)
    if doc and index >= 0:
        for n, (_, content) in enumerate(blocks(doc)):
            if n == index:
                return content
    return None

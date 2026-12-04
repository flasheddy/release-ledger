"""XXE-safe Atom/RSS parsing, regex filtering, and HTML-to-Markdown."""

from __future__ import annotations

import hashlib
import html
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from email.utils import parsedate_tz
from urllib.parse import unquote, urljoin, urlsplit

from selectolax.lexbor import LexborHTMLParser, LexborNode

from release_ledger.boundary import BoundaryError, validate_https_url
from release_ledger.exit_codes import EXIT_SCHEMA_ERROR
from release_ledger.models import ToolConfig

_ATOM_NS = "http://www.w3.org/2005/Atom"
_ATOM_FEED_TAG = f"{{{_ATOM_NS}}}feed"
_ATOM_ENTRY_TAG = f"{{{_ATOM_NS}}}entry"
_CONTENT_NS = "http://purl.org/rss/1.0/modules/content/"
ET.register_namespace("", "http://www.w3.org/1999/xhtml")

_CDATA_RE = re.compile(r"<!\[CDATA\[.*?\]\]>", re.DOTALL)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_XXE_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_RELEASE_TAG_PATH_RE = re.compile(r"^/[^/]+/[^/]+/releases/tag/(.+)$")
_GITHUB_TAG_ID_RE = re.compile(r"^tag:github\.com,2008:Repository/[0-9]+/(.+)$")
_RFC2822_ZONE_RE = re.compile(
    r"\s(?:[+-]\d{4}|UT|GMT|UTC|EST|EDT|CST|CDT|MST|MDT|PST|PDT|Z)$",
    re.IGNORECASE,
)
_WHITESPACE_RE = re.compile(r"\s+")
_BLANK_LINES_RE = re.compile(r"\n{3,}")
_HEADING_LEVELS = {
    "h1": 1,
    "h2": 2,
    "h3": 3,
    "h4": 4,
    "h5": 5,
    "h6": 6,
}
_INLINE_TAGS = frozenset(
    {
        "a",
        "abbr",
        "b",
        "br",
        "code",
        "del",
        "em",
        "i",
        "ins",
        "kbd",
        "mark",
        "s",
        "samp",
        "small",
        "span",
        "strong",
        "sub",
        "sup",
        "time",
        "u",
        "var",
    }
)
_STRIP_TAGS = (
    "script",
    "style",
    "svg",
    "iframe",
    "object",
    "embed",
    "noscript",
    "img",
)


class FeedParseError(Exception):
    """A feed decode, XML, dialect, or required-field failure (exit 1)."""

    exit_code: int

    def __init__(self, message: str) -> None:
        self.exit_code = EXIT_SCHEMA_ERROR
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class FeedEntry:
    """One validated, normalized release entry."""

    release_id: str
    tag: str
    title: str
    url: str
    published_at: str
    body_md: str
    content_hash: str


def parse_feed(payload: bytes, *, tool: ToolConfig) -> tuple[FeedEntry, ...]:
    """Decode, validate, extract, and deduplicate every entry in feed order."""
    xml_text = _decode_payload(payload)
    _reject_xxe(xml_text)
    root = _parse_root(xml_text, tool)
    entries = _parse_atom(root, tool) if tool.format == "atom" else _parse_rss(root, tool)
    return _deduplicate(entries)


def filter_entries(
    entries: Iterable[FeedEntry],
    *,
    tool: ToolConfig,
) -> tuple[FeedEntry, ...]:
    """Apply include/exclude tag and title regexes in contract order."""
    matched: list[FeedEntry] = []
    for entry in entries:
        if tool.include_tag_regex is not None and not re.search(tool.include_tag_regex, entry.tag):
            continue
        if tool.exclude_tag_regex is not None and re.search(tool.exclude_tag_regex, entry.tag):
            continue
        if tool.include_title_regex is not None and not re.search(
            tool.include_title_regex, entry.title
        ):
            continue
        if tool.exclude_title_regex is not None and re.search(
            tool.exclude_title_regex, entry.title
        ):
            continue
        matched.append(entry)
    return tuple(matched)


def html_to_markdown(raw_html: str, *, entry_url: str) -> str:
    """Normalize an HTML fragment into deterministic GitHub-Flavored Markdown."""
    return _MarkdownRenderer(entry_url).render(raw_html)


def content_hash(body_md: str) -> str:
    """Return the lowercase SHA-256 hash of a normalized Markdown body."""
    return hashlib.sha256(body_md.encode("utf-8")).hexdigest()


def _decode_payload(payload: bytes) -> str:
    try:
        return payload.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise FeedParseError("feed is not valid UTF-8") from exc


def _reject_xxe(xml_text: str) -> None:
    scratch = _CDATA_RE.sub("", xml_text)
    scratch = _COMMENT_RE.sub("", scratch)
    if _XXE_RE.search(scratch) is not None:
        raise FeedParseError("feed contains a forbidden DOCTYPE or ENTITY declaration")


def _parse_root(xml_text: str, tool: ToolConfig) -> ET.Element:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise FeedParseError(f"feed is not well-formed XML: {exc}") from exc
    if tool.format == "atom":
        if root.tag != _ATOM_FEED_TAG:
            raise FeedParseError("feed root is not an Atom 1.0 <feed>")
    elif root.tag != "rss" or root.find("channel") is None:
        raise FeedParseError("feed root is not RSS 2.0 with a <channel>")
    return root


def _parse_atom(root: ET.Element, tool: ToolConfig) -> tuple[FeedEntry, ...]:
    return tuple(_atom_entry(entry, tool) for entry in root.findall(_ATOM_ENTRY_TAG))


def _atom_entry(entry: ET.Element, tool: ToolConfig) -> FeedEntry:
    release_id = _element_text(entry, f"{{{_ATOM_NS}}}id")
    if not release_id:
        raise FeedParseError(f"Atom entry in tool {tool.name} is missing <id>")
    url = _atom_url(entry, tool)
    title_text = _atom_title(entry)
    tag = _tag_from_url(url) or _tag_from_github_id(release_id) or title_text or release_id
    if not tag:
        raise FeedParseError(f"Atom entry in tool {tool.name} has an empty tag")
    title = title_text or tag
    if not title:
        raise FeedParseError(f"Atom entry in tool {tool.name} has an empty title")
    published_at = _atom_published(entry, tool)
    body_md = html_to_markdown(_atom_body(entry), entry_url=url)
    return FeedEntry(
        release_id=release_id,
        tag=tag,
        title=title,
        url=url,
        published_at=published_at,
        body_md=body_md,
        content_hash=content_hash(body_md),
    )


def _atom_url(entry: ET.Element, tool: ToolConfig) -> str:
    links = entry.findall(f"{{{_ATOM_NS}}}link")
    candidates = [
        (index, link) for index, link in enumerate(links) if (link.get("href") or "").strip()
    ]
    if not candidates:
        raise FeedParseError(f"Atom entry in tool {tool.name} is missing a link href")
    _, best = min(candidates, key=lambda item: (_link_rank(item[1]), item[0]))
    href = (best.get("href") or "").strip()
    try:
        validate_https_url(href, context=f"tools[{tool.name}].entry.url")
    except BoundaryError as exc:
        raise FeedParseError(str(exc)) from exc
    return href


def _link_rank(link: ET.Element) -> tuple[bool, int]:
    rel = link.get("rel")
    link_type = link.get("type")
    type_rank = 0 if link_type == "text/html" else 1 if link_type is None else 2
    return (rel not in {None, "alternate"}, type_rank)


def _tag_from_url(url: str) -> str | None:
    match = _RELEASE_TAG_PATH_RE.match(urlsplit(url).path)
    if match is None:
        return None
    tag = unquote(match.group(1)).strip("/")
    return tag or None


def _tag_from_github_id(release_id: str) -> str | None:
    match = _GITHUB_TAG_ID_RE.match(release_id)
    if match is None:
        return None
    return match.group(1) or None


def _atom_title(entry: ET.Element) -> str:
    element = entry.find(f"{{{_ATOM_NS}}}title")
    if element is None:
        return ""
    value = (element.text or "").strip()
    if element.get("type") == "html":
        value = html.unescape(value)
    return value


def _atom_published(entry: ET.Element, tool: ToolConfig) -> str:
    raw = _element_text(entry, f"{{{_ATOM_NS}}}published")
    if not raw:
        raw = _element_text(entry, f"{{{_ATOM_NS}}}updated")
    if not raw:
        raise FeedParseError(f"Atom entry in tool {tool.name} is missing a timestamp")
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise FeedParseError(f"Atom entry in tool {tool.name} has an invalid timestamp") from exc
    if parsed.tzinfo is None:
        raise FeedParseError(f"Atom entry in tool {tool.name} has a timezone-naive timestamp")
    return _format_utc(parsed)


def _atom_body(entry: ET.Element) -> str:
    element = entry.find(f"{{{_ATOM_NS}}}content")
    if element is None:
        element = entry.find(f"{{{_ATOM_NS}}}summary")
    if element is None:
        return ""
    element_type = element.get("type")
    if element_type == "xhtml":
        return (element.text or "") + "".join(
            ET.tostring(child, encoding="unicode", method="html") for child in element
        )
    if element_type == "text":
        return html.escape(element.text or "")
    return element.text or ""


def _parse_rss(root: ET.Element, tool: ToolConfig) -> tuple[FeedEntry, ...]:
    channel = root.find("channel")
    if channel is None:
        raise FeedParseError("RSS feed is missing <channel>")
    return tuple(_rss_entry(item, tool) for item in channel.findall("item"))


def _rss_entry(item: ET.Element, tool: ToolConfig) -> FeedEntry:
    url = _element_text(item, "link")
    if not url:
        raise FeedParseError(f"RSS item in tool {tool.name} is missing <link>")
    try:
        validate_https_url(url, context=f"tools[{tool.name}].entry.url")
    except BoundaryError as exc:
        raise FeedParseError(str(exc)) from exc

    release_id = _element_text(item, "guid") or url
    title_text = _element_text(item, "title")
    tag = _rss_tag(url, title_text)
    title = title_text or tag
    if not title:
        raise FeedParseError(f"RSS item in tool {tool.name} has an empty title")
    published_at = _rss_published(item, tool)
    body_md = html_to_markdown(_rss_body(item), entry_url=url)
    return FeedEntry(
        release_id=release_id,
        tag=tag,
        title=title,
        url=url,
        published_at=published_at,
        body_md=body_md,
        content_hash=content_hash(body_md),
    )


def _rss_tag(url: str, title: str) -> str:
    tag = _tag_from_url(url)
    if tag is not None:
        return tag
    trimmed = urlsplit(url).path.rstrip("/")
    segment = trimmed.rsplit("/", 1)[-1] if trimmed else ""
    return unquote(segment).strip() or title


def _rss_published(item: ET.Element, tool: ToolConfig) -> str:
    raw = _element_text(item, "pubDate")
    if not raw:
        raise FeedParseError(f"RSS item in tool {tool.name} is missing <pubDate>")
    if _RFC2822_ZONE_RE.search(raw) is None:
        raise FeedParseError(
            f"RSS item in tool {tool.name} has a pubDate without an explicit timezone"
        )
    parts = parsedate_tz(raw)
    if parts is None or parts[9] is None:
        raise FeedParseError(f"RSS item in tool {tool.name} has an invalid pubDate")
    try:
        parsed = datetime(
            *parts[:6],
            tzinfo=timezone(timedelta(seconds=parts[9])),
        )
    except ValueError as exc:
        raise FeedParseError(f"RSS item in tool {tool.name} has an invalid pubDate") from exc
    return _format_utc(parsed)


def _rss_body(item: ET.Element) -> str:
    encoded = item.findtext(f"{{{_CONTENT_NS}}}encoded")
    if encoded:
        return encoded
    return item.findtext("description") or ""


def _element_text(element: ET.Element, path: str) -> str:
    return (element.findtext(path) or "").strip()


def _format_utc(value: datetime) -> str:
    return value.astimezone(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _deduplicate(entries: Iterable[FeedEntry]) -> tuple[FeedEntry, ...]:
    seen: set[str] = set()
    unique: list[FeedEntry] = []
    for entry in entries:
        if entry.release_id in seen:
            continue
        seen.add(entry.release_id)
        unique.append(entry)
    return tuple(unique)


def _normalize_markdown(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in text.split("\n")]
    text = "\n".join(lines)
    text = _BLANK_LINES_RE.sub("\n\n", text)
    return text.strip()


def _node_tag(node: LexborNode) -> str:
    return (node.tag or "").lower()


def _element_children(node: LexborNode) -> Iterator[LexborNode]:
    child = node.first_child
    while child is not None:
        if child.is_element_node:
            yield child
        child = child.next


class _MarkdownRenderer:
    def __init__(self, entry_url: str) -> None:
        self._entry_url = entry_url

    def render(self, raw_html: str) -> str:
        parser = LexborHTMLParser(raw_html)
        self._strip_ignored(parser)
        body = parser.body
        if body is None:
            return ""
        return _normalize_markdown(self._render_container(body, depth=0))

    @staticmethod
    def _strip_ignored(parser: LexborHTMLParser) -> None:
        for tag in _STRIP_TAGS:
            for node in parser.css(tag):
                node.decompose()

    def _render_container(self, container: LexborNode, *, depth: int) -> str:
        parts: list[str] = []
        inline: list[str] = []
        child = container.first_child
        while child is not None:
            next_child = child.next
            if child.is_text_node:
                inline.append(child.text())
            elif child.is_element_node:
                tag = _node_tag(child)
                if tag in _INLINE_TAGS:
                    inline.append(self._render_inline(child, depth=depth))
                else:
                    text = "".join(inline).strip()
                    if text:
                        parts.append(text)
                    inline = []
                    block = self._render_block(child, depth=depth).strip()
                    if block:
                        parts.append(block)
            child = next_child
        text = "".join(inline).strip()
        if text:
            parts.append(text)
        return "\n\n".join(parts)

    def _render_inline_children(self, node: LexborNode, *, depth: int) -> str:
        parts: list[str] = []
        child = node.first_child
        while child is not None:
            next_child = child.next
            if child.is_text_node:
                parts.append(child.text())
            elif child.is_element_node:
                tag = _node_tag(child)
                if tag in _INLINE_TAGS:
                    parts.append(self._render_inline(child, depth=depth))
                else:
                    parts.append(self._render_block(child, depth=depth))
            child = next_child
        return "".join(parts)

    def _render_inline(self, node: LexborNode, *, depth: int) -> str:
        tag = _node_tag(node)
        if tag == "br":
            return "\n"
        if tag == "a":
            return self._render_link(node, depth=depth)
        if tag in {"strong", "b"}:
            return f"**{self._render_inline_children(node, depth=depth)}**"
        if tag in {"em", "i"}:
            return f"*{self._render_inline_children(node, depth=depth)}*"
        if tag == "code":
            return f"`{node.text()}`"
        return self._render_inline_children(node, depth=depth)

    def _render_link(self, node: LexborNode, *, depth: int) -> str:
        text = self._render_inline_children(node, depth=depth).strip()
        href = node.attributes.get("href")
        if href is None or not text:
            return text
        resolved = urljoin(self._entry_url, href.strip())
        try:
            validate_https_url(resolved, context="entry body link", allowed_hosts=None)
        except BoundaryError:
            return text
        return f"[{text}]({resolved})"

    def _render_block(self, node: LexborNode, *, depth: int) -> str:
        tag = _node_tag(node)
        if tag == "hr":
            return "---"
        level = _HEADING_LEVELS.get(tag)
        if level is not None:
            text = self._render_inline_children(node, depth=depth).strip()
            return f"{'#' * level} {text}".rstrip()
        if tag in {"ul", "ol"}:
            return self._render_list(node, depth=depth, ordered=tag == "ol")
        if tag == "blockquote":
            return self._render_blockquote(node, depth=depth)
        if tag == "pre":
            return self._render_pre(node)
        if tag == "table":
            return self._render_table(node)
        return self._render_container(node, depth=depth)

    def _render_list(
        self,
        node: LexborNode,
        *,
        depth: int,
        ordered: bool,
    ) -> str:
        lines: list[str] = []
        for child in _element_children(node):
            if _node_tag(child) == "li":
                lines.extend(self._render_list_item(child, depth=depth, ordered=ordered))
        return "\n".join(lines)

    def _render_list_item(
        self,
        item: LexborNode,
        *,
        depth: int,
        ordered: bool,
    ) -> list[str]:
        indent = "  " * depth
        marker = "1. " if ordered else "- "
        blocks: list[str] = []
        nested: list[str] = []
        inline: list[str] = []
        child = item.first_child
        while child is not None:
            next_child = child.next
            if child.is_text_node:
                inline.append(child.text())
            elif child.is_element_node:
                tag = _node_tag(child)
                if tag in {"ul", "ol"}:
                    text = "".join(inline).strip()
                    if text:
                        blocks.append(text)
                    inline = []
                    nested.append(self._render_list(child, depth=depth + 1, ordered=tag == "ol"))
                elif tag in _INLINE_TAGS:
                    inline.append(self._render_inline(child, depth=depth))
                else:
                    text = "".join(inline).strip()
                    if text:
                        blocks.append(text)
                    inline = []
                    block = self._render_block(child, depth=depth).strip()
                    if block:
                        blocks.append(block)
            child = next_child
        text = "".join(inline).strip()
        if text:
            blocks.append(text)

        lines = self._list_item_lines(blocks, indent=indent, marker=marker)
        lines.extend(nested)
        return lines

    @staticmethod
    def _list_item_lines(
        blocks: list[str],
        *,
        indent: str,
        marker: str,
    ) -> list[str]:
        if not blocks:
            return [(indent + marker).rstrip()]
        head_lines = blocks[0].splitlines() or [""]
        lines = [indent + marker + head_lines[0]]
        lines.extend(
            indent + "  " + continuation if continuation else "" for continuation in head_lines[1:]
        )
        for block in blocks[1:]:
            lines.extend(indent + "  " + line if line else "" for line in block.splitlines())
        return lines

    def _render_blockquote(self, node: LexborNode, *, depth: int) -> str:
        content = self._render_container(node, depth=depth).strip()
        if not content:
            return ""
        return "\n".join(f"> {line}" if line else ">" for line in content.splitlines())

    def _render_pre(self, node: LexborNode) -> str:
        content = node.text().strip("\n")
        return f"```\n{content}\n```"

    def _render_table(self, node: LexborNode) -> str:
        rows = _table_rows(node)
        if not rows:
            return ""
        cells = [[_table_cell(cell) for cell in _row_cells(row)] for row in rows]
        width = max((len(row) for row in cells), default=0)
        if width == 0:
            return ""
        lines: list[str] = []
        for index, row in enumerate(cells):
            padded = row + [""] * (width - len(row))
            lines.append("| " + " | ".join(padded) + " |")
            if index == 0:
                lines.append("| " + " | ".join("---" for _ in range(width)) + " |")
        return "\n".join(lines)


def _table_rows(table: LexborNode) -> list[LexborNode]:
    rows: list[LexborNode] = []
    for child in _element_children(table):
        tag = _node_tag(child)
        if tag == "tr":
            rows.append(child)
        elif tag in {"thead", "tbody", "tfoot"}:
            rows.extend(
                grandchild
                for grandchild in _element_children(child)
                if _node_tag(grandchild) == "tr"
            )
    return rows


def _row_cells(row: LexborNode) -> list[LexborNode]:
    return [child for child in _element_children(row) if _node_tag(child) in {"td", "th"}]


def _table_cell(cell: LexborNode) -> str:
    text = _WHITESPACE_RE.sub(" ", cell.text()).strip()
    return text.replace("|", "\\|")


__all__ = [
    "FeedEntry",
    "FeedParseError",
    "content_hash",
    "filter_entries",
    "html_to_markdown",
    "parse_feed",
]

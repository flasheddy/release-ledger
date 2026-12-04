"""Offline XML parsing, filtering, and HTML-to-Markdown tests."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from release_ledger.config import load_manifest
from release_ledger.exit_codes import EXIT_SCHEMA_ERROR
from release_ledger.feeds import (
    FeedParseError,
    content_hash,
    filter_entries,
    html_to_markdown,
    parse_feed,
)
from release_ledger.models import ManifestConfig, ToolConfig

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOLS_TOML = REPO_ROOT / "tools.toml"
FEEDS_DIR = Path(__file__).resolve().parent / "fixtures" / "feeds"
EMPTY_HASH = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
ENTRY_URL = "https://github.com/o/r/releases/tag/v1"


@pytest.fixture(scope="module")
def manifest() -> ManifestConfig:
    return load_manifest(TOOLS_TOML)


def _tool(manifest: ManifestConfig, name: str) -> ToolConfig:
    return next(tool for tool in manifest.tools if tool.name == name)


def _fixture(name: str) -> bytes:
    return (FEEDS_DIR / name).read_bytes()


def _synthetic_tool(
    *,
    feed_format: str = "atom",
    include_tag_regex: str | None = None,
    exclude_tag_regex: str | None = None,
    include_title_regex: str | None = None,
    exclude_title_regex: str | None = None,
) -> ToolConfig:
    return ToolConfig.model_validate(
        {
            "name": "synthetic",
            "tier": "secondary",
            "feed_url": "https://example.com/feed.xml",
            "format": feed_format,
            "origin": "bootstrap",
            "include_tag_regex": include_tag_regex,
            "exclude_tag_regex": exclude_tag_regex,
            "include_title_regex": include_title_regex,
            "exclude_title_regex": exclude_title_regex,
        }
    )


@pytest.mark.parametrize(
    ("tool_name", "fixture_name", "expected_tags"),
    [
        ("opencode", "atom_opencode.xml", ["v1.2.3"]),
        ("typos", "atom_typos.xml", ["v1.2.3"]),
        ("taplo", "atom_taplo.xml", ["0.9.0"]),
        ("rumdl", "atom_rumdl.xml", ["v1.2.2"]),
        ("bun", "atom_bun.xml", ["bun-v1.2.3"]),
        ("go", "atom_go.xml", ["go1.27.4"]),
        ("gopls", "atom_gopls.xml", ["gopls/v0.24.0"]),
        ("typescript", "atom_typescript.xml", ["v5.9.3"]),
        ("ripgrep", "atom_ripgrep.xml", ["14.1.0"]),
        ("clash-verge-rev", "atom_clash_verge_rev.xml", ["v2.0.0"]),
        ("paru", "atom_paru.xml", ["v2.0.0"]),
    ],
)
def test_atom_monorepo_regex_filters(
    manifest: ManifestConfig,
    *,
    tool_name: str,
    fixture_name: str,
    expected_tags: list[str],
) -> None:
    tool = _tool(manifest, tool_name)
    entries = parse_feed(_fixture(fixture_name), tool=tool)
    matched = filter_entries(entries, tool=tool)

    assert [entry.tag for entry in matched] == expected_tags
    assert len(entries) > len(matched)


def test_atom_document_order_ignores_updated_order(manifest: ManifestConfig) -> None:
    entries = parse_feed(_fixture("atom_duckdb_order.xml"), tool=_tool(manifest, "duckdb"))

    assert [entry.tag for entry in entries] == ["v1.5.4", "v1.4.5", "v1.5.3"]
    assert [entry.published_at for entry in entries] == [
        "2026-11-30T10:00:00Z",
        "2026-12-02T10:00:00Z",
        "2026-12-01T10:00:00Z",
    ]


def test_atom_microsecond_truncation(manifest: ManifestConfig) -> None:
    [entry] = parse_feed(_fixture("atom_fractional.xml"), tool=_tool(manifest, "uv"))

    assert entry.published_at == "2026-12-01T22:25:48Z"


def test_atom_xhtml_inner_serialization(manifest: ManifestConfig) -> None:
    [entry] = parse_feed(_fixture("atom_xhtml.xml"), tool=_tool(manifest, "uv"))

    assert entry.body_md == "Hello **world** [docs](https://github.com/docs)"


def test_atom_text_content_preserves_angle_brackets(manifest: ManifestConfig) -> None:
    [entry] = parse_feed(_fixture("atom_text.xml"), tool=_tool(manifest, "uv"))

    assert entry.body_md == "<not-a-tag> & more"


def test_atom_tag_and_title_fallbacks(manifest: ManifestConfig) -> None:
    entries = parse_feed(_fixture("atom_fallbacks.xml"), tool=_tool(manifest, "uv"))

    assert [(entry.tag, entry.title) for entry in entries] == [
        ("v2.0.0", "v2.0.0"),
        ("v3.0.0", "Rust & Cargo"),
        ("v4.0.0", "Title 4"),
    ]
    assert all(entry.published_at == "2026-12-01T00:00:00Z" for entry in entries)


def test_atom_link_preference(manifest: ManifestConfig) -> None:
    [entry] = parse_feed(_fixture("atom_link_preference.xml"), tool=_tool(manifest, "uv"))

    assert entry.url == "https://github.com/o/r/releases/tag/preferred"
    assert entry.tag == "preferred"


def test_atom_duplicate_release_ids_keep_first(manifest: ManifestConfig) -> None:
    entries = parse_feed(_fixture("atom_dup_ids.xml"), tool=_tool(manifest, "uv"))

    assert len(entries) == 1
    assert entries[0].title == "First"


@pytest.mark.parametrize(
    "fixture_name",
    ["atom_missing_id.xml", "atom_missing_link.xml"],
)
def test_atom_missing_required_fields(manifest: ManifestConfig, fixture_name: str) -> None:
    with pytest.raises(FeedParseError) as raised:
        parse_feed(_fixture(fixture_name), tool=_tool(manifest, "uv"))

    assert raised.value.exit_code == EXIT_SCHEMA_ERROR


def test_rss_cachyos_guid_dates_and_title_filter(manifest: ManifestConfig) -> None:
    tool = _tool(manifest, "cachyos")
    entries = parse_feed(_fixture("rss_cachyos.xml"), tool=tool)
    matched = filter_entries(entries, tool=tool)

    assert [entry.title for entry in matched] == [
        "CachyOS December Release",
        "CachyOS January Release",
    ]
    assert [entry.release_id for entry in entries] == [
        "tag:cachyos.org,2026:1",
        "tag:cachyos.org,2026:2",
        "tag:cachyos.org,2026:3",
    ]
    assert entries[0].published_at == "2026-12-01T22:25:48Z"
    assert entries[1].published_at == "2026-12-01T22:25:48Z"
    assert entries[2].published_at == "2026-12-01T22:25:48Z"


def test_rss_guid_less_falls_back_to_link() -> None:
    tool = _synthetic_tool(feed_format="rss")
    entries = parse_feed(_fixture("rss_guid_less.xml"), tool=tool)

    assert [entry.release_id for entry in entries] == [
        "https://example.com/releases/1.2.3",
        "https://example.com/releases/tag/v4.5.6",
        "https://example.com/blog/post/",
        "https://example.com",
    ]
    assert [entry.tag for entry in entries] == ["1.2.3", "v4.5.6", "post", "Root Title"]


def test_rss_missing_guid_and_link_fails() -> None:
    with pytest.raises(FeedParseError) as raised:
        parse_feed(
            _fixture("rss_missing_fields.xml"),
            tool=_synthetic_tool(feed_format="rss"),
        )

    assert raised.value.exit_code == EXIT_SCHEMA_ERROR


@pytest.mark.parametrize("fixture_name", ["rss_missing_tz.xml", "rss_invalid_date.xml"])
def test_rss_invalid_pubdate_fails(fixture_name: str) -> None:
    with pytest.raises(FeedParseError) as raised:
        parse_feed(_fixture(fixture_name), tool=_synthetic_tool(feed_format="rss"))

    assert raised.value.exit_code == EXIT_SCHEMA_ERROR


def test_rss_content_encoded_takes_priority() -> None:
    entries = parse_feed(_fixture("rss_body.xml"), tool=_synthetic_tool(feed_format="rss"))

    assert [entry.body_md for entry in entries] == [
        "Encoded",
        "Description",
        "",
    ]


def test_filter_precedence_and_zero_matches() -> None:
    entries = parse_feed(
        _fixture("atom_filters.xml"),
        tool=_synthetic_tool(),
    )
    combined = _synthetic_tool(
        include_tag_regex=r"^v",
        exclude_tag_regex=r"-rc",
        include_title_regex=r"^Release",
        exclude_title_regex=r"^chore",
    )

    assert [entry.tag for entry in filter_entries(entries, tool=combined)] == ["v1.0.0"]

    include_title = _synthetic_tool(include_title_regex=r"^Release")
    exclude_title = _synthetic_tool(exclude_title_regex=r"^chore")
    include_tag = _synthetic_tool(include_tag_regex=r"^v")
    exclude_tag = _synthetic_tool(exclude_tag_regex=r"-rc")

    assert len(filter_entries(entries, tool=include_title)) == 3
    assert len(filter_entries(entries, tool=exclude_title)) == 3
    assert len(filter_entries(entries, tool=include_tag)) == 3
    assert len(filter_entries(entries, tool=exclude_tag)) == 3

    no_match = _synthetic_tool(include_tag_regex=r"^does-not-match$")
    assert filter_entries(entries, tool=no_match) == ()


def test_zero_entry_feed_is_clean(manifest: ManifestConfig) -> None:
    tool = _tool(manifest, "uv")
    entries = parse_feed(_fixture("atom_empty.xml"), tool=tool)

    assert entries == ()
    assert filter_entries(entries, tool=tool) == ()


def test_substring_regex_semantics() -> None:
    entries = parse_feed(_fixture("atom_filters.xml"), tool=_synthetic_tool())
    tool = _synthetic_tool(include_tag_regex=r"1\.0")

    assert [entry.tag for entry in filter_entries(entries, tool=tool)] == ["v1.0.0"]


@pytest.mark.parametrize(
    "fixture_name",
    ["atom_xxe_doctype.xml", "atom_xxe_entity.xml"],
)
def test_xxe_declarations_are_rejected(manifest: ManifestConfig, fixture_name: str) -> None:
    with pytest.raises(FeedParseError) as raised:
        parse_feed(_fixture(fixture_name), tool=_tool(manifest, "uv"))

    assert raised.value.exit_code == EXIT_SCHEMA_ERROR


@pytest.mark.parametrize(
    "fixture_name",
    ["atom_doctype_in_cdata.xml", "atom_doctype_in_comment.xml"],
)
def test_doctype_inside_cdata_or_comment_is_allowed(
    manifest: ManifestConfig, fixture_name: str
) -> None:
    entries = parse_feed(_fixture(fixture_name), tool=_tool(manifest, "uv"))

    assert len(entries) == 1


def test_malformed_xml_fails(manifest: ManifestConfig) -> None:
    with pytest.raises(FeedParseError) as raised:
        parse_feed(_fixture("atom_malformed.xml"), tool=_tool(manifest, "uv"))

    assert raised.value.exit_code == EXIT_SCHEMA_ERROR


def test_wrong_root_dialect_fails(manifest: ManifestConfig) -> None:
    with pytest.raises(FeedParseError):
        parse_feed(_fixture("rss_cachyos.xml"), tool=_tool(manifest, "uv"))
    with pytest.raises(FeedParseError):
        parse_feed(_fixture("atom_empty.xml"), tool=_tool(manifest, "cachyos"))


def test_invalid_utf8_fails(manifest: ManifestConfig) -> None:
    with pytest.raises(FeedParseError) as raised:
        parse_feed(b"<feed>\xff</feed>", tool=_tool(manifest, "uv"))

    assert raised.value.exit_code == EXIT_SCHEMA_ERROR


def test_utf8_bom_is_accepted(manifest: ManifestConfig) -> None:
    payload = b"\xef\xbb\xbf" + _fixture("atom_empty.xml")

    assert parse_feed(payload, tool=_tool(manifest, "uv")) == ()


@pytest.mark.parametrize(
    ("raw_html", "expected"),
    [
        ("", ""),
        ("1.29.3", "1.29.3"),
        ("v4.5.1", "v4.5.1"),
        ("<h1>One</h1><h2>Two</h2>", "# One\n\n## Two"),
        ("<p>a</p><hr><p>b</p>", "a\n\n---\n\nb"),
        ('<p><img src="x" alt="bad">Logo</p>', "Logo"),
        (
            "<details><summary>More</summary><p>Body</p></details>",
            "More\n\nBody",
        ),
        (
            "<ul><li>one</li><li>two<ul><li>sub</li></ul></li></ul>",
            "- one\n- two\n  - sub",
        ),
        ("<blockquote><p>a</p><p>b</p></blockquote>", "> a\n>\n> b"),
        ("<p>Use <code>uv</code>.</p>", "Use `uv`."),
        ("<pre><code>a\nb</code></pre>", "```\na\nb\n```"),
        (
            "<p><strong>bold</strong> and <em>em</em></p>",
            "**bold** and *em*",
        ),
        ("<p>a<br>b</p>", "a\nb"),
        (
            "<div><script>bad()</script><style>x{}</style><svg><text>s</text></svg>"
            "<iframe>f</iframe><object>o</object><noscript>n</noscript>ok</div>",
            "ok",
        ),
        ("<p>a</p>\r\n\r\n\r\n<p>b</p>", "a\n\nb"),
        ("<p>a   </p><p>b</p>", "a\n\nb"),
    ],
)
def test_html_to_markdown_core(raw_html: str, expected: str) -> None:
    assert html_to_markdown(raw_html, entry_url=ENTRY_URL) == expected


@pytest.mark.parametrize(
    ("raw_html", "expected"),
    [
        ("<p>* _ [ ] # ` - \\</p>", "* _ [ ] # ` - \\"),
        ("<p>plain (text) {braces}</p>", "plain (text) {braces}"),
    ],
)
def test_markdown_metacharacters_are_not_escaped(raw_html: str, expected: str) -> None:
    assert html_to_markdown(raw_html, entry_url=ENTRY_URL) == expected


@pytest.mark.parametrize(
    ("href", "expected"),
    [
        ("/docs", "[Docs](https://github.com/docs)"),
        (
            "CHANGELOG.md",
            "[Changes](https://github.com/o/r/releases/tag/CHANGELOG.md)",
        ),
        (
            "./guide",
            "[Guide](https://github.com/o/r/releases/tag/guide)",
        ),
        (
            "#install",
            "[Install](https://github.com/o/r/releases/tag/v1#install)",
        ),
        ("https://gitlab.com/x", "[X](https://gitlab.com/x)"),
        ("http://example.com/x", "X"),
        ("javascript:alert(1)", "X"),
        ("https://127.0.0.1/x", "X"),
    ],
)
def test_link_resolution(href: str, expected: str) -> None:
    labels = {
        "/docs": "Docs",
        "CHANGELOG.md": "Changes",
        "./guide": "Guide",
        "#install": "Install",
        "https://gitlab.com/x": "X",
    }
    label = labels.get(href, "X")

    assert html_to_markdown(f'<p><a href="{href}">{label}</a></p>', entry_url=ENTRY_URL) == expected


def test_link_without_href_is_plain_text() -> None:
    assert html_to_markdown("<p><a>Plain</a></p>", entry_url=ENTRY_URL) == "Plain"


def test_table_uses_direct_child_rows_only() -> None:
    raw_html = """
    <table>
      <thead><tr><th>Name</th><th>Value</th></tr></thead>
      <tbody>
        <tr><td>A|B</td><td>outer</td></tr>
        <tr><td>C</td></tr>
        <tr>
          <td><table><tr><td>nested</td></tr></table></td>
          <td>D</td>
        </tr>
      </tbody>
      <tfoot><tr><td>E</td><td>F</td></tr></tfoot>
    </table>
    """
    expected = "\n".join(
        [
            "| Name | Value |",
            "| --- | --- |",
            "| A\\|B | outer |",
            "| C |  |",
            "| nested | D |",
            "| E | F |",
        ]
    )

    assert html_to_markdown(raw_html, entry_url=ENTRY_URL) == expected


def test_short_and_empty_bodies_hash(manifest: ManifestConfig) -> None:
    entries = parse_feed(_fixture("atom_short_bodies.xml"), tool=_tool(manifest, "rustup"))

    assert [entry.body_md for entry in entries] == [
        "",
        "1.29.3",
        "v4.5.1",
        "[notes](https://github.com/notes)",
    ]
    for entry in entries:
        expected_hash = hashlib.sha256(entry.body_md.encode("utf-8")).hexdigest()
        assert entry.content_hash == expected_hash
    assert entries[0].content_hash == EMPTY_HASH
    assert len(entries[0].content_hash) == 64


def test_content_hash_is_stable() -> None:
    assert content_hash("same") == content_hash("same")
    assert content_hash("same") != content_hash("different")
    assert content_hash("") == EMPTY_HASH

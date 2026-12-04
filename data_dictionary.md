# Data Dictionary

`release-ledger` has one persistent store and a frozen set of JSON report contracts. All paths are resolved from `tools.toml`; runtime code reads no environment variables.

## State database

Default path: `out/state.db` (`[settings].state_db`). The database is SQLite 3 with `PRAGMA user_version = 1`, `STRICT` tables, and WAL journal mode.

- Writers (`sync`, `ack`) commit each data batch in one `BEGIN IMMEDIATE ... COMMIT` transaction; a brand-new database bootstraps its schema in its own transaction before the first sync batch.
- Readers (`digest`, `status`, and the pre-sync validator cache read) open `file:<uri-escaped-path>?mode=ro` with `uri=True`, set only `PRAGMA query_only = ON` and `PRAGMA foreign_keys = ON`, and never use `immutable=1`.
- A missing database fails `digest`, `ack`, and `status` with exit `69`; a non-`1` `user_version` or missing required table fails with exit `1`.

### `tools`

| Column | Type | Null | Constraint |
| :--- | :--- | :--- | :--- |
| `name` | `TEXT` | no | Primary key; `length(name) > 0`. |
| `tier` | `TEXT` | no | One of `core`, `secondary`. |
| `format` | `TEXT` | no | One of `atom`, `rss`. |
| `origin` | `TEXT` | no | One of `declared`, `bootstrap`, `transitive`, `umbrella`. |
| `feed_url` | `TEXT` | no | Matches `https://%`. |
| `etag` | `TEXT` | yes | Cached `ETag` validator. |
| `last_modified` | `TEXT` | yes | Cached `Last-Modified` validator. |
| `last_checked_at` | `TEXT` | yes | Null or 20-character `YYYY-MM-DDTHH:MM:SSZ`. |
| `last_synced_at` | `TEXT` | yes | Null or 20-character `YYYY-MM-DDTHH:MM:SSZ`. |
| `last_status` | `TEXT` | no | One of `ok`, `not_modified`, `schema_error`, `unavailable`. |
| `last_error` | `TEXT` | yes | Latest classified error message. |

### `releases`

| Column | Type | Null | Constraint |
| :--- | :--- | :--- | :--- |
| `tool` | `TEXT` | no | References `tools(name)` with `ON DELETE CASCADE`. |
| `release_id` | `TEXT` | no | `length(release_id) > 0`. |
| `tag` | `TEXT` | no | `length(tag) > 0`. |
| `title` | `TEXT` | no | `length(title) > 0`. |
| `url` | `TEXT` | no | Matches `https://%`. |
| `published_at` | `TEXT` | no | 20-character `YYYY-MM-DDTHH:MM:SSZ`. |
| `body_md` | `TEXT` | no | Normalized GitHub-Flavored Markdown; may be empty. |
| `content_hash` | `TEXT` | no | 64 lowercase hexadecimal characters (`sha256(body_md)`). |
| `first_seen_at` | `TEXT` | no | 20-character `YYYY-MM-DDTHH:MM:SSZ`. |
| `acked_at` | `TEXT` | yes | Null (unread) or 20-character `YYYY-MM-DDTHH:MM:SSZ`. |

Primary key: `(tool, release_id)`.

Index `idx_releases_unacked` covers `(acked_at, published_at DESC, tool, release_id)`.

### `sync_runs`

| Column | Type | Null | Constraint |
| :--- | :--- | :--- | :--- |
| `run_id` | `INTEGER` | no | Primary key. |
| `started_at` | `TEXT` | no | 20-character `YYYY-MM-DDTHH:MM:SSZ`. |
| `finished_at` | `TEXT` | no | 20-character `YYYY-MM-DDTHH:MM:SSZ`. |
| `exit_code` | `INTEGER` | no | One of `0`, `1`, `3`, `69`. |
| `tools_requested` | `TEXT` | no | Compact JSON array of explicit `--tool` names; `[]` for all enabled tools. |
| `tools_checked` | `INTEGER` | no | `>= 0`. |
| `tools_succeeded` | `INTEGER` | no | `>= 0`. |
| `tools_not_modified` | `INTEGER` | no | `>= 0`. |
| `tools_failed` | `INTEGER` | no | `>= 0`. |
| `releases_inserted` | `INTEGER` | no | `>= 0`. |
| `releases_updated` | `INTEGER` | no | `>= 0`. |
| `error_summary` | `TEXT` | yes | `NULL` on success. |

## JSON reports

Every report is emitted as exactly one UTF-8 JSON object followed by `\n`. Structured reports set `"ok": exit_code == 0`. The `GenericError` form is used only when a post-parse failure prevents constructing a command-specific report.

### `GenericError`

```json
{
  "ok": false,
  "exit_code": 69,
  "error": "state database not found at out/state.db; run 'release-ledger sync' first"
}
```

| Field | Type | Null | Notes |
| :--- | :--- | :--- | :--- |
| `ok` | `boolean` | no | Always `false`. |
| `exit_code` | `integer` | no | `1`, `64`, or `69` depending on the failure. |
| `error` | `string` | no | Human-readable diagnostic. |

### `ValidateReport`

```json
{
  "ok": true,
  "exit_code": 0,
  "manifest": "tools.toml",
  "tools_total": 36,
  "tools_enabled": 36,
  "allowed_hosts": ["cachyos.org", "github.com"],
  "errors": []
}
```

| Field | Type | Null | Notes |
| :--- | :--- | :--- | :--- |
| `ok` | `boolean` | no | `true` for a clean manifest. |
| `exit_code` | `integer` | no | `0` or `1`. |
| `manifest` | `string` | no | Manifest path as provided. |
| `tools_total` | `integer` | no | `0` on schema failure. |
| `tools_enabled` | `integer` | no | `0` on schema failure. |
| `allowed_hosts` | `array[string]` | no | `[]` on schema failure. |
| `errors` | `array[string]` | no | Validation messages. |

### `SyncReport`

```json
{
  "ok": true,
  "exit_code": 0,
  "dry_run": false,
  "init_ack": false,
  "started_at": "2026-12-03T14:30:00Z",
  "finished_at": "2026-12-03T14:30:04Z",
  "tools_checked": 36,
  "tools_succeeded": 35,
  "tools_not_modified": 1,
  "tools_failed": 0,
  "releases_inserted": 4,
  "releases_updated": 0,
  "results": [
    {
      "tool": "uv",
      "status": "ok",
      "exit_code": 0,
      "http_status": 200,
      "entries_fetched": 10,
      "entries_matched": 10,
      "releases_inserted": 1,
      "releases_updated": 0,
      "error": null
    }
  ]
}
```

| Field | Type | Null | Notes |
| :--- | :--- | :--- | :--- |
| `ok` | `boolean` | no | `exit_code == 0`. |
| `exit_code` | `integer` | no | Resolved batch exit. |
| `dry_run` | `boolean` | no | Echoes `--dry-run`. |
| `init_ack` | `boolean` | no | Echoes `--init-ack`. |
| `started_at` | `string` | no | Whole-second UTC timestamp. |
| `finished_at` | `string` | no | Whole-second UTC timestamp. |
| `tools_checked` | `integer` | no | Number of selected tools. |
| `tools_succeeded` | `integer` | no | `status == "ok"`. |
| `tools_not_modified` | `integer` | no | `status == "not_modified"`. |
| `tools_failed` | `integer` | no | `schema_error` or `unavailable`. |
| `releases_inserted` | `integer` | no | New rows. |
| `releases_updated` | `integer` | no | Changed rows. |
| `results` | `array[SyncToolResult]` | no | Per-tool results in selected order. |

`SyncToolResult` fields: `tool` (string), `status` (`ok`, `not_modified`, `schema_error`, `unavailable`), `exit_code` (integer), `http_status` (integer or null), `entries_fetched` (integer), `entries_matched` (integer), `releases_inserted` (integer), `releases_updated` (integer), `error` (string or null).

### `DigestReport`

```json
{
  "ok": true,
  "exit_code": 0,
  "tier": null,
  "limit": null,
  "include_acked": false,
  "total_matching": 1,
  "returned_count": 1,
  "releases": [
    {
      "tool": "uv",
      "tier": "core",
      "release_id": "tag:github.com,2008:Repository/728612232/0.13.12",
      "tag": "0.13.12",
      "title": "0.13.12",
      "url": "https://github.com/astral-sh/uv/releases/tag/0.13.12",
      "published_at": "2026-12-01T22:25:48Z",
      "first_seen_at": "2026-12-03T14:30:04Z",
      "acked_at": null,
      "content_hash": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
      "body_md": "## Release Notes\n\nReleased on 2026-12-01.",
      "config_paths": []
    }
  ]
}
```

| Field | Type | Null | Notes |
| :--- | :--- | :--- | :--- |
| `ok` | `boolean` | no | Always `true` on a successful query, including zero matches. |
| `exit_code` | `integer` | no | `0`. |
| `tier` | `string` | yes | Echoes `--tier` (`core` or `secondary`); otherwise `null`. |
| `limit` | `integer` | yes | Echoes `--limit`; otherwise `null`. |
| `include_acked` | `boolean` | no | Echoes `--all`. |
| `total_matching` | `integer` | no | Matches before `--limit`. |
| `returned_count` | `integer` | no | `len(releases)`. |
| `releases` | `array[DigestRelease]` | no | SQL order: tier, newest published, tool, release ID. |

`DigestRelease` fields: `tool` (string), `tier` (`core` or `secondary`), `release_id`, `tag`, `title`, `url`, `published_at`, `first_seen_at`, `content_hash`, `body_md` (strings), `acked_at` (string or null), `config_paths` (array of strings from `tools.toml`; `[]` when the tool is no longer configured).

### `AckReport`

```json
{
  "ok": true,
  "exit_code": 0,
  "scope": "tool",
  "tools": ["uv"],
  "release_id": null,
  "acked_count": 2,
  "acked_at": "2026-12-03T14:35:00Z"
}
```

| Field | Type | Null | Notes |
| :--- | :--- | :--- | :--- |
| `ok` | `boolean` | no | `false` only when a requested release row does not exist. |
| `exit_code` | `integer` | no | `0`, or `3` for a missing `--release` target. |
| `scope` | `string` | no | `all`, `tool`, or `release`. |
| `tools` | `array[string]` | no | Sorted updated tools for `all`; sorted requested tools for `tool`/`release`. |
| `release_id` | `string` | yes | Echoes `--release`; otherwise `null`. |
| `acked_count` | `integer` | no | Rows updated by this call. |
| `acked_at` | `string` | yes | Timestamp used, or `null` when `acked_count == 0`. |

### `ReconcileReport`

```json
{
  "ok": true,
  "exit_code": 0,
  "chezmoi_dir": "/path/to/chezmoi",
  "files_scanned": ["packages/00-base.txt", "toolchains/uv.txt"],
  "active_entries": 42,
  "archive_entries": 3,
  "matched_tools": 30,
  "ignored_entries": 15,
  "unclassified": [],
  "orphaned": []
}
```

| Field | Type | Null | Notes |
| :--- | :--- | :--- | :--- |
| `ok` | `boolean` | no | `true` when both drift lists are empty. |
| `exit_code` | `integer` | no | `0` clean, `1` drift. |
| `chezmoi_dir` | `string` | no | Resolved absolute path of `--chezmoi-dir`. |
| `files_scanned` | `array[string]` | no | Declared inventory files read, sorted lexicographically. |
| `active_entries` | `integer` | no | Unique active `(source_file, package)` entries. |
| `archive_entries` | `integer` | no | Unique archive entries. |
| `matched_tools` | `integer` | no | Entries matched by `[[tools]].chezmoi_packages` (tracked-wins). |
| `ignored_entries` | `integer` | no | Entries matched only by `[chezmoi].ignore`. |
| `unclassified` | `array[UnclassifiedEntry]` | no | `{"source_file": string, "package": string}`. |
| `orphaned` | `array[OrphanedEntry]` | no | `{"tool": string, "pattern": string}`. |

### `StatusReport`

```json
{
  "ok": true,
  "exit_code": 0,
  "state_db": "out/state.db",
  "configured_tools": 36,
  "enabled_tools": 36,
  "tracked_tools_in_db": 36,
  "total_releases": 312,
  "unacked_releases": 4,
  "last_sync": {
    "run_id": 1,
    "started_at": "2026-12-03T14:30:00Z",
    "finished_at": "2026-12-03T14:30:04Z",
    "exit_code": 0,
    "releases_inserted": 4,
    "releases_updated": 0
  },
  "tools": [
    {
      "name": "uv",
      "tier": "core",
      "enabled": true,
      "last_status": "ok",
      "last_checked_at": "2026-12-03T14:30:04Z",
      "last_synced_at": "2026-12-03T14:30:04Z",
      "total_releases": 10,
      "unacked_releases": 1,
      "last_error": null
    }
  ]
}
```

| Field | Type | Null | Notes |
| :--- | :--- | :--- | :--- |
| `ok` | `boolean` | no | Always `true` on a successful query. |
| `exit_code` | `integer` | no | `0`. |
| `state_db` | `string` | no | Configured `[settings].state_db` string. |
| `configured_tools` | `integer` | no | Manifest tool count. |
| `enabled_tools` | `integer` | no | Manifest tools with `enabled = true`. |
| `tracked_tools_in_db` | `integer` | no | Rows in SQLite `tools`. |
| `total_releases` | `integer` | no | All persisted releases. |
| `unacked_releases` | `integer` | no | Releases with `acked_at IS NULL`. |
| `last_sync` | `object` | yes | Latest `sync_runs` row by `run_id`; `null` when none. |
| `tools` | `array[StatusTool]` | no | All configured tools in manifest order. |

`StatusSync` fields: `run_id` (integer), `started_at`, `finished_at` (strings), `exit_code`, `releases_inserted`, `releases_updated` (integers).

`StatusTool` fields: `name` (string), `tier` (`core` or `secondary`), `enabled` (boolean), `last_status` (`ok`, `not_modified`, `schema_error`, `unavailable`, or `never_synced`), `last_checked_at` and `last_synced_at` (string or null), `total_releases` and `unacked_releases` (integers), `last_error` (string or null). Configured tools absent from SQLite report `never_synced`, null timestamps, and zero counts.

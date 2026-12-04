# release-ledger

[![Verify](https://github.com/flasheddy/release-ledger/actions/workflows/ci.yml/badge.svg)](https://github.com/flasheddy/release-ledger/actions/workflows/ci.yml)

`release-ledger` is a standalone Python 3.13+ CLI that polls curated Atom 1.0 and RSS 2.0 release feeds declared in `tools.toml`, normalizes release notes to Markdown, and keeps deduplicated history plus acknowledgments in a `STRICT` SQLite database at `out/state.db`. It also audits package coverage against a local `chezmoi` source tree in read-only mode. No credentials, environment configuration, or network services beyond the declared public HTTPS feeds are required.

## Requirements

- Python 3.13+
- [uv](https://docs.astral.sh/uv/)
- [just](https://github.com/casey/just) and [gitleaks](https://github.com/gitleaks/gitleaks) for development gates
- Docker (optional)

## Quick start

```fish
uv sync --frozen
uv run --frozen --no-sync release-ledger validate
uv run --frozen --no-sync release-ledger sync --dry-run
```

`validate` checks `tools.toml` without network or SQLite access. `sync --dry-run` fetches feeds and reports changes without writing state.

## Commands

Global options `--manifest PATH` (default `tools.toml`) and `--json` are accepted before or after the subcommand. `--help`, `--version`, and no-argument invocation always print plain text and exit `0`.

| Command | Purpose |
| :--- | :--- |
| `validate` | Validate manifest schema and boundary rules. |
| `sync [--tool NAME ...] [--dry-run] [--init-ack]` | Fetch enabled feeds and persist release history. |
| `digest [--tool NAME ...] [--tier core\|secondary] [--all] [--limit N]` | Show unacknowledged releases grouped by tier and tool. |
| `ack (--all \| --tool NAME ...) [--release RELEASE_ID]` | Acknowledge releases. |
| `status` | Summarize the latest sync and all configured tools. |
| `reconcile --chezmoi-dir PATH` | Audit package coverage against a `chezmoi` tree. |

Examples:

```fish
uv run --frozen --no-sync release-ledger sync
uv run --frozen --no-sync release-ledger digest --tier core --limit 10
uv run --frozen --no-sync release-ledger ack --tool uv
uv run --frozen --no-sync release-ledger ack --tool uv --release 0.13.12
uv run --frozen --no-sync release-ledger status --json
uv run --frozen --no-sync release-ledger reconcile --chezmoi-dir ~/.local/share/chezmoi
```

`--json` emits exactly one JSON object on `stdout` for report-producing commands. Post-parse errors use a `GenericError` object (`ok: false`, `exit_code`, `error`); pre-parse argument errors stay plain text on `stderr`. See [`data_dictionary.md`](data_dictionary.md) for every report field.

## Exit codes

| Exit Code | Constant | Meaning |
| :--- | :--- | :--- |
| `0` | `SUCCESS` | Command completed successfully, including idempotent `ack` and zero-match `digest`. |
| `1` | `SCHEMA_ERROR` | Invalid manifest, feed schema/boundary failure, unsupported SQLite version, or `reconcile` drift. |
| `3` | `EMPTY_BATCH` | No enabled tools for a default `sync`, or an `ack --release` target does not exist. |
| `64` | `EX_USAGE` | Invalid flags or combinations, unknown tool, invalid limit, or invalid path shape. |
| `69` | `UNAVAILABLE` | Network, filesystem, missing state database, or SQLite operational failure. |

## State database

`out/state.db` is a SQLite 3 database using `STRICT` tables, `PRAGMA user_version = 1`, and WAL mode. `validate` and `reconcile` do not require it. `digest` and `status` open it read-only through `file:<path>?mode=ro`; `sync` and `ack` write through a single immediate transaction. Do not edit the database by hand.

## Container

```fish
docker build -t release-ledger:latest .
docker run --rm --read-only release-ledger:latest --help
docker run --rm --read-only release-ledger:latest validate
docker run --rm --read-only -v ~/.local/share/chezmoi:/chezmoi:ro release-ledger:latest reconcile --chezmoi-dir /chezmoi
```

Stateless commands run with a read-only root filesystem. Mount a writable volume for stateful commands and WAL readers:

```fish
docker run --rm --read-only -v release-ledger-out:/app/out release-ledger:latest sync
docker run --rm --read-only -v release-ledger-out:/app/out release-ledger:latest digest
```

The image runs as non-root `appuser` and installs the locked console script at `/app/.venv/bin/release-ledger`.

## Development

```fish
just check
just lint-md
```

`just check` runs the lockfile check, Ruff lint/format, basedpyright strict, gitleaks, and the offline pytest suite. `just preview` performs a dry-run sync; `just run` syncs and then prints the digest.

## License

MIT — see [LICENSE](LICENSE).

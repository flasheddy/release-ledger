# release-ledger v1 Specification

## 1. Purpose, Scope & Invariants

`release-ledger` is a standalone, deterministic, offline-testable Python 3.13+ CLI that polls curated upstream Atom 1.0 and RSS 2.0 release feeds declared in `tools.toml`, normalizes HTML release notes into clean GitHub-Flavored Markdown, persists deduplicated release history and per-release acknowledgment state in a `STRICT` SQLite 3 WAL database (`out/state.db`), renders actionable release digests enriched with local `chezmoi` configuration paths, and audits bidirectional package coverage against a local `chezmoi` source directory (`reconcile`) in strictly read-only mode.

### Core v1 Invariants

1. **Zero secrets, zero `.env`, zero environment configuration**: v1 requires only unauthenticated public HTTPS feeds. Runtime code never calls `load_dotenv`, never reads environment variables for configuration or proxy/TLS overrides (`httpx.AsyncClient(..., trust_env=False)`), and stores zero credentials.
2. **No DuckDB or external search engine**: All v1 state, filtering, acknowledgment tracking, and operational telemetry live in stdlib `sqlite3` (`out/state.db`, `PRAGMA user_version = 1`, `STRICT` tables).
3. **Strict boundary validation & reuse**: URL syntax, `https://` scheme enforcement, private/loopback host rejection, and host-allowlist checks delegate exclusively to `release_ledger.boundary` (`validate_https_url`, `normalize_host`). Batch exit codes delegate exclusively to `release_ledger.exit_codes.resolve_batch_exit`.
4. **Crash-safe single-boundary persistence**: Network I/O, XML parsing, and HTML-to-Markdown normalization complete in memory before opening a writer transaction. Each non-dry-run `sync` commits all `tools`, `releases`, and `sync_runs` mutations in one `BEGIN IMMEDIATE ... COMMIT` transaction; `BaseException` rolls back, closes handles, and removes newly created partial database files.
5. **Read-only reader & `chezmoi` isolation**: Read-only commands (`digest`, `status`) and external monitors (`source-canary`) open SQLite via URI-escaped `file:<path>?mode=ro` (`uri=True`) without issuing `PRAGMA journal_mode=WAL` or `immutable=1`. `reconcile` inspects only declared package/toolchain text manifests under `--chezmoi-dir` and never touches `.git/`, `private_dot_ssh/`, or opens any `chezmoi` path for writing.
6. **Offline-only test suite**: Every unit, integration, fault-injection, and CLI test runs 100% offline against sanitized XML/RSS fixtures, `httpx.MockTransport`, temporary SQLite databases, and synthetic `chezmoi` trees.

---

## 2. Architecture, Dependencies & Package Layout

### Runtime & Development Stack

- **Python**: `>=3.13` (pinned in `.python-version` and `uv.lock`, public PyPI sources only).
- **Runtime dependencies** (`[project.dependencies]`):
  - `httpx>=0.28.0` — async HTTP/1.1 client with manual redirect control and streamed byte caps.
  - `pydantic>=2.10.0` — strict manifest and report schema validation (`ConfigDict(strict=True, extra="forbid", frozen=True)`).
  - `selectolax>=0.3.28` — `LexborHTMLParser` DOM traversal for deterministic HTML-to-Markdown conversion.
- **Stdlib modules**: `argparse`, `asyncio`, `datetime`, `email.utils`, `fnmatch`, `hashlib`, `html`, `json`, `pathlib`, `re`, `sqlite3`, `tomllib`, `urllib.parse`, `xml.etree.ElementTree`.
- **Static-analysis gates** (enforced by `pyproject.toml` and `just check`):
  - Ruff (`py313`, `line-length = 100`, `max-complexity = 10`, `max-nested-blocks = 4`, `max-positional-args = 3` via `PLR0917`, timezone-aware datetimes via `DTZ`, `pathlib.Path` via `PTH`, no blind catches via `BLE`).
  - `basedpyright` (`typeCheckingMode = "strict"`, `failOnWarnings = true`, `enableTypeIgnoreComments = false`).

### Module Responsibilities (`src/release_ledger/`)

| Module | Responsibility |
| :--- | :--- |
| `__init__.py` | `package_version()` distribution metadata lookup (existing). |
| `__main__.py` | `python -m release_ledger` entrypoint (existing). |
| `boundary.py` | Shared stdlib URL, host-allowlist, atomic-write, and `.env` primitives (existing; retained intact and fully covered by `tests/test_boundary.py`). |
| `exit_codes.py` | Canonical exit constants `{0, 1, 3, 64, 69}` and `resolve_batch_exit` precedence resolver (existing). |
| `config.py` | `tomllib` loader and strict Pydantic v2 models (`SettingsConfig`, `ToolConfig`, `ChezmoiConfig`, `ManifestConfig`) with allowlist, regex, uniqueness, and path-confinement validators. |
| `http.py` | Async `httpx` feed fetcher with redirect hop allowlist checks, global semaphore, per-host monotonic pacing, streamed `max_feed_bytes` cap, conditional validators, and `Retry-After` cap. |
| `feeds.py` | XXE pre-flight rejection, Atom 1.0 & RSS 2.0 `ElementTree` parsers, URL-decoded tag extraction, regex filtering, `selectolax` HTML-to-Markdown normalization, and SHA-256 `content_hash`. |
| `storage.py` | `STRICT` SQLite schema bootstrap (`PRAGMA user_version = 1`), escaped `?mode=ro` reader, single-transaction WAL writer (`sync`, `ack`), and `digest`/`status` queries. |
| `reconcile.py` | Read-only `chezmoi` inventory scanner implementing Hook 00 vs. Hook 10 comment rules, `fnmatchcase` matching, and unclassified/orphaned drift resolution. |
| `render.py` | Deterministic human-readable text formatters and `--json` serializers for all subcommands and post-parse fallback errors. |
| `cli.py` | `_UsageArgumentParser(allow_abbrev=False)` root/subcommand parser, path pre-flight checks, and exit-code dispatch. |

```mermaid
flowchart LR
    TOML["tools.toml"] --> CFG["config.py"]
    CFG --> HTTP["http.py (httpx AsyncClient)"]
    HTTP --> FEEDS["feeds.py (ET + selectolax)"]
    FEEDS --> DB["storage.py (out/state.db WAL)"]
    CFG --> REC["reconcile.py (read-only)"]
    CHEZ["chezmoi tree"] -. "read-only" .-> REC
    DB -. "?mode=ro" .-> QRY["digest / status / source-canary"]
```

---

## 3. Manifest Schema (`tools.toml`) & Validation

### 3.1 Settings, Tool & Chezmoi Models

`config.load_manifest(path: Path) -> ManifestConfig` parses UTF-8 TOML via `tomllib.loads` and validates into frozen Pydantic v2 models with `ConfigDict(strict=True, extra="forbid", frozen=True)`. Because `tomllib` decodes TOML arrays as Python `list` instances, every outer `tuple[...]` field specifies `Field(strict=False)` while preserving strict validation on inner element types (`StrictStr`, `ToolConfig`).

#### `[settings]` (`SettingsConfig`)

| Field | Type | Default | Constraints |
| :--- | :--- | :--- | :--- |
| `output_dir` | `StrictStr` | `"out"` | Non-empty after trim; no NUL bytes. |
| `state_db` | `StrictStr` | `"out/state.db"` | Non-empty; resolved path must reside strictly inside resolved `output_dir` (`state_db_path != output_dir_path` and `state_db_path.is_relative_to(output_dir_path)`). |
| `allowed_hosts` | `tuple[StrictStr, ...]` | required | Non-empty (`Field(strict=False)`); each host normalized via `normalize_host(h, context="settings.allowed_hosts")` (public ASCII/IDNA hostnames only; no duplicates after normalization). |
| `user_agent` | `StrictStr` | required | Non-empty after `.strip()`; no CR/LF/control characters. |
| `timeout_seconds` | `StrictFloat \| StrictInt` | `20.0` | `0.0 < timeout_seconds <= 120.0`; `StrictInt` inputs coerced to `float` via validator. |
| `max_concurrency` | `StrictInt` | `4` | `1 <= max_concurrency <= 16`. |
| `min_interval_seconds` | `StrictFloat \| StrictInt` | `0.5` | `0.0 <= min_interval_seconds <= 60.0` (per-host monotonic pacing); `StrictInt` inputs coerced to `float` via validator. |
| `max_feed_bytes` | `StrictInt` | `4194304` | `1024 <= max_feed_bytes <= 16777216` (4 MiB default accommodates DuckDB's 1.60 MiB Atom feed). |
| `max_redirects` | `StrictInt` | `3` | `0 <= max_redirects <= 10`. |

#### `[[tools]]` (`ToolConfig`)

| Field | Type | Default | Constraints |
| :--- | :--- | :--- | :--- |
| `name` | `StrictStr` | required | Matches `^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$`; globally unique across `[[tools]]`. |
| `tier` | `Literal["core", "secondary"]` | required | Release priority tier for ordering and `--tier` filtering. |
| `enabled` | `StrictBool` | `True` | Controls default inclusion in `sync`. |
| `feed_url` | `StrictStr` | required | Validated via `validate_https_url(feed_url, context=f"tools[{name}].feed_url", allowed_hosts=settings.allowed_hosts)`. |
| `format` | `Literal["atom", "rss"]` | required | Expected XML root dialect (`atom` = Atom 1.0, `rss` = RSS 2.0). |
| `origin` | `Literal["declared", "bootstrap", "transitive", "umbrella"]` | required | Provenance relationship to `chezmoi` manifests. |
| `include_tag_regex` | `StrictStr \| None` | `None` | Optional non-empty Python `re` pattern matched via `re.search` against extracted `tag`. |
| `exclude_tag_regex` | `StrictStr \| None` | `None` | Optional non-empty Python `re` pattern excluding matching `tag` values. |
| `include_title_regex` | `StrictStr \| None` | `None` | Optional non-empty Python `re` pattern matched via `re.search` against extracted `title`. |
| `exclude_title_regex` | `StrictStr \| None` | `None` | Optional non-empty Python `re` pattern excluding matching `title` values. |
| `chezmoi_packages` | `tuple[StrictStr, ...]` | `()` | `Field(default=(), strict=False)`; exact identifiers or `fnmatchcase` globs (no empty/whitespace strings; no duplicates within a tool; disjoint from `[chezmoi].ignore`). |
| `config_paths` | `tuple[StrictStr, ...]` | `()` | `Field(default=(), strict=False)`; non-empty relative POSIX paths inside `chezmoi` shown in `digest` for review context. |

#### `[chezmoi]` (`ChezmoiConfig`)

| Field | Type | Default | Constraints |
| :--- | :--- | :--- | :--- |
| `ignore` | `tuple[StrictStr, ...]` | `()` | `Field(default=(), strict=False)`; exact package identifiers and `fnmatchcase` globs intentionally excluded from release tracking (non-empty, whitespace-free, unique). |

### 3.2 Structural & Boundary Validation Rules

`ManifestConfig` enforces the following cross-field invariants during `validate` and before every subcommand execution (any violation raises a config validation error mapped to `EXIT_SCHEMA_ERROR = 1`):

1. `tools` must contain at least one `ToolConfig`.
2. Every regex field (`include_tag_regex`, `exclude_tag_regex`, `include_title_regex`, `exclude_title_regex`), when non-null, must be non-empty and compile cleanly via `re.compile()`.
3. Origin-to-package alignment:
   - `origin == "declared"` requires `len(chezmoi_packages) >= 1`.
   - `origin in {"transitive", "umbrella"}` requires `len(chezmoi_packages) == 0`.
   - `origin == "bootstrap"` permits optional `chezmoi_packages` (participates in classification when present, never flagged as orphaned when absent from active `chezmoi` lists).
4. `chezmoi_packages` vs. `[chezmoi].ignore` disjointness: no identical pattern string may appear in both `[[tools]].chezmoi_packages` (across any configured tool) and `[chezmoi].ignore` (`set(tool_patterns) & set(chezmoi.ignore)` must be empty).
5. `config_paths` hygiene: each entry must be a non-empty, whitespace-trimmed relative POSIX path (`bool(p)`, `p.strip() == p`, `not p.startswith("/")`, `not p.endswith("/")`, `"\\" not in p`), contain no empty or `"."`/`".."` segments, and must not target `.git` or `private_dot_ssh` (`parts[0] not in {".git", "private_dot_ssh"}`).

### 3.3 Canonical `tools.toml` Registry

> [!NOTE]
> Live feed reconnaissance (`/tmp/recon/results.json`) probed 39 candidate upstream projects, excluded 3 unsuitable/plumbing targets into `[chezmoi].ignore` (`linux-cachyos*`, `hex-bin`, `docker-desktop`), and verified 36 live HTTPS feeds (`cachyos.org` RSS 2.0 + 35 `github.com` Atom feeds). All 36 enabled tools and the complete workstation `[chezmoi].ignore` list are frozen below.

```toml
[settings]
output_dir = "out"
state_db = "out/state.db"
allowed_hosts = ["cachyos.org", "github.com"]
user_agent = "release-ledger/0.1.0 (+https://github.com/anomalyco/release-ledger)"
timeout_seconds = 20.0
max_concurrency = 4
min_interval_seconds = 0.5
max_feed_bytes = 4194304
max_redirects = 3

[chezmoi]
ignore = [
    "*-language-server*",
    "7zip",
    "@astrojs/language-server",
    "accountsservice",
    "alsa-*",
    "amd-ucode",
    "awesome-terminal-fonts",
    "base",
    "base-devel",
    "bat",
    "bats*",
    "bluez*",
    "bpftune-git",
    "btrfs-progs",
    "cachyos-*",
    "cantarell-fonts",
    "cargo-binstall",
    "cargo-update",
    "catppuccin-cursors-mocha",
    "chromium",
    "com.remnote.RemNote",
    "cpupower",
    "cryptsetup",
    "csvlens",
    "delve",
    "device-mapper",
    "diffutils",
    "dmidecode",
    "dmraid",
    "docker",
    "docker-buildx",
    "docker-compose",
    "docker-desktop",
    "dosfstools",
    "duf",
    "dust",
    "e2fsprogs",
    "efibootmgr",
    "efitools",
    "egl-wayland",
    "ethtool",
    "exfatprogs",
    "eza",
    "f2fs-tools",
    "ffmpeg*",
    "firefox",
    "fish-lsp",
    "Font*",
    "fsarchiver",
    "gdb",
    "git",
    "git-filter-repo",
    "github.com/nametake/golangci-lint-langserver",
    "github.com/nao1215/gup",
    "github.com/sqls-server/sqls",
    "glances",
    "gnome-keyring",
    "gobject-introspection",
    "grim",
    "gst-*",
    "gvfs-gphoto2",
    "gvfs-mtp",
    "hdparm",
    "hex-bin",
    "hwdetect",
    "hwinfo",
    "hyperfine",
    "inetutils",
    "intel-ucode",
    "inter-font",
    "iptables",
    "iptables-nft",
    "iwd",
    "jless",
    "just-lsp",
    "keyd",
    "less",
    "lib32-*",
    "libdvdcss",
    "libgsf",
    "libopenraw",
    "libva-*",
    "linux-cachyos*",
    "linux-firmware*",
    "litecli",
    "lldb",
    "logrotate",
    "lsb-release",
    "lsscsi",
    "lvm2",
    "man-db",
    "man-pages",
    "markdown-oxide",
    "mdadm",
    "mesa*",
    "mkinitcpio",
    "modemmanager",
    "mtools",
    "mtpfs",
    "networkmanager*",
    "nfs-utils",
    "noto-fonts*",
    "nss-mdns",
    "nvidia-*",
    "opencl-nvidia",
    "openssh",
    "os-prober",
    "pacman-contrib",
    "pandoc-bin",
    "pavucontrol",
    "perf",
    "perl",
    "pipewire*",
    "playerctl",
    "plocate",
    "poppler-glib",
    "power-profiles-daemon",
    "procs",
    "pv",
    "python",
    "python-debugpy",
    "rebuild-detector",
    "reflector",
    "resvg",
    "rsync",
    "sd",
    "sddm",
    "seahorse",
    "sg3_utils",
    "shellcheck-bin",
    "shfmt",
    "smartmontools",
    "sof-firmware",
    "solaar",
    "sql-formatter",
    "sudo",
    "syncthing",
    "sysfsutils",
    "systemd*",
    "thunderbird",
    "tinyxxd",
    "tldr",
    "tokei",
    "ttf-*",
    "typos-lsp",
    "ufw",
    "ufw-extras",
    "unzip",
    "upower",
    "usb_modeswitch",
    "usbutils",
    "vivid",
    "vscode-langservers-extracted",
    "vulkan-*",
    "wget",
    "wireplumber",
    "wl-clipboard",
    "woff2-font-*",
    "wpa_supplicant",
    "wtype",
    "xdg-*",
    "xf86-video-amdgpu",
    "xfsprogs",
    "xleak",
    "zram-generator",
]

[[tools]]
name = "cachyos"
tier = "core"
enabled = true
feed_url = "https://cachyos.org/rss.xml"
format = "rss"
origin = "umbrella"
include_title_regex = '(?i)\brelease(?:d)?\b'

[[tools]]
name = "cachy-update"
tier = "secondary"
enabled = true
feed_url = "https://github.com/CachyOS/cachy-update/releases.atom"
format = "atom"
origin = "declared"
chezmoi_packages = ["cachy-update"]

[[tools]]
name = "cosmic-epoch"
tier = "core"
enabled = true
feed_url = "https://github.com/pop-os/cosmic-epoch/releases.atom"
format = "atom"
origin = "declared"
chezmoi_packages = ["cosmic-*"]
config_paths = ["dot_config/cosmic"]

[[tools]]
name = "helix"
tier = "core"
enabled = true
feed_url = "https://github.com/helix-editor/helix/releases.atom"
format = "atom"
origin = "declared"
chezmoi_packages = ["helix"]
config_paths = ["dot_config/helix/config.toml", "dot_config/helix/languages.toml"]

[[tools]]
name = "fish"
tier = "core"
enabled = true
feed_url = "https://github.com/fish-shell/fish-shell/releases.atom"
format = "atom"
origin = "transitive"
config_paths = ["dot_config/fish/config.fish"]

[[tools]]
name = "starship"
tier = "secondary"
enabled = true
feed_url = "https://github.com/starship/starship/releases.atom"
format = "atom"
origin = "declared"
chezmoi_packages = ["starship"]
config_paths = ["dot_config/starship.toml"]

[[tools]]
name = "git-delta"
tier = "secondary"
enabled = true
feed_url = "https://github.com/dandavison/delta/releases.atom"
format = "atom"
origin = "declared"
chezmoi_packages = ["git-delta"]
config_paths = ["dot_config/git/config"]

[[tools]]
name = "rumdl"
tier = "secondary"
enabled = true
feed_url = "https://github.com/rvben/rumdl/releases.atom"
format = "atom"
origin = "declared"
include_tag_regex = '^v[0-9]+\.[0-9]+\.[0-9]+$'
exclude_title_regex = '^chore:'
chezmoi_packages = ["rumdl*"]

[[tools]]
name = "taplo"
tier = "secondary"
enabled = true
feed_url = "https://github.com/tamasfe/taplo/releases.atom"
format = "atom"
origin = "declared"
include_tag_regex = '^v?[0-9]+\.[0-9]+\.[0-9]+$'
chezmoi_packages = ["taplo*"]

[[tools]]
name = "typos"
tier = "secondary"
enabled = true
feed_url = "https://github.com/crate-ci/typos/releases.atom"
format = "atom"
origin = "declared"
include_tag_regex = '^v[0-9]+\.[0-9]+\.[0-9]+$'
chezmoi_packages = ["typos"]

[[tools]]
name = "just"
tier = "core"
enabled = true
feed_url = "https://github.com/casey/just/releases.atom"
format = "atom"
origin = "declared"
chezmoi_packages = ["just"]

[[tools]]
name = "chezmoi"
tier = "core"
enabled = true
feed_url = "https://github.com/twpayne/chezmoi/releases.atom"
format = "atom"
origin = "declared"
chezmoi_packages = ["chezmoi"]
config_paths = [".chezmoi.toml.tmpl"]

[[tools]]
name = "opencode"
tier = "core"
enabled = true
feed_url = "https://github.com/anomalyco/opencode/releases.atom"
format = "atom"
origin = "declared"
include_tag_regex = '^v[0-9]+\.[0-9]+\.[0-9]+$'
chezmoi_packages = ["opencode*"]
config_paths = ["dot_config/opencode"]

[[tools]]
name = "uv"
tier = "core"
enabled = true
feed_url = "https://github.com/astral-sh/uv/releases.atom"
format = "atom"
origin = "bootstrap"
chezmoi_packages = ["uv"]

[[tools]]
name = "ruff"
tier = "core"
enabled = true
feed_url = "https://github.com/astral-sh/ruff/releases.atom"
format = "atom"
origin = "declared"
chezmoi_packages = ["ruff"]

[[tools]]
name = "ty"
tier = "core"
enabled = true
feed_url = "https://github.com/astral-sh/ty/releases.atom"
format = "atom"
origin = "declared"
chezmoi_packages = ["ty"]

[[tools]]
name = "basedpyright"
tier = "secondary"
enabled = true
feed_url = "https://github.com/DetachHead/basedpyright/releases.atom"
format = "atom"
origin = "declared"
chezmoi_packages = ["basedpyright"]

[[tools]]
name = "bun"
tier = "core"
enabled = true
feed_url = "https://github.com/oven-sh/bun/releases.atom"
format = "atom"
origin = "bootstrap"
include_tag_regex = '^bun-v[0-9]+\.[0-9]+(?:\.[0-9]+)?$'
chezmoi_packages = ["bun*"]

[[tools]]
name = "rust"
tier = "core"
enabled = true
feed_url = "https://github.com/rust-lang/rust/releases.atom"
format = "atom"
origin = "transitive"

[[tools]]
name = "rustup"
tier = "secondary"
enabled = true
feed_url = "https://github.com/rust-lang/rustup/releases.atom"
format = "atom"
origin = "bootstrap"
chezmoi_packages = ["rustup"]

[[tools]]
name = "go"
tier = "core"
enabled = true
feed_url = "https://github.com/golang/go/releases.atom"
format = "atom"
origin = "declared"
include_tag_regex = '^go[0-9]+\.[0-9]+(?:\.[0-9]+)?$'
chezmoi_packages = ["go"]

[[tools]]
name = "duckdb"
tier = "core"
enabled = true
feed_url = "https://github.com/duckdb/duckdb/releases.atom"
format = "atom"
origin = "declared"
chezmoi_packages = ["duckdb"]

[[tools]]
name = "golangci-lint"
tier = "secondary"
enabled = true
feed_url = "https://github.com/golangci/golangci-lint/releases.atom"
format = "atom"
origin = "declared"
chezmoi_packages = ["golangci-lint"]

[[tools]]
name = "gopls"
tier = "secondary"
enabled = true
feed_url = "https://github.com/golang/tools/releases.atom"
format = "atom"
origin = "declared"
include_tag_regex = '^gopls/v[0-9]+\.[0-9]+\.[0-9]+$'
chezmoi_packages = ["gopls"]

[[tools]]
name = "typescript"
tier = "secondary"
enabled = true
feed_url = "https://github.com/microsoft/TypeScript/releases.atom"
format = "atom"
origin = "declared"
include_tag_regex = '^v[0-9]+\.[0-9]+(?:\.[0-9]+)?$'
chezmoi_packages = ["typescript"]

[[tools]]
name = "lazygit"
tier = "secondary"
enabled = true
feed_url = "https://github.com/jesseduffield/lazygit/releases.atom"
format = "atom"
origin = "declared"
chezmoi_packages = ["lazygit"]
config_paths = ["dot_config/lazygit/config.yml"]

[[tools]]
name = "github-cli"
tier = "secondary"
enabled = true
feed_url = "https://github.com/cli/cli/releases.atom"
format = "atom"
origin = "declared"
chezmoi_packages = ["github-cli"]
config_paths = ["dot_config/gh/config.yml"]

[[tools]]
name = "gitleaks"
tier = "secondary"
enabled = true
feed_url = "https://github.com/gitleaks/gitleaks/releases.atom"
format = "atom"
origin = "declared"
chezmoi_packages = ["gitleaks"]

[[tools]]
name = "ripgrep"
tier = "secondary"
enabled = true
feed_url = "https://github.com/BurntSushi/ripgrep/releases.atom"
format = "atom"
origin = "declared"
include_tag_regex = '^[0-9]+\.[0-9]+\.[0-9]+$'
chezmoi_packages = ["ripgrep"]

[[tools]]
name = "fd"
tier = "secondary"
enabled = true
feed_url = "https://github.com/sharkdp/fd/releases.atom"
format = "atom"
origin = "declared"
chezmoi_packages = ["fd"]

[[tools]]
name = "zoxide"
tier = "secondary"
enabled = true
feed_url = "https://github.com/ajeetdsouza/zoxide/releases.atom"
format = "atom"
origin = "declared"
chezmoi_packages = ["zoxide"]

[[tools]]
name = "xh"
tier = "secondary"
enabled = true
feed_url = "https://github.com/ducaale/xh/releases.atom"
format = "atom"
origin = "declared"
chezmoi_packages = ["xh"]

[[tools]]
name = "btop"
tier = "secondary"
enabled = true
feed_url = "https://github.com/aristocratos/btop/releases.atom"
format = "atom"
origin = "declared"
chezmoi_packages = ["btop"]
config_paths = ["dot_config/btop/btop.conf"]

[[tools]]
name = "clash-verge-rev"
tier = "secondary"
enabled = true
feed_url = "https://github.com/clash-verge-rev/clash-verge-rev/releases.atom"
format = "atom"
origin = "declared"
include_tag_regex = '^v[0-9]+\.[0-9]+\.[0-9]+$'
exclude_tag_regex = '(?i)-(?:rc|alpha|beta)'
chezmoi_packages = ["clash-verge-rev*"]

[[tools]]
name = "dockerfmt"
tier = "secondary"
enabled = true
feed_url = "https://github.com/reteps/dockerfmt/releases.atom"
format = "atom"
origin = "declared"
chezmoi_packages = ["github.com/reteps/dockerfmt*"]

[[tools]]
name = "paru"
tier = "secondary"
enabled = true
feed_url = "https://github.com/Morganamilo/paru/releases.atom"
format = "atom"
origin = "bootstrap"
include_tag_regex = '^v[0-9]+\.[0-9]+\.[0-9]+$'
exclude_tag_regex = '(?i)-(?:rc|alpha|beta|rebuild)'
chezmoi_packages = ["paru*"]
```

---

## 4. HTTP Transport, Feed Parsing & Normalization

### 4.1 Async HTTP Client, Pacing & Conditional Fetching

`http.FeedFetcher` wraps a single shared `httpx.AsyncClient` configured with:

- `follow_redirects=False` and `trust_env=False`.
- `timeout=httpx.Timeout(settings.timeout_seconds)`.
- Request headers: `User-Agent: <settings.user_agent>`, `Accept: application/atom+xml, application/rss+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5`, `Accept-Encoding: gzip, deflate`.

#### Pacing, Redirects, Conditional Headers & Size Caps

1. **Global & per-host pacing**: Each HTTP request acquires the global `asyncio.Semaphore(settings.max_concurrency)` **first**, and only inside that semaphore context acquires the per-normalized-host pacing `asyncio.Lock` tracking `last_started_monotonic: float`. If `now - last_started_monotonic < settings.min_interval_seconds`, the task sleeps the remaining delta and updates `last_started_monotonic` before transmitting.
2. **Status classification & manual redirect validation**:
   - Only `200 OK` (feed body) and conditional `304 Not Modified` (when at least one validator was sent) are valid terminal statuses; only `301`, `302`, `303`, `307`, and `308` trigger redirect handling; only `429` and `503` (attempt 1) trigger `Retry-After` handling.
   - Unexpected `2xx` statuses (e.g., `204`, `206`), unhandled `3xx` statuses (`300`, `305`, `306`, or `304` on an unconditional GET), and all other `4xx`/`5xx` statuses fail closed with `EXIT_UNAVAILABLE = 69`.
   - On `301`, `302`, `303`, `307`, or `308`:
     - Missing or empty `Location` header fails closed with `EXIT_UNAVAILABLE = 69`.
     - Hop count exceeding `settings.max_redirects` (including `max_redirects == 0` on hop 1) fails closed with `EXIT_UNAVAILABLE = 69`.
     - `next_url = urllib.parse.urljoin(current_url, location)` is validated through `validate_https_url(next_url, context=..., allowed_hosts=settings.allowed_hosts)`; `BoundaryError` (scheme downgrade, private IP, unallowlisted host, credentials) fails closed with `EXIT_SCHEMA_ERROR = 1`.
     - Conditional validators (`If-None-Match`, `If-Modified-Since`) are sent only on hop 0 when the stored `tools.feed_url` matches the configured `ToolConfig.feed_url`; cross-URL redirects omit stale validators.
3. **Conditional validators & `304 Not Modified`**:
   - Cached `etag` (including weak `W/"..."` prefixes and surrounding quotes) and `last_modified` values are stored and echoed byte-for-byte via `If-None-Match` and `If-Modified-Since`. Response headers are extracted case-insensitively (`response.headers.get("etag")`, `response.headers.get("last-modified")`).
   - `304 Not Modified` is valid **only** when at least one conditional header was sent on that request; an unexpected `304` on an unconditional GET fails closed with `EXIT_UNAVAILABLE = 69`.
   - On a valid `304`, no body is parsed, `status = "not_modified"`, `last_checked_at` updates, and cached `etag`/`last_modified` are retained unless updated validators are present on the `304` response (RFC 9110 §15.4.5), in which case the new validator(s) overwrite cached values.
4. **Streamed `max_feed_bytes` cap**:
   - If `Content-Length` is an ASCII base-10 integer (`header.isdigit()`) and `int(header) > settings.max_feed_bytes`, abort immediately (`EXIT_UNAVAILABLE = 69`). Non-numeric `Content-Length` headers skip the pre-check in favor of the streamed cap.
   - Stream decompressed chunks via `response.aiter_bytes()`, accumulating `total_bytes`. The moment `total_bytes > settings.max_feed_bytes`, close the stream and fail the item with `EXIT_UNAVAILABLE = 69` (preventing memory exhaustion and gzip bombs before XML parsing).
5. **Fail-closed `Retry-After` cap**:
   - Define `MAX_RETRY_AFTER_SECONDS = 30.0`.
   - On `429` or `503` (attempt 1 only), strip `Retry-After` (`raw = raw_header.strip()`) and parse either as non-negative ASCII base-10 integer seconds (`raw.isascii() and raw.isdigit()` -> `float(raw)`) or as an HTTP-date:
     - For HTTP-date, require an explicit trailing RFC-2822 timezone token on `raw` first (`re.search(r"\s(?:[+-]\d{4}|UT|GMT|UTC|EST|EDT|CST|CDT|MST|MDT|PST|PDT|Z)$", raw, re.IGNORECASE)`), rejecting absence as `EXIT_UNAVAILABLE = 69`, then pass `raw` to `email.utils.parsedate_tz(raw)` (still rejecting `parts is None` or `parts[9] is None` as `69`); construct `datetime(*parts[:6], tzinfo=timezone(timedelta(seconds=parts[9])))` (`-0000`, `+0000`, `GMT`, and `UTC` yield `parts[9] == 0` -> `UTC`; non-zero offsets convert via `.astimezone(UTC)`); compute `delay = max(0.0, (retry_dt - datetime.now(UTC)).total_seconds())`.
     - If `Retry-After` is missing, malformed, negative integer, invalid calendar date (`ValueError`), or `delay > MAX_RETRY_AFTER_SECONDS`, fail immediately (`EXIT_UNAVAILABLE = 69`) without sleeping.
     - Otherwise sleep `delay` once and perform a single retry; any status on the retry other than `200` (or valid conditional `304`) maps to `EXIT_UNAVAILABLE = 69`.
   - Timeouts, TLS errors, and transport exceptions map to `EXIT_UNAVAILABLE = 69`. Per-tool errors are isolated so remaining tools in the batch continue.

### 4.2 XXE Guard, Atom 1.0 & RSS 2.0 Extraction

1. **UTF-8 & XXE pre-flight**:
   - Decode response bytes as `utf-8-sig` (`UnicodeDecodeError` -> `EXIT_SCHEMA_ERROR = 1`).
   - On a scratch copy of `xml_text`, strip `<![CDATA[...]]>` spans (`re.sub(r"<!\[CDATA\[.*?\]\]>", "", xml_text, flags=re.DOTALL)`) and then strip XML comments (`re.sub(r"<!--.*?-->", "", ..., flags=re.DOTALL)`); reject any `<!DOCTYPE` or `<!ENTITY` declaration remaining via `re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", stripped, re.IGNORECASE)` with `EXIT_SCHEMA_ERROR = 1` **before** calling `xml.etree.ElementTree.fromstring`.
   - `ET.ParseError` or a root tag mismatching `tool.format` (`{http://www.w3.org/2005/Atom}feed` for `"atom"`, `rss` with child `<channel>` for `"rss"`) fails closed with `EXIT_SCHEMA_ERROR = 1`.
2. **Atom 1.0 extraction (`format = "atom"`)**:
   - Inspect **every** `{http://www.w3.org/2005/Atom}entry` in document order; never short-circuit on `<updated>` order (DuckDB and GitHub release edits produce out-of-order `<updated>` timestamps).
   - `release_id`: trimmed `<id>` text (empty/missing -> `EXIT_SCHEMA_ERROR = 1`).
   - `url`: `<link>` `href` (preferring `rel="alternate"` or omitted `rel`, and `type="text/html"` when multiple exist), validated via `validate_https_url(href, context=...)` (`BoundaryError`/missing -> `EXIT_SCHEMA_ERROR = 1`).
   - `tag`:
     1. If `urlsplit(url).path` matches `^/[^/]+/[^/]+/releases/tag/(.+)$`, extract `urllib.parse.unquote(group_1).strip("/")` (decodes `gopls%2Fv0.24.0` -> `gopls/v0.24.0`).
     2. Else if `release_id` matches `^tag:github\.com,2008:Repository/[0-9]+/(.+)$`, extract `group_1`.
     3. Else fallback to trimmed `title`, then `release_id`.
   - `title`: trimmed plain text of `<title>` (unescaped if `type="html"`), falling back to `tag`; empty -> `EXIT_SCHEMA_ERROR = 1`.
   - `published_at`: `<published>` if non-empty, else `<updated>`. Parse via `datetime.fromisoformat()`; reject naive (`tzinfo is None`) or invalid strings (`EXIT_SCHEMA_ERROR = 1`); convert via `.astimezone(UTC).replace(microsecond=0)` and format as whole-second `YYYY-MM-DDTHH:MM:SSZ`.
   - Raw body (`<content>` if present, else `<summary>`, else `""`):
     - When `type == "xhtml"`, serialize inner child elements via `(elem.text or "") + "".join(ET.tostring(child, encoding="unicode", method="html") for child in elem)` before passing to HTML→Markdown.
     - When `type == "text"`, HTML-escape (`html.escape(elem.text or "")`) before HTML→Markdown so literal `<...>` tokens are preserved.
     - When `type == "html"` or omitted, pass `elem.text or ""` to HTML→Markdown.
3. **RSS 2.0 extraction (`format = "rss"`)**:
   - Inspect every `./channel/item` in document order.
   - `url`: trimmed `<link>` text, validated via `validate_https_url(link, context=...)` (`BoundaryError`/missing -> `EXIT_SCHEMA_ERROR = 1`).
   - `release_id`: trimmed `<guid>` text if present and non-empty, else validated `url` (if neither exists, fail closed with `EXIT_SCHEMA_ERROR = 1`).
   - `tag`: URL-decoded `/releases/tag/<tag>` segment when present in `url`, else the last non-empty path segment of `url` (`urllib.parse.unquote`), else trimmed `title`.
   - `title`: trimmed `<title>` text, falling back to `tag`; empty -> `EXIT_SCHEMA_ERROR = 1`.
   - `published_at`: strip `<pubDate>` (`raw = pub_date.strip()`), require an explicit trailing RFC-2822 timezone token first (`re.search(r"\s(?:[+-]\d{4}|UT|GMT|UTC|EST|EDT|CST|CDT|MST|MDT|PST|PDT|Z)$", raw, re.IGNORECASE)`), rejecting absence with `EXIT_SCHEMA_ERROR = 1`, then pass `raw` to `email.utils.parsedate_tz(raw)` — still rejecting `parts is None`, `parts[9] is None`, or invalid calendar dates (`ValueError`) with `EXIT_SCHEMA_ERROR = 1`; treat `-0000`, `+0000`, `GMT`, and `UTC` (`parts[9] == 0`) as `UTC`, convert non-zero offsets (`timezone(timedelta(seconds=parts[9]))`) via `.astimezone(UTC).replace(microsecond=0)`, and format as whole-second `YYYY-MM-DDTHH:MM:SSZ`.
   - Raw body: `{http://purl.org/rss/1.0/modules/content/}encoded` text if non-empty, else `<description>` text, else `""`.
4. **Intra-feed deduplication**: Duplicate `release_id` values within the same feed retain only the first occurrence in feed order.

### 4.3 Regex Filtering & HTML-to-Markdown Normalization

1. **Regex evaluation**: After validating required fields on every feed entry, apply filters in order:
   - `include_tag_regex`: keep only if `re.search(pattern, entry.tag)` matches.
   - `exclude_tag_regex`: drop if `re.search(pattern, entry.tag)` matches.
   - `include_title_regex`: keep only if `re.search(pattern, entry.title)` matches.
   - `exclude_title_regex`: drop if `re.search(pattern, entry.title)` matches.
   - **Zero-match contract**: A valid feed with `0` total entries or `0` entries surviving regex filters succeeds with `EXIT_SUCCESS = 0` (`entries_matched = 0`, `new_releases = 0`).
2. **HTML-to-Markdown normalization (`selectolax.lexbor.LexborHTMLParser`)**:
   - Parse raw body fragment with `LexborHTMLParser`, stripping `script`, `style`, `svg`, `iframe`, `object`, `embed`, `noscript`, and `img` nodes cleanly (emitting zero image syntax or alt noise).
   - Block & inline conversion rules:
     - `h1`–`h6` -> ATX `#`–`######` headings; `<hr>` -> `\n\n---\n\n`; `<br>` -> `\n`.
     - `<p>`/`<div>` -> blank-line-separated blocks; `<details>` and `<summary>` -> unwrap cleanly into block content (`<summary>` rendered as a standalone block followed by unwrapped `<details>` children, with zero raw HTML tags).
     - `<ul>`/`<ol>`/`<li>` -> `- ` / `1. ` lists (2-space nested indent); `<blockquote>` -> `> ` lines; `<code>` -> inline backticks; `<pre>` -> fenced code blocks; `<strong>`/`<b>` -> `**...**`; `<em>`/`<i>` -> `*...*`.
     - `<table>` -> GFM pipe table built strictly from **direct-child rows only**: direct child `<tr>` nodes of `<table>` plus direct child `<tr>` nodes of direct child `<thead>`, `<tbody>`, and `<tfoot>` sections (never recursive `tr` queries, so nested tables inside `<td>`/`<th>` collapse inline into single-line cell text rather than corrupting outer rows). Inside cells, collapse newlines to spaces and escape literal `|` as `\|`; pad rows to uniform column count with a `| --- |` separator row after row 0.
     - `<a href>` -> resolve relative targets (root-relative `/...`, bare relative `CHANGELOG.md` / `./...`, and `#fragment`) via `urllib.parse.urljoin(entry.url, href.strip())` and validate via `validate_https_url(resolved_url, context=..., allowed_hosts=None)` (enforcing `https://` and public-host checks without applying the feed host allowlist); emit `[text](resolved_url)` when valid `https://` and `text` is non-empty, else emit plain `text` without link syntax.
     - Plain-text metacharacters -> outside GFM table cells, emit decoded text verbatim **without** backslash-escaping Markdown punctuation (`*`, `_`, `[`, `]`, `#`, `` ` ``, `-`, `\`).
   - Normalize `\r\n`/`\r` to `\n`, strip trailing spaces per line, collapse 3+ consecutive newlines to `\n\n`, and `.strip()` outer whitespace.
   - **Empty & short body allowance**: Empty strings (`body_md == ""`) and terse version/link-only bodies (`rustup` `"1.29.3"`, `cachy-update` `"v4.5.1"`, `gopls` one-liners) are explicitly valid.
   - **Content hash**: `content_hash = hashlib.sha256(body_md.encode("utf-8")).hexdigest()` (64 lowercase hex characters; empty string hashes to `e3b0c442...`).

---

## 5. SQLite State Schema & Transaction Lifecycle

### 5.1 Connection Modes & URI Escaping

1. **Writable path pre-flight** (`sync` without `--dry-run`, `ack`):
   - Validate `output_dir` and `state_db` before creating directories or opening SQLite: `output_dir` must not be an existing regular file (`EXIT_EX_USAGE = 64`), `output_dir.parent` must be an existing directory (`64`), `state_db` must not be an existing directory (`64`), and `ack` requires `state_db` to already exist as a regular file (`EXIT_UNAVAILABLE = 69` if missing).
2. **WAL writer connection**:
   - Open `sqlite3.connect(state_db, isolation_level=None)` inside try/finally cleanup; set `PRAGMA journal_mode = WAL;`, `PRAGMA synchronous = NORMAL;`, `PRAGMA foreign_keys = ON;`, and `PRAGMA busy_timeout = 5000;`.
   - Inspect `PRAGMA user_version;`: if `0` and `SELECT COUNT(*) FROM sqlite_master WHERE type = 'table'` returns `0`, initialize DDL and set `PRAGMA user_version = 1;` inside a transaction; if `!= 1` (or if `0` on a database containing any table), close immediately and fail closed with `EXIT_SCHEMA_ERROR = 1`.
3. **Escaped `?mode=ro` reader** (`digest`, `status`, pre-sync validator cache read, and `source-canary` external inspection):
   - Construct URI via `quoted = urllib.parse.quote(state_db.resolve().as_posix(), safe="/")` and open `sqlite3.connect(f"file:{quoted}?mode=ro", uri=True, isolation_level=None)` (safely escaping `%`, `?`, `#`, and spaces).
   - Issue **only** `PRAGMA query_only = ON;` and `PRAGMA foreign_keys = ON;`. Never issue `PRAGMA journal_mode = WAL` on read-only connections and **never** use `immutable=1`.
   - Verify `PRAGMA user_version == 1` (`!= 1` -> `EXIT_SCHEMA_ERROR = 1`) and confirm required tables (`tools`, `releases`, `sync_runs`) exist. Missing `state_db` file raises an operational error mapped to `EXIT_UNAVAILABLE = 69`.

### 5.2 DDL & Schema Constraints

Every table uses SQLite `STRICT` typing with explicit column order, nullability, foreign keys, and `CHECK` constraints mirrored in `src/release_ledger/storage.py` (`sync_runs` mirrors `doc-corpus` structural conventions so `source-canary` inspects both databases via `?mode=ro`):

```sql
CREATE TABLE IF NOT EXISTS tools (
    name TEXT PRIMARY KEY CHECK (length(name) > 0),
    tier TEXT NOT NULL CHECK (tier IN ('core', 'secondary')),
    format TEXT NOT NULL CHECK (format IN ('atom', 'rss')),
    origin TEXT NOT NULL CHECK (origin IN ('declared', 'bootstrap', 'transitive', 'umbrella')),
    feed_url TEXT NOT NULL CHECK (feed_url LIKE 'https://%'),
    etag TEXT NULL,
    last_modified TEXT NULL,
    last_checked_at TEXT NULL CHECK (
        last_checked_at IS NULL
        OR (length(last_checked_at) = 20 AND last_checked_at LIKE '____-__-__T__:__:__Z')
    ),
    last_synced_at TEXT NULL CHECK (
        last_synced_at IS NULL
        OR (length(last_synced_at) = 20 AND last_synced_at LIKE '____-__-__T__:__:__Z')
    ),
    last_status TEXT NOT NULL CHECK (
        last_status IN ('ok', 'not_modified', 'schema_error', 'unavailable')
    ),
    last_error TEXT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS releases (
    tool TEXT NOT NULL REFERENCES tools(name) ON DELETE CASCADE,
    release_id TEXT NOT NULL CHECK (length(release_id) > 0),
    tag TEXT NOT NULL CHECK (length(tag) > 0),
    title TEXT NOT NULL CHECK (length(title) > 0),
    url TEXT NOT NULL CHECK (url LIKE 'https://%'),
    published_at TEXT NOT NULL CHECK (
        length(published_at) = 20 AND published_at LIKE '____-__-__T__:__:__Z'
    ),
    body_md TEXT NOT NULL,
    content_hash TEXT NOT NULL CHECK (
        length(content_hash) = 64 AND content_hash NOT GLOB '*[^0-9a-f]*'
    ),
    first_seen_at TEXT NOT NULL CHECK (
        length(first_seen_at) = 20 AND first_seen_at LIKE '____-__-__T__:__:__Z'
    ),
    acked_at TEXT NULL CHECK (
        acked_at IS NULL
        OR (length(acked_at) = 20 AND acked_at LIKE '____-__-__T__:__:__Z')
    ),
    PRIMARY KEY (tool, release_id)
) STRICT;

CREATE INDEX IF NOT EXISTS idx_releases_unacked
    ON releases (acked_at, published_at DESC, tool, release_id);

CREATE TABLE IF NOT EXISTS sync_runs (
    run_id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL CHECK (
        length(started_at) = 20 AND started_at LIKE '____-__-__T__:__:__Z'
    ),
    finished_at TEXT NOT NULL CHECK (
        length(finished_at) = 20 AND finished_at LIKE '____-__-__T__:__:__Z'
    ),
    exit_code INTEGER NOT NULL CHECK (exit_code IN (0, 1, 3, 69)),
    tools_requested TEXT NOT NULL,
    tools_checked INTEGER NOT NULL CHECK (tools_checked >= 0),
    tools_succeeded INTEGER NOT NULL CHECK (tools_succeeded >= 0),
    tools_not_modified INTEGER NOT NULL CHECK (tools_not_modified >= 0),
    tools_failed INTEGER NOT NULL CHECK (tools_failed >= 0),
    releases_inserted INTEGER NOT NULL CHECK (releases_inserted >= 0),
    releases_updated INTEGER NOT NULL CHECK (releases_updated >= 0),
    error_summary TEXT NULL
) STRICT;
```

`tools_requested` stores a compact JSON array of explicit `--tool` CLI arguments (e.g. `'["ruff","uv"]'`, or `'[]'` when syncing all enabled tools). These `sync_runs` column names (`tools_requested`, `tools_checked`, `tools_succeeded`, `tools_not_modified`, `tools_failed`, `releases_inserted`, `releases_updated`, `error_summary`) are frozen as authoritative for v1 without adding speculative compatibility views.

### 5.3 Post-I/O Sync Commit & Fault Recovery

1. **Target selection & pre-sync read**:
   - When `--tool` is omitted, select all configured tools with `enabled == True` (if `0` tools are enabled, exit `EXIT_EMPTY_BATCH = 3` before network I/O). When one or more `--tool NAME` flags are passed, deduplicate preserving order and run every named tool **even if `enabled == False` in `tools.toml`**.
   - Runtime timestamps (`started_at`, `finished_at`, `acked_at`) use `datetime.now(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")`.
   - If `state_db` exists, read cached `(name, feed_url, etag, last_modified)` rows via `?mode=ro` and close the reader before starting network requests.
2. **Dry-run boundary**: `sync --dry-run` computes `releases_inserted` and `releases_updated` against existing `releases` rows read via `?mode=ro` (or treats all matched entries as new if `state_db` does not exist yet), emits the report, and never creates `output_dir` or opens a writer connection.
3. **Single post-I/O commit**:
   - Create `output_dir` (`mkdir(parents=True, exist_ok=True)`) and `state_db.parent` (`mkdir(parents=True, exist_ok=True)`), then sweep stale temporary files in `state_db.parent` matching **only** `.{state_db.name}.*.tmp` (leaving any unrelated `*.tmp` files untouched).
   - Record `created_db = not state_db.exists()`.
   - Open writer connection; bootstrap ownership is armed (`owns_new_db = created_db`) only when `user_version == 0` and the database contains zero tables (`sqlite_master`). A `user_version == 0` database containing any table fails closed with `EXIT_SCHEMA_ERROR = 1` and is never unlinked. Initialize the schema on the bootstrap path, then execute `BEGIN IMMEDIATE`:
     - Upsert each checked `tools` row:
       - On `"ok"`: update `etag`, `last_modified`, `last_checked_at = finished_at`, `last_synced_at = finished_at`, `last_status = 'ok'`, `last_error = NULL`.
       - On `"not_modified"`: preserve cached `etag`/`last_modified` unless new headers arrived on `304`, set `last_checked_at = finished_at`, `last_status = 'not_modified'`, `last_error = NULL`.
       - On `"schema_error"` or `"unavailable"`: preserve prior `etag`, `last_modified`, and `last_synced_at`; set `last_checked_at = finished_at`, `last_status`, and `last_error`.
     - Upsert matched `releases` rows for `"ok"` tools:
       - New `(tool, release_id)`: insert with `first_seen_at = finished_at` and `acked_at = finished_at` when `--init-ack` is set, else `acked_at = NULL`. **`--init-ack` stamps only newly inserted rows and never alters `acked_at` on pre-existing `releases` rows** (whether previously `NULL` or acknowledged).
       - Existing `(tool, release_id)`: `ON CONFLICT(tool, release_id) DO UPDATE SET tag = excluded.tag, title = excluded.title, url = excluded.url, published_at = excluded.published_at, body_md = excluded.body_md, content_hash = excluded.content_hash WHERE releases.tag != excluded.tag OR releases.title != excluded.title OR releases.url != excluded.url OR releases.published_at != excluded.published_at OR releases.content_hash != excluded.content_hash`. **`first_seen_at` and `acked_at` are never modified on conflict**, so upstream body/title edits refresh `body_md` and `content_hash` without resetting `acked_at`.
     - Insert one `sync_runs` row recording batch telemetry and resolved `exit_code`.
     - Execute `COMMIT`.
4. **Cleanup on `BaseException`**: Issue `ROLLBACK` (suppressing secondary `sqlite3.Error`), close the SQLite handle in `finally`, and if `owns_new_db` is `True` (a database file this run created and bootstrapped), unlink `state_db`, `state_db-wal`, and `state_db-shm` so no partial database file survives initialization or first-commit failure. A foreign database that appeared during the `created_db` TOCTOU window (or any pre-existing file) is never deleted.

---

## 6. Read-Only `chezmoi` Reconciler

`release-ledger reconcile --chezmoi-dir PATH` audits package alignment between `tools.toml` and a local `chezmoi` source directory without requiring `state.db`.

### Scanned Inventory Files & Comment Semantics

| Relative Path Pattern | Scope | Hook Comment Rule |
| :--- | :--- | :--- |
| `packages/00-*.txt`, `packages/10-*.txt`, `packages/20-*.txt`, `packages/30-*.txt` (sorted lexicographically) | Active | **Hook 00**: strip inline `#` (`line.split("#", 1)[0].strip()`); skip empty. |
| `packages/flatpak.txt` | Active | **Hook 00** (locked): strip inline `#` (`line.split("#", 1)[0].strip()`); skip empty. |
| `archive/pacman-foreign.txt` | Archive | **Hook 00**: strip inline `#` (`line.split("#", 1)[0].strip()`); skip empty. |
| `toolchains/uv.txt`, `toolchains/cargo.txt`, `toolchains/bun.txt`, `toolchains/go.txt` | Active | **Hook 10**: skip **only** lines where column 1 is `#` (`raw_line.startswith("#")`); trim outer whitespace (`raw_line.strip()`); preserve inline or indented `#`; skip empty. |

### Safety & Confinement Rules

1. `--chezmoi-dir` must exist and be a directory (`EXIT_EX_USAGE = 64` otherwise). At least one inventory file from the table above must exist as a regular file (`EXIT_EX_USAGE = 64` if zero inventory files exist, preventing false-clean runs against wrong directories).
2. Every candidate inventory file (and its parent directory) must resolve inside `chezmoi_dir.resolve()` via `Path.is_relative_to`; any symlink escaping `chezmoi_dir` fails closed with `EXIT_SCHEMA_ERROR = 1`.
3. Only the explicit inventory paths above are opened (`mode="r"`, `encoding="utf-8"`). Unreadable inventory files (`OSError`, e.g., permission denied) fail closed with `EXIT_UNAVAILABLE = 69`; invalid UTF-8 (`UnicodeDecodeError`) fails closed with `EXIT_SCHEMA_ERROR = 1`. `.git/`, `private_dot_ssh/`, secret templates, and all other paths under `chezmoi_dir` are never listed, statted, or read, and zero writes occur under `chezmoi_dir`.

### Precedence, Exclusive Counting & Drift Contract

Pattern matching uses `fnmatch.fnmatchcase(entry, pattern)` (exact names without wildcards behave as exact case-sensitive matches; globs such as `"cosmic-*"` or `"github.com/reteps/dockerfmt*"` match deterministically):

- **Tracked-wins precedence & exclusive counting**: Each unique `(source_file, package)` entry across active and archive files is evaluated against `[[tools]].chezmoi_packages` (all configured tools, enabled or disabled) **first**, and against `[chezmoi].ignore` **second**. When an entry matches both a tracked tool pattern and a broader `[chezmoi].ignore` glob, tracked wins and increments `matched_tools` exclusively (never `ignored_entries`), maintaining the exact partition `active_entries + archive_entries == matched_tools + ignored_entries + len(unclassified)`.
- **`unclassified`**: Any `(source_file, package)` entry in an **active or archive** `chezmoi` file matching neither `[[tools]].chezmoi_packages` nor `[chezmoi].ignore`, sorted lexicographically by `(source_file, package)`.
- **`orphaned`**: Any `(tool.name, pattern)` pair on a `[[tools]]` entry with `origin == "declared"` where `pattern` matches zero scanned `chezmoi` entries across **both** active inventory files and `archive/pacman-foreign.txt` (Hook 00 installs AUR packages from the archive file, so an archive-only match satisfies a `"declared"` pattern), sorted by `(tool, pattern)`.
- **Exit code**: `EXIT_SUCCESS = 0` when both `unclassified` and `orphaned` are empty; `EXIT_SCHEMA_ERROR = 1` when either list is non-empty.

---

## 7. CLI Contract, Exit Codes & JSON Schemas

### 7.1 Subcommands, Flags & Exit-Code Precedence

Root invocation: `release-ledger [--manifest PATH] [--json] [--version] [--help] [<subcommand> ...]` (`allow_abbrev=False` on root and all subparsers; `--manifest` defaults to `"tools.toml"` and `--json` is accepted either before or after the subcommand name).

- **`--help` (`-h`), `--version`, and no-argument invocation** (`release-ledger`): **always** emit plain human-readable text to `stdout` and exit `0`, even if `--json` is also present on the command line.
- **`validate`**: validates `--manifest` schema and boundary rules (including `chezmoi_packages` vs. `[chezmoi].ignore` disjointness) without network or SQLite access.
- **`sync [--tool NAME ...] [--dry-run] [--init-ack]`**: when `--tool` is omitted, runs all configured tools with `enabled == True` (exiting `3` `EXIT_EMPTY_BATCH` before network I/O if zero tools are enabled); when `--tool NAME` is given, runs each named tool even if `enabled == False`. Rejects `--dry-run` combined with `--init-ack` (`64`) and unknown `--tool` names (`64`). `--init-ack` stamps `acked_at = finished_at` only on newly inserted rows.
- **`digest [--tool NAME ...] [--tier core|secondary] [--all] [--limit N]`**: queries `state.db` via `?mode=ro` and selects unacknowledged releases (or all releases with `--all`), ordered deterministically by `(tier ASC, published_at DESC, tool ASC, release_id ASC)` (`'core'` precedes `'secondary'`) and capped to `N` when `--limit N` is set. Rejects `--limit < 1` or unknown `--tool` (`64`). Exits `0` even when `0` releases match.
- **`ack [--tool NAME ... | --all] [--release RELEASE_ID]`**: marks matching unacknowledged releases with `acked_at = now_utc`. Requires exactly one of `--all` or `--tool` (`64`); `--release` requires a single `--tool` and forbids `--all` (`64`). `ack --tool` (or `ack --all`) with `0` unread rows exits `0` (`acked_count = 0, acked_at = null`); `ack --tool T --release ID` exits `3` (`EXIT_EMPTY_BATCH`) when `(T, ID)` does not exist in `releases` and exits `0` (`acked_count = 0, acked_at = null`) if `(T, ID)` already has `acked_at IS NOT NULL`.
- **`reconcile --chezmoi-dir PATH`**: runs read-only `chezmoi` drift audit (`0` clean, `1` drift or UTF-8/symlink violation, `64` invalid/empty `--chezmoi-dir`, `69` unreadable inventory file).
- **`status`**: inspects `state.db` via `?mode=ro` alongside `tools.toml`, summarizing the latest `sync_runs` row and reporting all configured tools in manifest order (synthesizing `last_status = "never_synced"` for configured tools not yet present in SQLite `tools`).

#### Canonical Exit Codes (`exit_codes.py`)

Batch precedence follows `resolve_batch_exit`: `64 > 1 > 69 > 3 > 0`.

| Exit Code | Constant | Trigger Conditions |
| :--- | :--- | :--- |
| `0` | `EXIT_SUCCESS` | `--help`/`--version`/no-arg, clean `validate`, successful `sync` (`200`/`304`, including `0` regex matches), `digest`/`status` query, idempotent `ack` (including `0` unread rows), or zero-drift `reconcile`. |
| `1` | `EXIT_SCHEMA_ERROR` | Invalid `tools.toml` (including `chezmoi_packages`/`ignore` overlap), `BoundaryError` on feed/redirect/entry URL, XXE declaration, malformed XML or wrong feed dialect, missing required feed fields, unsupported SQLite `user_version`, symlink escape or invalid UTF-8 in `chezmoi`, or `reconcile` drift. |
| `3` | `EXIT_EMPTY_BATCH` | Default `sync` finds zero enabled tools, or `ack --tool T --release ID` targets a nonexistent `(T, ID)` release row. |
| `64` | `EXIT_EX_USAGE` | Invalid CLI flags/combinations, unknown `--tool`, `--limit < 1`, missing/directory `--manifest`, missing/non-directory/zero-inventory `--chezmoi-dir`, or unwritable `output_dir`/`state_db` path shape. |
| `69` | `EXIT_UNAVAILABLE` | HTTP transport/timeout/unexpected `2xx`/unhandled `3xx`/`4xx`/`5xx`, `Retry-After` or `max_redirects` or `max_feed_bytes` exceeded, missing `Location`, missing `state.db` on `digest`/`ack`/`status`, unreadable `--manifest` or `chezmoi` inventory file (`OSError`), or SQLite/filesystem operational failure. |

### 7.2 Human-Readable Output Contracts

When `--json` is omitted, normal reports write UTF-8 text to `stdout`; pre-parse usage errors and runtime diagnostics write to `stderr`:

- `validate`: `OK: validated <N> tools (<E> enabled) from <manifest>` or bulleted validation errors.
- `sync`: per-tool summary lines (`[ok|304|err] <tool>: +<new> new, ~<updated> updated`) followed by batch totals (`Dry-run:` prefix when `--dry-run`; `No enabled tools to sync.` on exit `3`).
- `digest`: groups returned releases first by `tier` (`Core` then `Secondary`, omitting empty tiers) and within each tier by `tool` (tools ordered by newest matching `published_at DESC, tool ASC`; each tool's releases ordered newest-first `published_at DESC, release_id ASC`), showing tool header + `Config: <comma-joined config_paths>` (when non-empty), `<title> (<tag>)`, `Published: <published_at>`, `URL: <url>`, and `body_md` (or `(no release notes)` when `body_md == ""`), or `No unacknowledged releases.` when empty.
- `ack`: `Acknowledged <N> release(s) at <acked_at>.` when `N > 0`, `Acknowledged 0 release(s).` when `N == 0` (exit `0`), or `Release not found: <tool> <release_id>.` on exit `3`.
- `reconcile`: `OK: <N> chezmoi entries reconciled (0 unclassified, 0 orphaned).` or sections listing `Unclassified:` (`<source_file>: <package>`) and `Orphaned:` (`<tool>: <pattern>`).
- `status`: latest `sync_runs` timestamp/exit summary plus compact per-tool status table across all configured tools (displaying `never_synced` when unpolled).

### 7.3 Frozen `--json` Schemas & Failure-Form Matrix

When `--json` is active (and neither `--help` nor `--version` was requested), `stdout` emits **exactly one** UTF-8 JSON object followed by `\n`. Every structured subcommand report sets `"ok": exit_code == 0`; the **Generic Post-Parse Error** object is emitted **strictly** when a post-parse failure prevents constructing a subcommand report:

| Scenario | Exit Code | Stream | `--json` Output Form |
| :--- | :--- | :--- | :--- |
| `--help`, `--version`, or no arguments | `0` | `stdout` | Plain text (never JSON) |
| Pre-parse `argparse` syntax/flag error (unknown flag, `--dry` abbrev, missing `--chezmoi-dir` arg) | `64` | `stderr` | Plain text usage + error (`stdout` empty) |
| Post-parse CLI/path pre-flight error (`--dry-run --init-ack`, unknown `--tool`, `--limit < 1`, invalid `ack` flags, missing/dir `--manifest`, invalid/empty `--chezmoi-dir`, invalid `output_dir`/`state_db` path) | `64` | `stdout` | `GenericError` (`ok: false, exit_code: 64`) |
| `validate` clean (`0`) or manifest schema/boundary/overlap error (`1`) | `0` / `1` | `stdout` | `ValidateReport` (`ok: true\|false`) |
| `validate` unreadable `--manifest` (`OSError`) | `69` | `stdout` | `GenericError` (`ok: false, exit_code: 69`) |
| Non-`validate` command with invalid `tools.toml` (`1`) or unreadable `tools.toml` (`69`) | `1` / `69` | `stdout` | `GenericError` (`ok: false, exit_code: 1\|69`) |
| `sync` default selection with `0` enabled tools | `3` | `stdout` | `SyncReport` (`ok: false, exit_code: 3, tools_checked: 0, results: []`) |
| `sync` all checked tools `200`/`304` (`0`), or partial/all per-tool feed/HTTP failures (`1` or `69`) | `0` / `1` / `69` | `stdout` | `SyncReport` (`ok: exit_code == 0`) |
| `sync` SQLite `user_version` mismatch (`1`) or SQLite/filesystem operational failure (`69`) | `1` / `69` | `stdout` | `GenericError` (`ok: false, exit_code: 1\|69`) |
| `digest` (`0` or more matching releases) | `0` | `stdout` | `DigestReport` (`ok: true, exit_code: 0`) |
| `ack` (`--all` or `--tool`, including `acked_count == 0`, or already-acked `--release`) | `0` | `stdout` | `AckReport` (`ok: true, exit_code: 0`) |
| `ack --tool T --release ID` where `(T, ID)` does not exist in `releases` | `3` | `stdout` | `AckReport` (`ok: false, exit_code: 3, acked_count: 0, acked_at: null`) |
| `digest` / `ack` / `status` missing `state.db` (`69`), SQLite error (`69`), or `user_version` mismatch (`1`) | `1` / `69` | `stdout` | `GenericError` (`ok: false, exit_code: 1\|69`) |
| `reconcile` clean (`0`) or unclassified/orphaned drift (`1`) | `0` / `1` | `stdout` | `ReconcileReport` (`ok: true\|false, exit_code: 0\|1`) |
| `reconcile` symlink escape / invalid UTF-8 (`1`) or unreadable inventory file (`OSError` -> `69`) | `1` / `69` | `stdout` | `GenericError` (`ok: false, exit_code: 1\|69`) |
| `status` with valid `state.db` | `0` | `stdout` | `StatusReport` (`ok: true, exit_code: 0`) |

#### Generic Post-Parse Error (`GenericError`)

```json
{
  "ok": false,
  "exit_code": 69,
  "error": "state database not found at out/state.db; run 'release-ledger sync' first"
}
```

#### `validate --json` (`ValidateReport`)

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

On `EXIT_SCHEMA_ERROR = 1`, `ok` is `false`, `exit_code` is `1`, `tools_total`/`tools_enabled` are `0`, `allowed_hosts` is `[]`, and `errors` is `list[str]`.

#### `sync --json` (`SyncReport`)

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

`results[*].status` is `"ok" | "not_modified" | "schema_error" | "unavailable"`; `http_status` is `int | null`.

#### `digest --json` (`DigestReport`)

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

`tier` echoes `--tier` (`"core" | "secondary" | null`); `limit` echoes `--limit` (`int | null`); `total_matching` reports total matching rows before `--limit`; `returned_count` equals `len(releases)`.

#### `ack --json` (`AckReport`)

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

`scope` is `"all" | "tool" | "release"`. For `scope == "all"`, `tools` lists sorted distinct tool names whose unacknowledged rows were updated (`[]` when `acked_count == 0`). For `scope in {"tool", "release"}`, `tools` lists sorted requested tool names. When `acked_count == 0`, `acked_at` is `null` (`ok: true, exit_code: 0` when rows were 0 unread or already acked; `ok: false, exit_code: 3` when `--release` row does not exist).

#### `reconcile --json` (`ReconcileReport`)

```json
{
  "ok": true,
  "exit_code": 0,
  "chezmoi_dir": "/path/to/chezmoi",
  "files_scanned": [
    "packages/00-base.txt",
    "toolchains/uv.txt"
  ],
  "active_entries": 42,
  "archive_entries": 3,
  "matched_tools": 30,
  "ignored_entries": 15,
  "unclassified": [],
  "orphaned": []
}
```

`matched_tools` counts scanned `(source_file, package)` entries matched by `[[tools]].chezmoi_packages` (taking precedence over `[chezmoi].ignore` so `active_entries + archive_entries == matched_tools + ignored_entries + len(unclassified)`). When drift exists (`ok: false, exit_code: 1`), `unclassified` contains `{"source_file": str, "package": str}` objects and `orphaned` contains `{"tool": str, "pattern": str}` objects.

#### `status --json` (`StatusReport`)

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

`tools[*].last_status` is `"ok" | "not_modified" | "schema_error" | "unavailable" | "never_synced"` (left-joining `tools.toml` in manifest order against SQLite `tools` so configured tools never synced yet emit `"never_synced"`, `null` timestamps, and `0` counts). `last_sync` is `null` if `sync_runs` contains zero rows.

---

## 8. Offline Test Matrix & Fault Injection

All tests under `tests/` execute offline (`pytest` with `--strict-markers --strict-config`) using `@pytest.mark.parametrize` for validation matrices and trimmed sanitized XML/RSS fixtures under `tests/fixtures/`:

1. **Manifest & boundary validation (`test_config.py`, `test_boundary.py`, `test_exit_codes.py`)**:
   - Assert literal repository `tools.toml` (36 enabled tools) passes `load_manifest` and `release-ledger validate --json`.
   - Parametrize `StrictInt` -> `float` coercion on `timeout_seconds`/`min_interval_seconds`, rejected `allowed_hosts`/`feed_url` inputs (`http://`, embedded credentials, private IPs, single-label hosts, unallowlisted hosts), invalid regexes, duplicate tool names, `state_db` escaping `output_dir`, invalid `origin`/`chezmoi_packages` pairings, exact-string overlap between `chezmoi_packages` and `[chezmoi].ignore` (`1`), and `config_paths` containing `""`, `..`, leading/trailing `/`, `.git`, or `private_dot_ssh`.
   - Retain complete `boundary.py` coverage (including `.env` quoting/placeholder cases) and `resolve_batch_exit` precedence matrices.
2. **HTTP transport & protocol guards (`test_http.py`)**:
   - `httpx.MockTransport` verifying `trust_env is False`, semaphore-before-host-lock ordering, global concurrency cap, per-host monotonic pacing (`monkeypatch` clock/sleep), weak `ETag` (`W/"..."`) + `Last-Modified` case-insensitive round-tripping, valid `304` (including `304` returning updated `ETag`/`Last-Modified` validators) vs. unexpected `304` on unconditional GET (`69`), unexpected `2xx` (`204`/`206` -> `69`) and unhandled `3xx` (`300`/`305`/`306` -> `69`), allowlisted multi-hop redirects vs. `max_redirects = 0` (`69`) vs. unallowlisted/`http://` redirect (`1`) vs. missing `Location`/`max_redirects` overflow (`69`), streamed `max_feed_bytes` abort (`69`) + non-numeric `Content-Length` handling, and both integer and HTTP-date (`parsedate_tz`) `Retry-After` within vs. exceeding `MAX_RETRY_AFTER_SECONDS` or missing timezone (`69`).
3. **XML parsing, monorepo regexes & normalization (`test_feeds.py`)**:
   - Trimmed sanitized fixtures in `tests/fixtures/feeds/` covering:
     - Monorepo/tag-filtered Atom feeds: `opencode` (`vscode-*`, `process-daemon*`), `typos` (`varcon-*`, `typos-dict-*`), `taplo` (`release-*` crate tags vs. CLI tags), `rumdl` (`chore: bump version...`), `bun` (`bun-v*` vs. `consolidation-step-*`), `go` (`go1.27.4` vs. `rc`), `gopls` (URL-encoded `gopls%2Fv0.24.0` vs. root `v0.53.0` and `-pre`), `typescript` (`vscode-typescript%2F*`, `-beta`, `-rc`), `ripgrep` (`ignore-*`, `globset-*`), `clash-verge-rev` (end-anchored tag vs. `-rc`), and `paru` (end-anchored tag vs. `-rc`, `-rebuild`).
     - Out-of-order Atom `<updated>` timestamps (`duckdb` `v1.4.5` between `v1.5.4` and `v1.5.3`) and fractional-second microsecond truncation to whole-second `...Z`.
     - Atom `<content type="xhtml">` inner child serialization (`ET.tostring`) and `<content type="text">` angle-bracket preservation.
     - RSS 2.0 with `<guid>` + RFC 2822 `parsedate_tz` offsets (`GMT`, `-0000`, `+0800`, missing-tz rejection) + title filtering (`cachyos`), a generic synthetic `<guid>`-less RSS 2.0 fixture falling back to `<link>`, and failure when both `<guid>` and `<link>` are missing (`1`).
     - HTML→Markdown edge cases: GFM tables with nested inner `<table>` (verifying direct-child row extraction only), `<hr>` (`\n\n---\n\n`), `<img>` stripping, `<details>`/`<summary>` unwrapping, bare relative `href` resolution via `urljoin(entry_url, href)`, no-escaping of plain-text Markdown metacharacters, and link-only/short/empty bodies (`rustup`, `cachy-update`, `gopls`, empty `<content/>`) with `sha256(body_md) == content_hash`.
     - Zero matched entries after regex filtering returning `0` cleanly vs. XXE (`<!DOCTYPE`, `<!ENTITY` rejected outside CDATA/comments, while permitting `<!DOCTYPE` inside CDATA and `<!-- ... -->` XML comments), malformed XML, or wrong root dialect returning `1`.
4. **SQLite constraints, fault injection & `?mode=ro` safety (`test_storage.py`)**:
   - Assert every `STRICT` column type, `NOT NULL`, foreign key (`ON DELETE CASCADE`), and `CHECK` constraint across `tools`, `releases`, and `sync_runs`, plus end-to-end CLI verification.
   - Verify `--init-ack` on a non-empty database stamps `acked_at` only on newly inserted rows while leaving existing unacked and acked rows unchanged, `--tool` runs a tool with `enabled = false`, startup sweep removes only `.{state_db.name}.*.tmp`, and upstream edits to `body_md`/`title` update `body_md`/`content_hash` without resetting `acked_at`.
   - Fault-injection test monkeypatching the SQLite `COMMIT` step (and initial bootstrap) to raise an exception/error and asserting: rollback executes, zero leaked SQLite handles remain, existing DB state is uncorrupted, and newly created DB + `-wal`/`-shm` files are deleted on first-run failure.
   - Verify `?mode=ro` reader handles paths containing spaces, `?`, `#`, and `%`, never executes `PRAGMA journal_mode=WAL`, and source-level test asserting `immutable=1` and CLI `load_dotenv` calls do not appear in `src/release_ledger/` (outside `boundary.py`).
5. **Read-only `chezmoi` reconciler (`test_reconcile.py`)**:
   - Synthetic `chezmoi` trees testing clean zero-drift (`0`), tracked-wins exclusive counting (`matched_tools` only) when a package matches both a tracked tool and a broader `[chezmoi].ignore` glob, unclassified active/archive entries (`1`), orphaned `"declared"` patterns absent from every scanned file (`1`) while archive-only matches in `archive/pacman-foreign.txt` satisfy `"declared"` patterns, `"bootstrap"`/`"transitive"`/`"umbrella"` non-orphan rules, Hook 00 inline `#` stripping (including `packages/flatpak.txt` inline comments) vs. Hook 10 column-1-only `#` preservation, symlink escape rejection (`1`), unreadable inventory file (`OSError` -> `69`), empty/missing inventory rejection (`64`), and strict non-access to `.git/` and `private_dot_ssh/`.
6. **End-to-end CLI & `--json` contracts (`test_cli.py`)**:
   - Full lifecycle (`no-arg` -> `validate` -> `sync --dry-run` -> `sync --init-ack` -> new release `sync` -> `digest` -> `ack` -> `status` -> `reconcile`) asserting every row of the §7.3 `--json` failure-form matrix (`SyncReport` on partial/all failure and exit `3`, `ReconcileReport` on drift `1`, `AckReport` on `0` unread rows and missing `--release` exit `3`, `StatusReport` `"never_synced"` rows, `DigestReport` `tier`/`limit` + tier-then-tool human grouping, `--help`/`--version` plain text under `--json`, `allow_abbrev=False`, and `GenericError` strictly when no command report exists).

---

## 9. Packaging, Recipes & Container

### 9.1 Dependencies, Justfile Recipes & Read-Only Container

The following deliverables are part of the v1 implementation:

1. **`pyproject.toml` & `uv.lock`**: add `httpx>=0.28.0`, `pydantic>=2.10.0`, and `selectolax>=0.3.28` under `[project.dependencies]`; update `description`; run `uv lock` + `uv sync --frozen`. Keep zero `wb` references across `pyproject.toml`, `justfile`, and `.github/workflows/ci.yml`.
2. **`justfile`**: retain `default`, `check`, `test`, `lock`, `sync`, `fmt`, `lint`, `typecheck`, `secrets`; extend `lint-md` to run `rumdl check` and `rumdl fmt --check` over `README.md data_dictionary.md docs/specs/release-ledger-v1.md`; add `preview` (`uv run --frozen --no-sync release-ledger sync --dry-run`) and `run` (`uv run --frozen --no-sync release-ledger sync` then `uv run --frozen --no-sync release-ledger digest`).
3. **`Dockerfile`**: include `tools.toml` in `/app` with a dedicated `COPY tools.toml ./` after the dependency-only `uv sync --frozen --no-dev --no-install-project` and before `COPY src ./src`, preserving layer caching; keep `ENV PATH="/app/.venv/bin:$PATH"` intact so `ENTRYPOINT ["release-ledger"]` (`CMD ["--help"]`) executes the locked `/app/.venv/bin/release-ledger` console script directly as non-root `appuser`:
   - Stateless commands (`--help`, `--version`, `validate`, and `reconcile` with `-v ~/.local/share/chezmoi:/chezmoi:ro`) run under `docker run --rm --read-only` without writable mounts.
   - Stateful commands (`sync`, `ack`) and WAL `?mode=ro` readers (`digest`, `status`) mount a writable volume at `/app/out` (`-v release-ledger-out:/app/out`) so SQLite WAL can map `-shm` without `immutable=1`.
4. **Public documentation**: update `README.md` (~60–120 lines matching actual `--help`, Quickstart, concrete commands, exit-code table, container usage, and link to `data_dictionary.md`, omitting internal agent/proposal references) and replace `data_dictionary.md` with exact SQLite table/column and `--json` field specifications.

### 9.2 Verification Matrix

| Area | Implementation | Verification |
| :--- | :--- | :--- |
| Manifest & `validate` | `config.py`, `models.py`, 36-tool `tools.toml`, and `validate` CLI. | `test_config.py`, `just check`. |
| HTTP, XML & Markdown | `http.py`, `feeds.py`, and sanitized Atom/RSS fixtures. | `test_http.py`, `test_feeds.py`, `just check`. |
| SQLite state & `sync` | `storage.py` (`STRICT` DDL, `?mode=ro`, `BEGIN IMMEDIATE` commit, fault cleanup), `render.py` (`SyncReport`), and `sync` (`--tool`, `--dry-run`, `--init-ack`). | `test_storage.py`, `just check`. |
| `chezmoi` reconciler | `reconcile.py`, `render.py` (`ReconcileReport`), `reconcile --chezmoi-dir`, and synthetic fixture trees. | `test_reconcile.py`, `just check`. |
| `digest`, `ack`, `status` & docs | `render.py` (`DigestReport`, `AckReport`, `StatusReport`), CLI wiring, `README.md`, `data_dictionary.md`, `justfile`, and `Dockerfile`. | `test_cli.py`, full `just check`, `just lint-md`. |

---

## 10. Locked Design Rulings

1. **Canonical 36-tool registry & `[chezmoi].ignore` inventory**: `tools.toml` is frozen at **36 enabled tools** (`cachyos` RSS 2.0 + 35 GitHub Atom feeds), paired with the full 165-entry `[chezmoi].ignore` list in §3.3 covering OS/desktop plumbing, fonts, codecs, drivers, CLI utilities, debuggers, language servers, and Flatpaks. Identical pattern strings across `[[tools]].chezmoi_packages` and `[chezmoi].ignore` fail `validate` (`1`), while overlapping glob matches give tracked tools exclusive precedence (`matched_tools` only).
2. **`packages/flatpak.txt` Hook 00 comment semantics**: `packages/flatpak.txt` is locked under **Hook 00** (`inline #` stripping + whitespace trim), with Hook 10 (column-1 `#` stripping only) reserved exclusively for `toolchains/{uv,cargo,bun,go}.txt`.
3. **Authoritative `sync_runs` schema**: The `sync_runs` column names in §5.2 (`tools_requested`, `tools_checked`, `tools_succeeded`, `tools_not_modified`, `tools_failed`, `releases_inserted`, `releases_updated`, `error_summary`) are frozen as authoritative for v1 and `source-canary` `?mode=ro` inspection, with zero speculative SQLite compatibility views.

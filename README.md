# Zotero → NotebookLM PDF sync

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-red.svg)](https://github.com/the-shop/mitnc/blob/main/LICENSE)

Incrementally mirror PDF attachments from one or more Zotero collections into
NotebookLM notebooks. Managed sources are titled with a marker such as
`[Zotero:COLLECTIONKEY:ATTACHMENTKEY]`. The tool adds new PDFs, skips
byte-identical PDFs, and replaces revised or failed PDFs. It never deletes a
source you added manually, and never deletes a managed source just because the
Zotero attachment disappeared.

`sync` without `--apply` is a dry-run: it prints the plan and does not change
NotebookLM sources or on-disk state.

## Install

```bash
uv tool install git+https://github.com/yulong-ge/zotero-notebooklm-sync
```

That puts `zotero-notebooklm-sync` on your `PATH`. You also need:

- Python 3.11+ and [`uv`](https://docs.astral.sh/uv/)
- A local Zotero instance exposing its HTTP API (default `127.0.0.1:23119`)
- An authenticated [`notebooklm`](https://github.com/teng-lin/notebooklm-py) CLI:

```bash
uv tool install notebooklm-py
notebooklm login
```

## Quick start

```bash
zotero-notebooklm-sync init
zotero-notebooklm-sync register my-topic \
  --collection 'Research/Example Collection' \
  --notebook 'My Notebook'
zotero-notebooklm-sync targets
zotero-notebooklm-sync sync
zotero-notebooklm-sync sync --apply
```

`init` writes the example registry to
`~/.config/zotero-notebooklm-sync/targets.json`. `register` resolves the
collection and notebook against the live applications and refuses ambiguous
names. Pass `--config` to use a different registry.

```bash
zotero-notebooklm-sync --config ./my-targets.json targets
zotero-notebooklm-sync sync --verify-only --json
```

`--apply` and `--verify-only` cannot be combined.

## State

Per-mapping state stores attachment keys, NotebookLM source IDs, and SHA-256
values under `~/.local/state/zotero-notebooklm-sync/` with mode `0600`. The
NotebookLM browser session stays in `~/.notebooklm/`.

The implementation uses the community-maintained `notebooklm-py` client against
NotebookLM's undocumented web interface. If Google changes that interface,
update that CLI with `uv tool upgrade notebooklm-py`.

## Development

```bash
git clone https://github.com/yulong-ge/zotero-notebooklm-sync
cd zotero-notebooklm-sync
uv sync
uv run pytest
make install-local
```

## License

[MITNC-1.0](LICENSE) (`LicenseRef-MITNC-1.0`) — MIT + NO CLAUDE License.

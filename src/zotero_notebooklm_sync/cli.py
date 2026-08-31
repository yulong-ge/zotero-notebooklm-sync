#!/usr/bin/env python3
"""Incrementally mirror PDF attachments from one Zotero collection to NotebookLM.

The script uses a stable marker in each source title, so it can distinguish its
own sources from ones the user added manually.  It intentionally never prunes
manual NotebookLM sources and never prunes a managed source just because its
Zotero attachment was removed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.parse import quote, unquote, urlencode, urlparse
from urllib.request import Request, urlopen


PAGE_SIZE = 100
MARKER = re.compile(r"\s*\[Zotero:([A-Z0-9]+):([A-Z0-9]+)\]$")
TARGET_NAME = re.compile(r"[a-z0-9][a-z0-9-]*$")
EXAMPLE_CONFIG = Path(__file__).resolve().parent / "targets.example.json"


class SyncError(RuntimeError):
    """A problem that should stop the current sync without hiding evidence."""


@dataclass(frozen=True)
class Attachment:
    key: str
    parent_key: str | None
    parent_title: str
    filename: str
    path: Path
    sha256: str
    size: int

    def source_title(self, collection_key: str) -> str:
        title = self.parent_title or Path(self.filename).stem or self.key
        marker = f"[Zotero:{collection_key}:{self.key}]"
        return f"{title[:300]} {marker}"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="zotero-notebooklm-sync", description=__doc__)
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="JSON mapping registry (default: ~/.config/zotero-notebooklm-sync/targets.json, "
        "else the bundled example)",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    init = commands.add_parser("init", help="write the example mapping registry to the user config path")
    init.add_argument("--force", action="store_true", help="overwrite an existing user config")
    init.add_argument("--json", action="store_true", help="emit a machine-readable result")

    sync = commands.add_parser(
        "sync",
        help="plan or apply one or more registered mappings; without --apply this is a dry-run",
    )
    sync.add_argument("targets", nargs="*", help="registered mapping names; default: all")
    operation = sync.add_mutually_exclusive_group()
    operation.add_argument("--apply", action="store_true", help="perform the planned changes")
    operation.add_argument(
        "--verify-only",
        action="store_true",
        help="fail unless every Zotero PDF has a ready managed NotebookLM source",
    )
    sync.add_argument("--json", action="store_true", help="emit a machine-readable result")

    targets = commands.add_parser("targets", help="list registered mappings")
    targets.add_argument("--json", action="store_true", help="emit a machine-readable result")

    register = commands.add_parser("register", help="register a Zotero collection and NotebookLM notebook")
    register.add_argument("name", help="short lowercase mapping name, for example example-collection")
    register.add_argument("--collection", required=True, help="exact Zotero collection path, display name, or key")
    register.add_argument("--notebook", required=True, help="exact NotebookLM title or notebook ID")
    register.add_argument("--json", action="store_true", help="emit a machine-readable result")
    return parser.parse_args(argv)


def user_config_path() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "zotero-notebooklm-sync" / "targets.json"


def default_registry_path() -> Path:
    user_path = user_config_path()
    if user_path.is_file():
        return user_path
    return EXAMPLE_CONFIG


def resolve_registry_path(path: Path | None, *, command: str) -> Path:
    resolved = (path or default_registry_path()).expanduser().resolve()
    if command == "register" and resolved == EXAMPLE_CONFIG.resolve():
        raise SyncError(
            "Refusing to modify the example mapping registry. "
            "Run `zotero-notebooklm-sync init`, then retry."
        )
    return resolved


def init_user_config(*, force: bool = False) -> Path:
    dest = user_config_path()
    if dest.exists() and not force:
        raise SyncError(f"Mapping registry already exists: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(EXAMPLE_CONFIG, dest)
    return dest


def load_registry(path: Path) -> dict[str, Any]:
    try:
        registry = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise SyncError(f"Mapping registry does not exist: {path}") from exc
    except json.JSONDecodeError as exc:
        raise SyncError(f"Mapping registry is invalid JSON: {path}") from exc
    if not isinstance(registry, dict):
        raise SyncError(f"Mapping registry must be a JSON object: {path}")
    if registry.get("schema_version") != 1:
        raise SyncError(f"Unsupported mapping registry format: {path}")
    zotero = registry.get("zotero")
    defaults = registry.get("defaults")
    targets = registry.get("targets")
    if not isinstance(zotero, dict) or not isinstance(zotero.get("api_base"), str) or not zotero["api_base"]:
        raise SyncError("Mapping registry is missing zotero.api_base")
    if not isinstance(defaults, dict) or not isinstance(targets, list):
        raise SyncError("Mapping registry is missing defaults or targets")
    names: set[str] = set()
    required = ("name", "collection_key", "collection_path", "notebook_id", "notebook_title")
    for target in targets:
        if not isinstance(target, dict) or any(not isinstance(target.get(field), str) or not target.get(field) for field in required):
            raise SyncError("Every mapping must contain name, collection and notebook identifiers")
        name = str(target["name"])
        if not TARGET_NAME.fullmatch(name):
            raise SyncError(f"Invalid mapping name: {name!r}")
        if name in names:
            raise SyncError(f"Mapping registry has duplicate name: {name}")
        names.add(name)
    return registry


def write_registry(path: Path, registry: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(registry, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


def state_path_for_target(name: str) -> Path:
    return Path("~/.local/state/zotero-notebooklm-sync").expanduser() / f"{name}.json"


def normalized_target(registry: dict[str, Any], target: dict[str, Any]) -> dict[str, Any]:
    defaults = registry["defaults"]
    timeout = int(target.get("source_wait_timeout_seconds", defaults.get("source_wait_timeout_seconds", 600)))
    limit_hint = int(target.get("source_limit_hint", defaults.get("source_limit_hint", 300)))
    if timeout <= 0 or limit_hint < 0:
        raise SyncError(f"Invalid numeric settings for mapping {target['name']}")
    return {
        "name": target["name"],
        "zotero": {
            "api_base": registry["zotero"]["api_base"],
            "collection_key": target["collection_key"],
            "collection_path": target["collection_path"],
        },
        "notebooklm": {
            "notebook_id": target["notebook_id"],
            "notebook_title": target["notebook_title"],
            "source_wait_timeout_seconds": timeout,
            "source_limit_hint": limit_hint,
        },
        "state": {"file": str(state_path_for_target(str(target["name"])))},
        "sync": {"prune_removed": False},
    }


def select_targets(registry: dict[str, Any], names: list[str]) -> list[dict[str, Any]]:
    by_name = {str(target["name"]): target for target in registry["targets"]}
    if not names:
        return list(registry["targets"])
    unknown = [name for name in names if name not in by_name]
    if unknown:
        raise SyncError(f"Unknown mapping(s): {', '.join(unknown)}")
    if len(set(names)) != len(names):
        raise SyncError("A mapping was selected more than once")
    return [by_name[name] for name in names]


def read_json(url: str, timeout: int = 30) -> tuple[Any, dict[str, str]]:
    request = Request(url, headers={"Accept": "application/json"})
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
            return payload, {key.lower(): value for key, value in response.headers.items()}
    except URLError as exc:
        raise SyncError(f"Zotero API request failed: {url}: {exc}") from exc
    except TimeoutError as exc:
        raise SyncError(f"Zotero API request timed out: {url}") from exc
    except json.JSONDecodeError as exc:
        raise SyncError(f"Zotero API returned invalid JSON: {url}") from exc
    except OSError as exc:
        raise SyncError(f"Zotero API request failed: {url}: {exc}") from exc


def list_collection_items(api_base: str, collection_key: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    start = 0
    total: int | None = None
    while total is None or start < total:
        query = urlencode({"format": "json", "include": "data", "limit": PAGE_SIZE, "start": start})
        payload, headers = read_json(f"{api_base}/collections/{quote(collection_key)}/items?{query}")
        if not isinstance(payload, list):
            raise SyncError("Zotero collection endpoint returned a non-list response")
        items.extend(payload)
        try:
            total = int(headers.get("total-results", len(payload)))
        except ValueError as exc:
            raise SyncError("Zotero collection endpoint returned an invalid Total-Results header") from exc
        if not payload and start < total:
            raise SyncError("Zotero collection pagination stopped before Total-Results")
        start += len(payload)
    return items


def list_zotero_collections(api_base: str) -> list[dict[str, str]]:
    raw_collections: list[dict[str, Any]] = []
    start = 0
    total: int | None = None
    while total is None or start < total:
        query = urlencode({"format": "json", "include": "data", "limit": PAGE_SIZE, "start": start})
        payload, headers = read_json(f"{api_base}/collections?{query}")
        if not isinstance(payload, list):
            raise SyncError("Zotero collections endpoint returned a non-list response")
        raw_collections.extend(payload)
        try:
            total = int(headers.get("total-results", len(payload)))
        except ValueError as exc:
            raise SyncError("Zotero collections endpoint returned an invalid Total-Results header") from exc
        if not payload and start < total:
            raise SyncError("Zotero collection pagination stopped before Total-Results")
        start += len(payload)

    collection_data: dict[str, tuple[str, str | None]] = {}
    for collection in raw_collections:
        data = collection.get("data", {})
        if not isinstance(data, dict):
            raise SyncError("Zotero collections endpoint returned an item without a data object")
        key = str(collection.get("key") or data.get("key") or "")
        name = str(data.get("name") or "")
        parent = data.get("parentCollection")
        parent_key = str(parent) if isinstance(parent, str) and parent else None
        if key and name:
            collection_data[key] = (name, parent_key)

    def full_path(key: str, visiting: set[str] | None = None) -> str:
        name, parent = collection_data[key]
        visiting = set() if visiting is None else visiting
        if key in visiting:
            raise SyncError(f"Zotero collection hierarchy contains a cycle at {key}")
        if not parent:
            return name
        if parent not in collection_data:
            raise SyncError(f"Zotero collection {key} references missing parent {parent}")
        return f"{full_path(parent, visiting | {key})}/{name}"

    return [
        {"key": key, "name": name, "path": full_path(key)}
        for key, (name, _parent) in sorted(collection_data.items())
    ]


def resolve_zotero_collection(api_base: str, requested: str) -> dict[str, str]:
    collections = list_zotero_collections(api_base)
    exact_key = [collection for collection in collections if collection["key"] == requested]
    exact_path = [collection for collection in collections if collection["path"] == requested]
    exact_name = [collection for collection in collections if collection["name"] == requested]
    candidates = exact_key or exact_path or exact_name
    if not candidates:
        raise SyncError(f"No Zotero collection matches {requested!r}")
    if len(candidates) > 1:
        choices = ", ".join(f"{item['path']} ({item['key']})" for item in candidates)
        raise SyncError(f"Zotero collection {requested!r} is ambiguous; use an exact path or key: {choices}")
    return candidates[0]


def item_title(api_base: str, item_key: str) -> str:
    payload, _ = read_json(f"{api_base}/items/{quote(item_key)}?format=json&include=data")
    if not isinstance(payload, dict):
        raise SyncError(f"Zotero item {item_key} returned a non-object response")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise SyncError(f"Zotero item {item_key} is missing a data object")
    return str(data.get("title") or "")


def attachment_file_url(api_base: str, attachment_key: str) -> str:
    request = Request(f"{api_base}/items/{quote(attachment_key)}/file/view/url", headers={"Accept": "application/json"})
    try:
        with urlopen(request, timeout=30) as response:
            # Zotero's local endpoint returns a bare file:// URL, unlike its
            # collection/item endpoints which return JSON.
            return response.read().decode("utf-8").strip()
    except URLError as exc:
        raise SyncError(f"Could not resolve Zotero file for {attachment_key}: {exc}") from exc
    except TimeoutError as exc:
        raise SyncError(f"Could not resolve Zotero file for {attachment_key}: {exc}") from exc
    except OSError as exc:
        raise SyncError(f"Could not resolve Zotero file for {attachment_key}: {exc}") from exc


def file_path_from_url(file_url: str) -> Path:
    parsed = urlparse(file_url)
    if parsed.scheme != "file":
        raise SyncError(f"Zotero did not return a local file URL: {file_url!r}")
    path = Path(unquote(parsed.path))
    if not path.is_file():
        raise SyncError(f"Zotero attachment file is unavailable: {path}")
    return path.resolve()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def collect_attachments(config: dict[str, Any]) -> list[Attachment]:
    zotero = config["zotero"]
    api_base = str(zotero["api_base"]).rstrip("/")
    raw_items = list_collection_items(api_base, str(zotero["collection_key"]))
    titles = {
        str(item.get("key")): str(item.get("data", {}).get("title") or "")
        for item in raw_items
        if isinstance(item.get("data"), dict) and item.get("data", {}).get("itemType") != "attachment"
    }
    attachments: list[Attachment] = []
    for item in raw_items:
        data = item.get("data", {})
        if not isinstance(data, dict):
            raise SyncError("Zotero collection item is missing a data object")
        if data.get("itemType") != "attachment" or data.get("contentType") != "application/pdf":
            continue
        key = str(item.get("key") or data.get("key") or "")
        if not key:
            raise SyncError("Zotero PDF attachment is missing a key")
        parent_key = data.get("parentItem")
        parent_key = str(parent_key) if parent_key else None
        parent_title = titles.get(parent_key or "", "")
        if parent_key and not parent_title:
            parent_title = item_title(api_base, parent_key)
        filename = str(data.get("filename") or f"{key}.pdf")
        path = file_path_from_url(attachment_file_url(api_base, key))
        attachments.append(
            Attachment(
                key=key,
                parent_key=parent_key,
                parent_title=parent_title,
                filename=filename,
                path=path,
                sha256=sha256_file(path),
                size=path.stat().st_size,
            )
        )
    return sorted(attachments, key=lambda attachment: attachment.key)


def run_notebooklm(args: list[str]) -> dict[str, Any]:
    completed = subprocess.run(
        ["notebooklm", *args, "--json"],
        check=False,
        capture_output=True,
        text=True,
    )
    stdout = completed.stdout.strip()
    if completed.returncode != 0:
        detail = stdout or completed.stderr.strip() or f"exit code {completed.returncode}"
        raise SyncError(f"NotebookLM command failed ({' '.join(args)}): {detail}")
    try:
        return json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise SyncError(f"NotebookLM did not return JSON for {' '.join(args)}: {stdout}") from exc


def resolve_notebooklm_notebook(requested: str) -> dict[str, str]:
    response = run_notebooklm(["list"])
    notebooks = response.get("notebooks")
    if not isinstance(notebooks, list):
        raise SyncError("NotebookLM list response has no notebooks list")
    exact_id = [notebook for notebook in notebooks if str(notebook.get("id") or "") == requested]
    exact_title = [notebook for notebook in notebooks if str(notebook.get("title") or "") == requested]
    candidates = exact_id or exact_title
    if not candidates:
        raise SyncError(f"No NotebookLM notebook matches {requested!r}")
    if len(candidates) > 1:
        choices = ", ".join(f"{item.get('title')} ({item.get('id')})" for item in candidates)
        raise SyncError(f"NotebookLM notebook {requested!r} is ambiguous; use an ID: {choices}")
    notebook = candidates[0]
    notebook_id = str(notebook.get("id") or "")
    title = str(notebook.get("title") or "")
    if not notebook_id or not title:
        raise SyncError("NotebookLM list returned a notebook without id or title")
    return {"id": notebook_id, "title": title}


def list_sources(notebook_id: str) -> list[dict[str, Any]]:
    response = run_notebooklm(["source", "list", "-n", notebook_id])
    sources = response.get("sources")
    if not isinstance(sources, list):
        raise SyncError("NotebookLM source list response has no sources list")
    return sources


def source_markers(sources: list[dict[str, Any]], collection_key: str) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for source in sources:
        match = MARKER.search(str(source.get("title") or ""))
        if match and match.group(1) == collection_key:
            attachment_key = match.group(2)
            if attachment_key in result:
                raise SyncError(f"Multiple managed sources claim Zotero attachment {attachment_key}")
            result[attachment_key] = source
    return result


def normalized(value: str) -> str:
    value = unicodedata.normalize("NFKD", value).casefold()
    return "".join(character for character in value if character.isalnum())


def exact_legacy_source(attachment: Attachment, sources: list[dict[str, Any]]) -> dict[str, Any] | None:
    candidates = {
        normalized(attachment.filename),
        normalized(Path(attachment.filename).stem),
        normalized(attachment.parent_title),
    }
    candidates.discard("")
    matching = []
    for source in sources:
        source_title = normalized(str(source.get("title") or ""))
        if source_title in candidates:
            matching.append(source)
            continue
        # NotebookLM can shorten long PDF titles in its source list.  A long,
        # unambiguous filename prefix is still a safe legacy adoption signal.
        if len(source_title) >= 24 and any(candidate.startswith(source_title) for candidate in candidates):
            matching.append(source)
    return matching[0] if len(matching) == 1 else None


def wait_for_source_ready(source_id: str, notebook_id: str, timeout_seconds: int) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        response = run_notebooklm(["source", "get", source_id, "-n", notebook_id])
        source = response.get("source")
        if not source:
            time.sleep(3)
            continue
        status = source.get("status")
        if status == "ready":
            return
        if status == "error":
            raise SyncError(f"NotebookLM rejected source {source_id}")
        time.sleep(3)
    raise SyncError(f"NotebookLM did not finish source {source_id} within {timeout_seconds} seconds")


def add_pdf_source(
    attachment: Attachment, notebook_id: str, collection_key: str, *, force_ascii_name: bool = False
) -> dict[str, Any]:
    def add(path: Path) -> dict[str, Any]:
        return run_notebooklm(["source", "add", str(path), "--type", "file", "-n", notebook_id])

    def add_with_ascii_name() -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="zotero-notebooklm-") as temporary_directory:
            staged_path = Path(temporary_directory) / f"Zotero-{collection_key}-{attachment.key}.pdf"
            shutil.copyfile(attachment.path, staged_path)
            return add(staged_path)

    if force_ascii_name:
        return add_with_ascii_name()
    try:
        return add(attachment.path)
    except SyncError as original_error:
        # A few otherwise valid Zotero PDFs are rejected during registration
        # when their original Unicode filename is used.  Keep the bytes intact
        # and retry once with a short, ASCII-only staging name.
        if "invalid argument" not in str(original_error).casefold():
            raise
        return add_with_ascii_name()


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"schema_version": 1, "attachments": {}}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SyncError(f"State file is invalid JSON: {path}") from exc
    if state.get("schema_version") != 1 or not isinstance(state.get("attachments"), dict):
        raise SyncError(f"Unsupported state file format: {path}")
    return state


def write_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        json.dump(state, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
        temporary = Path(handle.name)
    temporary.chmod(0o600)
    temporary.replace(path)


def make_plan(
    attachments: list[Attachment],
    sources: list[dict[str, Any]],
    state: dict[str, Any],
    collection_key: str,
) -> list[dict[str, Any]]:
    managed = source_markers(sources, collection_key)
    source_by_id = {str(source.get("id")): source for source in sources}
    claimed_legacy_ids: set[str] = set()
    plan: list[dict[str, Any]] = []
    for attachment in attachments:
        stored = state["attachments"].get(attachment.key)
        managed_source = managed.get(attachment.key)
        if managed_source:
            source_id = str(managed_source["id"])
            if managed_source.get("status") != "ready":
                plan.append({"action": "replace", "attachment": attachment, "source_id": source_id})
            elif stored and stored.get("sha256") == attachment.sha256:
                plan.append({"action": "skip", "attachment": attachment, "source_id": source_id})
            elif stored:
                plan.append({"action": "replace", "attachment": attachment, "source_id": source_id})
            else:
                plan.append({"action": "record", "attachment": attachment, "source_id": source_id})
            continue

        if stored and str(stored.get("source_id")) in source_by_id:
            plan.append({"action": "replace", "attachment": attachment, "source_id": str(stored["source_id"])})
            continue

        legacy = exact_legacy_source(
            attachment,
            [source for source in sources if str(source.get("id")) not in claimed_legacy_ids],
        )
        if legacy:
            claimed_legacy_ids.add(str(legacy["id"]))
            plan.append({"action": "adopt", "attachment": attachment, "source_id": str(legacy["id"])})
        else:
            plan.append({"action": "add", "attachment": attachment})
    return plan


def action_summary(plan: list[dict[str, Any]]) -> dict[str, int]:
    summary: dict[str, int] = {}
    for step in plan:
        action = str(step["action"])
        summary[action] = summary.get(action, 0) + 1
    return summary


def verify_attachments_ready(
    attachments: list[Attachment],
    sources: list[dict[str, Any]],
    collection_key: str,
) -> bool:
    """True iff every PDF already has a ready managed NotebookLM source."""
    managed = source_markers(sources, collection_key)
    return all(
        attachment.key in managed and managed[attachment.key].get("status") == "ready"
        for attachment in attachments
    )


def apply_plan(
    plan: list[dict[str, Any]], config: dict[str, Any], state: dict[str, Any], state_path: Path
) -> list[dict[str, Any]]:
    notebook = config["notebooklm"]
    collection_key = str(config["zotero"]["collection_key"])
    notebook_id = str(notebook["notebook_id"])
    timeout = str(notebook["source_wait_timeout_seconds"])
    results: list[dict[str, Any]] = []
    for index, step in enumerate(plan, start=1):
        attachment: Attachment = step["attachment"]
        action = step["action"]
        source_id = step.get("source_id")
        print(f"[{index}/{len(plan)}] {action} {attachment.key}", file=sys.stderr, flush=True)
        if action == "skip":
            results.append({"action": action, "attachment_key": attachment.key, "source_id": source_id})
            continue
        if action == "record":
            state["attachments"][attachment.key] = {
                "sha256": attachment.sha256,
                "size": attachment.size,
                "source_id": source_id,
                "source_title": attachment.source_title(collection_key),
                "updated_at": int(time.time()),
            }
            write_state(state_path, state)
            results.append({"action": action, "attachment_key": attachment.key, "source_id": source_id})
            continue
        if action == "adopt":
            run_notebooklm(["source", "rename", str(source_id), attachment.source_title(collection_key), "-n", notebook_id])
            state["attachments"][attachment.key] = {
                "sha256": attachment.sha256,
                "size": attachment.size,
                "source_id": source_id,
                "source_title": attachment.source_title(collection_key),
                "updated_at": int(time.time()),
            }
            write_state(state_path, state)
            results.append({"action": action, "attachment_key": attachment.key, "source_id": source_id})
            continue
        if action == "replace":
            # This source is either marked or recorded in our state, never an arbitrary user source.
            run_notebooklm(["source", "delete", str(source_id), "-n", notebook_id, "--yes"])
        if action not in {"add", "replace"}:
            raise SyncError(f"Unknown sync action: {action}")
        created = add_pdf_source(attachment, notebook_id, collection_key)
        created_source = created.get("source", {})
        new_source_id = str(created_source.get("id") or "")
        if not new_source_id:
            raise SyncError(f"NotebookLM returned no source id for {attachment.key}")
        try:
            wait_for_source_ready(new_source_id, notebook_id, int(timeout))
        except SyncError as original_error:
            if "NotebookLM rejected source" not in str(original_error):
                raise
            # The upload completed but NotebookLM rejected its original filename
            # during parsing. Delete only this known failed row, then use the
            # same ASCII-only staging fallback as registration failures.
            run_notebooklm(["source", "delete", new_source_id, "-n", notebook_id, "--yes"])
            created = add_pdf_source(attachment, notebook_id, collection_key, force_ascii_name=True)
            new_source_id = str(created.get("source", {}).get("id") or "")
            if not new_source_id:
                raise SyncError(f"NotebookLM returned no source id for fallback {attachment.key}")
            wait_for_source_ready(new_source_id, notebook_id, int(timeout))
        run_notebooklm(["source", "rename", new_source_id, attachment.source_title(collection_key), "-n", notebook_id])
        state["attachments"][attachment.key] = {
            "sha256": attachment.sha256,
            "size": attachment.size,
            "source_id": new_source_id,
            "source_title": attachment.source_title(collection_key),
            "updated_at": int(time.time()),
        }
        write_state(state_path, state)
        results.append({"action": action, "attachment_key": attachment.key, "source_id": new_source_id})
    return results


def render_sync_result(result: dict[str, Any]) -> None:
    summary = result["summary"]
    print(
        f"{result['name']}: {result['collection_path']} -> {result['notebook_title']}: "
        + ", ".join(f"{key}={value}" for key, value in sorted(summary.items()))
    )
    for warning in result.get("warnings", []):
        print(f"warning: {warning}", file=sys.stderr)


def sync_target(config: dict[str, Any], *, apply: bool, verify_only: bool) -> tuple[dict[str, Any], int]:
    state_path = Path(str(config["state"]["file"])).expanduser()
    state = load_state(state_path)
    attachments = collect_attachments(config)
    notebook_id = str(config["notebooklm"]["notebook_id"])
    sources = list_sources(notebook_id)
    collection_key = str(config["zotero"]["collection_key"])
    plan = make_plan(attachments, sources, state, collection_key)
    summary = action_summary(plan)
    expected_total = len(sources) + summary.get("add", 0)
    limit_hint = int(config["notebooklm"].get("source_limit_hint", 0))
    warnings: list[str] = []
    if limit_hint and expected_total > limit_hint:
        warnings.append(
            f"planned source count {expected_total} exceeds configured free-tier hint {limit_hint}; "
            "the live NotebookLM account determines whether uploads are accepted"
        )
    common = {
        "name": config["name"],
        "collection_path": config["zotero"]["collection_path"],
        "notebook_title": config["notebooklm"]["notebook_title"],
        "pdf_attachments": len(attachments),
        "summary": summary,
        "warnings": warnings,
    }
    if verify_only:
        ok = verify_attachments_ready(attachments, sources, collection_key)
        payload = {"ok": ok, "notebook_sources": len(sources), **common}
        if not ok:
            payload["error"] = (
                "verify-only unsuccessful: not every Zotero PDF has a ready managed NotebookLM source"
            )
        return (payload, 0 if ok else 1)
    if apply:
        results = apply_plan(plan, config, state, state_path)
        sources_after = list_sources(notebook_id)
        managed_after = source_markers(sources_after, collection_key)
        missing = sorted({attachment.key for attachment in attachments} - set(managed_after))
        not_ready = sorted(key for key, source in managed_after.items() if source.get("status") != "ready")
        if missing or not_ready:
            raise SyncError(f"Post-sync verification failed: missing={missing}, not_ready={not_ready}")
        return (
            {
                "ok": True,
                "notebook_sources_before": len(sources),
                "notebook_sources_after": len(sources_after),
                "managed_ready_sources": len(managed_after),
                "summary": action_summary(results),
                **{key: value for key, value in common.items() if key != "summary"},
            },
            0,
        )
    return (
        {
            "ok": True,
            "dry_run": True,
            "notebook_sources": len(sources),
            "actions": [
                {"action": step["action"], "attachment_key": step["attachment"].key, "source_id": step.get("source_id")}
                for step in plan
            ],
            **common,
        },
        0,
    )


def registered_targets_result(registry: dict[str, Any]) -> list[dict[str, str]]:
    return [
        {
            "name": str(target["name"]),
            "collection_path": str(target["collection_path"]),
            "collection_key": str(target["collection_key"]),
            "notebook_title": str(target["notebook_title"]),
            "notebook_id": str(target["notebook_id"]),
        }
        for target in registry["targets"]
    ]


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        if args.command == "init":
            dest = init_user_config(force=args.force)
            if args.json:
                print(json.dumps({"ok": True, "config": str(dest)}, ensure_ascii=False, indent=2, sort_keys=True))
            else:
                print(f"wrote {dest}")
            return 0
        registry_path = resolve_registry_path(args.config, command=args.command)
        registry = load_registry(registry_path)
        if args.command == "targets":
            targets = registered_targets_result(registry)
            if args.json:
                print(json.dumps({"targets": targets}, ensure_ascii=False, indent=2, sort_keys=True))
            else:
                for target in targets:
                    print(
                        f"{target['name']}: {target['collection_path']} ({target['collection_key']}) "
                        f"-> {target['notebook_title']} ({target['notebook_id']})"
                    )
            return 0
        if args.command == "register":
            if not TARGET_NAME.fullmatch(args.name):
                raise SyncError("Mapping name must use lowercase letters, digits, and hyphens")
            if any(target["name"] == args.name for target in registry["targets"]):
                raise SyncError(f"Mapping already exists: {args.name}")
            collection = resolve_zotero_collection(str(registry["zotero"]["api_base"]).rstrip("/"), args.collection)
            notebook = resolve_notebooklm_notebook(args.notebook)
            target = {
                "name": args.name,
                "collection_key": collection["key"],
                "collection_path": collection["path"],
                "notebook_id": notebook["id"],
                "notebook_title": notebook["title"],
            }
            registry["targets"].append(target)
            write_registry(registry_path, registry)
            if args.json:
                print(json.dumps(target, ensure_ascii=False, indent=2, sort_keys=True))
            else:
                print(f"registered {target['name']}: {target['collection_path']} -> {target['notebook_title']}")
            return 0

        selected = select_targets(registry, args.targets)
        results: list[dict[str, Any]] = []
        exit_code = 0
        for target in selected:
            config = normalized_target(registry, target)
            try:
                result, target_exit = sync_target(config, apply=args.apply, verify_only=args.verify_only)
                results.append(result)
                exit_code = max(exit_code, target_exit)
            except SyncError as exc:
                results.append({"ok": False, "name": config["name"], "error": str(exc)})
                exit_code = 2
        combined = {"ok": exit_code == 0, "targets": results}
        if args.json:
            print(json.dumps(combined, ensure_ascii=False, indent=2, sort_keys=True))
        else:
            for result in results:
                if result.get("summary") is not None:
                    render_sync_result(result)
                if not result["ok"]:
                    detail = result.get("error") or "unsuccessful"
                    if result.get("summary") is not None:
                        print(f"{result['name']}: {detail}", file=sys.stderr)
                    else:
                        print(f"{result['name']}: sync error: {detail}", file=sys.stderr)
        return exit_code
    except SyncError as exc:
        print(f"sync error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

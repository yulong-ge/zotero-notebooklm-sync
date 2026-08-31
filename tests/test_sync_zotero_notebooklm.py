import json
import subprocess
from pathlib import Path

import pytest

from zotero_notebooklm_sync import cli as sync


ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "bin" / "zotero-notebooklm-sync"

FORBIDDEN_IDENTIFIERS = (
    "/Users" + "/",
    "/opt/" + "homebrew",
    "2SPLCE" + "87",
    "8d3361b9-eaf6-4e39-9b86-" + "2db400632952",
    "diffusion " + "表示学习",
)
SKIP_HYGIENE_NAMES = {"targets.local.json"}
SKIP_HYGIENE_DIRS = {".git", "__pycache__", ".venv", ".pytest_cache", ".mypy_cache"}


def attachment(key: str, digest: str = "a", filename: str = "Example.pdf", parent_title: str = "Example Paper"):
    return sync.Attachment(
        key=key,
        parent_key="PARENT",
        parent_title=parent_title,
        filename=filename,
        path=Path("Example.pdf"),
        sha256=digest,
        size=1,
    )


def empty_state():
    return {"schema_version": 1, "attachments": {}}


def registry():
    return {
        "schema_version": 1,
        "zotero": {"api_base": "http://127.0.0.1:23119/api/users/0"},
        "defaults": {"source_wait_timeout_seconds": 600, "source_limit_hint": 300},
        "targets": [
            {
                "name": "example-collection",
                "collection_key": "ABCD1234",
                "collection_path": "Research/Example Collection",
                "notebook_id": "00000000-0000-0000-0000-000000000000",
                "notebook_title": "Example Notebook",
            },
            {
                "name": "second-collection",
                "collection_key": "EFGH5678",
                "collection_path": "Research/Second Collection",
                "notebook_id": "11111111-1111-1111-1111-111111111111",
                "notebook_title": "Second Notebook",
            },
        ],
    }


def sample_config(tmp_path: Path) -> dict:
    target = registry()["targets"][0]
    config = sync.normalized_target(registry(), target)
    config["state"] = {"file": str(tmp_path / "example-collection.json")}
    return config


def write_registry_file(path: Path, payload) -> Path:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def test_plan_skips_matching_managed_source():
    item = attachment("ABC12345")
    sources = [{"id": "source-1", "title": item.source_title("COLLECT1"), "status": "ready"}]
    state = {"schema_version": 1, "attachments": {"ABC12345": {"sha256": "a", "source_id": "source-1"}}}
    plan = sync.make_plan([item], sources, state, "COLLECT1")
    assert plan[0]["action"] == "skip"


def test_plan_replaces_changed_managed_source():
    item = attachment("ABC12345", digest="new")
    sources = [{"id": "source-1", "title": item.source_title("COLLECT1"), "status": "ready"}]
    state = {"schema_version": 1, "attachments": {"ABC12345": {"sha256": "old", "source_id": "source-1"}}}
    plan = sync.make_plan([item], sources, state, "COLLECT1")
    assert plan[0]["action"] == "replace"


def test_plan_replaces_an_error_source_even_when_the_pdf_hash_is_unchanged():
    item = attachment("ABC12345")
    sources = [{"id": "source-1", "title": item.source_title("COLLECT1"), "status": "error"}]
    state = {"schema_version": 1, "attachments": {"ABC12345": {"sha256": "a", "source_id": "source-1"}}}
    plan = sync.make_plan([item], sources, state, "COLLECT1")
    assert plan[0]["action"] == "replace"


def test_plan_adds_an_unmatched_pdf():
    item = attachment("ABC12345")
    sources = [{"id": "manual-1", "title": "Unrelated PDF", "status": "ready"}]
    plan = sync.make_plan([item], sources, empty_state(), "COLLECT1")
    assert plan[0]["action"] == "add"
    assert plan[0].get("source_id") is None


def test_plan_adopts_only_an_exact_legacy_title_match():
    item = attachment("ABC12345", filename="Author - Example Paper.pdf")
    sources = [{"id": "legacy-1", "title": "Author - Example Paper.pdf", "status": "ready"}]
    plan = sync.make_plan([item], sources, empty_state(), "COLLECT1")
    assert plan[0]["action"] == "adopt"
    assert plan[0]["source_id"] == "legacy-1"


def test_plan_adopts_a_long_notebooklm_truncated_filename():
    item = attachment(
        "ABC12345",
        filename="Author - A Very Long Paper Title That NotebookLM Shortens Before Display.pdf",
    )
    sources = [
        {
            "id": "legacy-1",
            "title": "Author - A Very Long Paper Title That NotebookLM Shortens Before",
            "status": "ready",
        }
    ]
    plan = sync.make_plan([item], sources, empty_state(), "COLLECT1")
    assert plan[0]["action"] == "adopt"


def test_plan_does_not_adopt_an_ambiguous_legacy_title():
    item = attachment("ABC12345", filename="Example.pdf", parent_title="Example")
    sources = [
        {"id": "legacy-1", "title": "Example.pdf", "status": "ready"},
        {"id": "legacy-2", "title": "Example.pdf", "status": "ready"},
    ]
    plan = sync.make_plan([item], sources, empty_state(), "COLLECT1")
    assert plan[0]["action"] == "add"


def test_plan_never_deletes_a_manual_source():
    item = attachment("ABC12345")
    sources = [{"id": "manual-1", "title": "Lab notes", "status": "ready"}]
    plan = sync.make_plan([item], sources, empty_state(), "COLLECT1")
    assert [step["action"] for step in plan] == ["add"]
    assert all(step.get("source_id") != "manual-1" for step in plan)
    assert all(step["action"] != "delete" for step in plan)


def test_plan_never_deletes_a_managed_source_whose_attachment_disappeared():
    sources = [
        {
            "id": "orphan-1",
            "title": "Removed Paper [Zotero:COLLECT1:GONE0001]",
            "status": "ready",
        },
        {"id": "manual-1", "title": "Lab notes", "status": "ready"},
    ]
    state = {"schema_version": 1, "attachments": {"GONE0001": {"sha256": "a", "source_id": "orphan-1"}}}
    plan = sync.make_plan([], sources, state, "COLLECT1")
    assert plan == []


def test_plan_adds_without_deleting_orphaned_managed_or_manual_sources():
    item = attachment("ABC12345")
    sources = [
        {"id": "orphan-1", "title": "Removed Paper [Zotero:COLLECT1:GONE0001]", "status": "ready"},
        {"id": "manual-1", "title": "Lab notes", "status": "ready"},
    ]
    plan = sync.make_plan([item], sources, empty_state(), "COLLECT1")
    assert [step["action"] for step in plan] == ["add"]
    planned_ids = {step.get("source_id") for step in plan}
    assert "orphan-1" not in planned_ids
    assert "manual-1" not in planned_ids


def test_plan_rejects_duplicate_managed_markers():
    item = attachment("ABC12345")
    title = item.source_title("COLLECT1")
    sources = [
        {"id": "source-1", "title": title, "status": "ready"},
        {"id": "source-2", "title": title, "status": "ready"},
    ]
    with pytest.raises(sync.SyncError, match="Multiple managed sources"):
        sync.make_plan([item], sources, empty_state(), "COLLECT1")


def test_sync_without_apply_is_a_dry_run():
    args = sync.parse_args(["sync"])
    assert args.apply is False
    assert args.verify_only is False


def test_apply_and_verify_only_are_mutually_exclusive():
    with pytest.raises(SystemExit):
        sync.parse_args(["sync", "--apply", "--verify-only"])


def test_select_targets_defaults_to_all_registered_mappings():
    selected = sync.select_targets(registry(), [])
    assert [target["name"] for target in selected] == ["example-collection", "second-collection"]


def test_select_targets_rejects_unknown_names():
    with pytest.raises(sync.SyncError, match="Unknown mapping"):
        sync.select_targets(registry(), ["no-such-target"])


def test_select_targets_rejects_duplicate_selection():
    with pytest.raises(sync.SyncError, match="more than once"):
        sync.select_targets(registry(), ["example-collection", "example-collection"])


def test_normalized_target_keeps_independent_mapping_identity_and_state():
    first, second = registry()["targets"]
    first_config = sync.normalized_target(registry(), first)
    second_config = sync.normalized_target(registry(), second)
    assert first_config["zotero"]["collection_key"] == "ABCD1234"
    assert second_config["notebooklm"]["notebook_id"] == "11111111-1111-1111-1111-111111111111"
    assert first_config["state"]["file"].endswith("example-collection.json")
    assert second_config["state"]["file"].endswith("second-collection.json")
    assert first_config["sync"]["prune_removed"] is False


def test_resolve_zotero_collection_rejects_an_ambiguous_display_name(monkeypatch):
    monkeypatch.setattr(
        sync,
        "list_zotero_collections",
        lambda _api_base: [
            {"key": "COLLECT1", "name": "Papers", "path": "A/Papers"},
            {"key": "COLLECT2", "name": "Papers", "path": "B/Papers"},
        ],
    )
    with pytest.raises(sync.SyncError, match="ambiguous"):
        sync.resolve_zotero_collection("http://127.0.0.1", "Papers")


def test_resolve_notebooklm_notebook_rejects_an_ambiguous_title(monkeypatch):
    monkeypatch.setattr(
        sync,
        "run_notebooklm",
        lambda _args: {
            "notebooks": [
                {"id": "nb-1", "title": "Papers"},
                {"id": "nb-2", "title": "Papers"},
            ]
        },
    )
    with pytest.raises(sync.SyncError, match="ambiguous"):
        sync.resolve_notebooklm_notebook("Papers")


def test_load_registry_accepts_the_committed_example():
    loaded = sync.load_registry(sync.EXAMPLE_CONFIG)
    assert loaded["schema_version"] == 1
    assert [target["name"] for target in loaded["targets"]] == ["example-collection"]
    blob = json.dumps(loaded)
    for token in FORBIDDEN_IDENTIFIERS:
        assert token not in blob


def test_load_registry_rejects_invalid_json(tmp_path):
    path = tmp_path / "targets.json"
    path.write_text("{", encoding="utf-8")
    with pytest.raises(sync.SyncError, match="invalid JSON"):
        sync.load_registry(path)


def test_load_registry_rejects_unsupported_schema(tmp_path):
    path = write_registry_file(
        tmp_path / "targets.json",
        {
            "schema_version": 2,
            "zotero": {"api_base": "http://127.0.0.1:23119/api/users/0"},
            "defaults": {},
            "targets": [],
        },
    )
    with pytest.raises(sync.SyncError, match="Unsupported mapping registry format"):
        sync.load_registry(path)


def test_load_registry_rejects_missing_defaults_or_targets(tmp_path):
    path = write_registry_file(
        tmp_path / "targets.json",
        {
            "schema_version": 1,
            "zotero": {"api_base": "http://127.0.0.1:23119/api/users/0"},
            "targets": [],
        },
    )
    with pytest.raises(sync.SyncError, match="missing defaults or targets"):
        sync.load_registry(path)


def test_load_registry_rejects_duplicate_mapping_names(tmp_path):
    payload = registry()
    payload["targets"].append(dict(payload["targets"][0]))
    path = write_registry_file(tmp_path / "targets.json", payload)
    with pytest.raises(sync.SyncError, match="duplicate name"):
        sync.load_registry(path)


def test_load_registry_rejects_invalid_mapping_name(tmp_path):
    payload = registry()
    payload["targets"][0]["name"] = "Not Valid"
    path = write_registry_file(tmp_path / "targets.json", payload)
    with pytest.raises(sync.SyncError, match="Invalid mapping name"):
        sync.load_registry(path)


def test_resolve_registry_path_refuses_to_write_the_example(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "no-user-config"))
    with pytest.raises(sync.SyncError, match="Refusing to modify the example"):
        sync.resolve_registry_path(None, command="register")
    with pytest.raises(sync.SyncError, match="Refusing to modify the example"):
        sync.resolve_registry_path(sync.EXAMPLE_CONFIG, command="register")


def test_init_writes_user_config(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    code = sync.main(["init"])
    captured = capsys.readouterr()
    dest = tmp_path / "zotero-notebooklm-sync" / "targets.json"
    assert code == 0
    assert dest.is_file()
    assert str(dest) in captured.out
    loaded = sync.load_registry(dest)
    assert [target["name"] for target in loaded["targets"]] == ["example-collection"]
    with pytest.raises(sync.SyncError, match="already exists"):
        sync.init_user_config(force=False)
    assert sync.main(["init", "--force"]) == 0


def test_verify_attachments_ready_accepts_a_ready_managed_source():
    item = attachment("ABC12345")
    sources = [{"id": "source-1", "title": item.source_title("COLLECT1"), "status": "ready"}]
    assert sync.verify_attachments_ready([item], sources, "COLLECT1") is True


def test_verify_attachments_ready_rejects_missing_and_non_ready_sources():
    item = attachment("ABC12345")
    assert sync.verify_attachments_ready([item], [], "COLLECT1") is False
    error_sources = [{"id": "source-1", "title": item.source_title("COLLECT1"), "status": "error"}]
    assert sync.verify_attachments_ready([item], error_sources, "COLLECT1") is False
    manual = [{"id": "manual-1", "title": "Example.pdf", "status": "ready"}]
    assert sync.verify_attachments_ready([item], manual, "COLLECT1") is False


def test_verify_attachments_ready_still_true_when_the_hash_changed():
    item = attachment("ABC12345", digest="new")
    sources = [{"id": "source-1", "title": item.source_title("COLLECT1"), "status": "ready"}]
    assert sync.verify_attachments_ready([item], sources, "COLLECT1") is True


def test_sync_verify_only_is_unsuccessful_when_pdf_is_not_ready_managed(monkeypatch, tmp_path):
    item = attachment("ABC12345")
    monkeypatch.setattr(sync, "collect_attachments", lambda _config: [item])
    monkeypatch.setattr(sync, "list_sources", lambda _notebook_id: [])
    result, code = sync.sync_target(sample_config(tmp_path), apply=False, verify_only=True)
    assert code == 1
    assert result["ok"] is False
    assert "verify-only unsuccessful" in result["error"]


def test_main_verify_only_text_reports_unsuccessful_without_crashing(monkeypatch, capsys):
    item = attachment("ABC12345")
    monkeypatch.setattr(sync, "collect_attachments", lambda _config: [item])
    monkeypatch.setattr(sync, "list_sources", lambda _notebook_id: [])
    code = sync.main(["--config", str(sync.EXAMPLE_CONFIG), "sync", "--verify-only"])
    captured = capsys.readouterr()
    report = f"{captured.out}\n{captured.err}"
    assert code == 1
    assert "example-collection" in report
    assert "verify-only unsuccessful" in report
    assert "Traceback" not in report
    assert "KeyError" not in report


def test_sync_verify_only_succeeds_when_every_pdf_is_ready_managed(monkeypatch, tmp_path):
    item = attachment("ABC12345")
    collection_key = "ABCD1234"
    sources = [{"id": "source-1", "title": item.source_title(collection_key), "status": "ready"}]
    monkeypatch.setattr(sync, "collect_attachments", lambda _config: [item])
    monkeypatch.setattr(sync, "list_sources", lambda _notebook_id: sources)
    result, code = sync.sync_target(sample_config(tmp_path), apply=False, verify_only=True)
    assert code == 0
    assert result["ok"] is True


def test_dry_run_does_not_mutate_notebooklm_or_state(monkeypatch, tmp_path):
    item = attachment("ABC12345")
    monkeypatch.setattr(sync, "collect_attachments", lambda _config: [item])
    monkeypatch.setattr(sync, "list_sources", lambda _notebook_id: [])

    def forbid_notebooklm(args):
        raise AssertionError(f"run_notebooklm must not be called during dry-run: {args}")

    def forbid_state_write(*_args, **_kwargs):
        raise AssertionError("write_state must not be called during dry-run")

    monkeypatch.setattr(sync, "run_notebooklm", forbid_notebooklm)
    monkeypatch.setattr(sync, "write_state", forbid_state_write)
    result, code = sync.sync_target(sample_config(tmp_path), apply=False, verify_only=False)
    assert code == 0
    assert result["dry_run"] is True
    assert result["actions"][0]["action"] == "add"
    assert not (tmp_path / "example-collection.json").exists()


def test_verify_only_does_not_mutate_notebooklm_or_state(monkeypatch, tmp_path):
    item = attachment("ABC12345")
    monkeypatch.setattr(sync, "collect_attachments", lambda _config: [item])
    monkeypatch.setattr(sync, "list_sources", lambda _notebook_id: [])

    def forbid_notebooklm(args):
        raise AssertionError(f"run_notebooklm must not be called during verify-only: {args}")

    def forbid_state_write(*_args, **_kwargs):
        raise AssertionError("write_state must not be called during verify-only")

    monkeypatch.setattr(sync, "run_notebooklm", forbid_notebooklm)
    monkeypatch.setattr(sync, "write_state", forbid_state_write)
    result, code = sync.sync_target(sample_config(tmp_path), apply=False, verify_only=True)
    assert code == 1
    assert result["ok"] is False
    assert not (tmp_path / "example-collection.json").exists()


def test_main_targets_lists_example_mapping(capsys):
    code = sync.main(["--config", str(sync.EXAMPLE_CONFIG), "targets"])
    assert code == 0
    output = capsys.readouterr().out
    assert "example-collection" in output
    assert "Example Notebook" in output
    for token in FORBIDDEN_IDENTIFIERS:
        assert token not in output


def test_main_help_names_subcommands(capsys):
    with pytest.raises(SystemExit) as exc:
        sync.main(["--help"])
    assert exc.value.code == 0
    output = capsys.readouterr().out
    assert "targets" in output
    assert "register" in output
    assert "sync" in output
    assert "init" in output


def test_shipped_cli_help_is_stable_and_names_subcommands():
    first = subprocess.run([str(BIN), "--help"], capture_output=True, text=True, check=False)
    second = subprocess.run([str(BIN), "--help"], capture_output=True, text=True, check=False)
    assert first.returncode == 0
    assert second.returncode == 0
    assert first.stdout == second.stdout
    assert "targets" in first.stdout
    assert "register" in first.stdout
    assert "sync" in first.stdout
    assert "init" in first.stdout


def test_shipped_cli_targets_lists_example_mapping_from_another_directory(tmp_path):
    first = subprocess.run(
        [str(BIN), "--config", str(sync.EXAMPLE_CONFIG), "targets"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    second = subprocess.run(
        [str(BIN), "--config", str(sync.EXAMPLE_CONFIG), "targets"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert first.returncode == 0
    assert second.returncode == 0
    assert first.stdout == second.stdout
    assert "example-collection" in first.stdout
    for token in FORBIDDEN_IDENTIFIERS:
        assert token not in first.stdout


def test_committed_tree_has_no_personal_machine_paths_or_live_ids():
    offenders: list[str] = []
    for path in ROOT.rglob("*"):
        if any(part in SKIP_HYGIENE_DIRS for part in path.parts):
            continue
        if not path.is_file() or path.name in SKIP_HYGIENE_NAMES:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        relative = str(path.relative_to(ROOT))
        for token in FORBIDDEN_IDENTIFIERS:
            if token in text:
                offenders.append(f"{relative}: {token}")
    assert offenders == []


def test_license_and_gitignore_exist():
    assert (ROOT / "LICENSE").is_file()
    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "config/targets.local.json" in gitignore
    assert "config/targets.json" in gitignore


def test_repo_example_matches_bundled_example():
    repo_example = (ROOT / "config" / "targets.example.json").read_text(encoding="utf-8")
    bundled = sync.EXAMPLE_CONFIG.read_text(encoding="utf-8")
    assert repo_example == bundled

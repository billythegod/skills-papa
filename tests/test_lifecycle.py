from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml
from conftest import make_skill

from skills_papa.errors import ConflictError, StateError, ValidationError
from skills_papa.frontmatter import parse_skill_markdown
from skills_papa.manager import Manager
from skills_papa.state import State
from skills_papa.util import atomic_write_json


def register(
    state: State,
    manager: Manager,
    skill: Path,
    targets: list[str] | None = None,
) -> None:
    pending = state.build_pending_manifest(skill)
    manager.apply_register(pending, targets or ["codex", "claude", "opencode"])


def test_init_dry_run_writes_nothing(tmp_path: Path) -> None:
    state = State(tmp_path / "state")
    manager = Manager(state)
    result = manager.init(apply=False)
    assert result["apply"] is False
    assert not state.home.exists()


def test_register_sync_and_doctor(managed, tmp_path: Path) -> None:
    state, manager, targets = managed
    skill = make_skill(
        tmp_path / "input",
        extra_frontmatter=(
            "disable-model-invocation: true\n"
            "argument-hint: '[task]'\n"
            "metadata:\n"
            "  opencode/autoinvoke: false\n"
            "  author: tester\n"
        ),
    )
    register(state, manager, skill)
    dry = manager.plan_sync(["sample-skill"])
    assert len(dry["changes"]) == 3
    assert not targets["codex"].exists()
    applied = manager.apply_sync(["sample-skill"])
    assert applied["transaction"].startswith("sync-")
    codex_skill = targets["codex"] / "sample-skill"
    codex_frontmatter, _ = parse_skill_markdown((codex_skill / "SKILL.md").read_bytes())
    assert "disable-model-invocation" not in codex_frontmatter
    sidecar = yaml.safe_load((codex_skill / "agents/openai.yaml").read_text())
    assert sidecar["policy"]["allow_implicit_invocation"] is False
    assert os.access(codex_skill / "scripts/run.sh", os.X_OK)
    assert manager.doctor()["ok"] is True


def test_unmanaged_conflict_requires_explicit_backup(managed, tmp_path: Path) -> None:
    state, manager, targets = managed
    skill = make_skill(tmp_path / "input")
    register(state, manager, skill, ["codex"])
    unmanaged = targets["codex"] / "sample-skill"
    unmanaged.mkdir(parents=True)
    (unmanaged / "SKILL.md").write_text(
        "---\nname: sample-skill\ndescription: Existing unmanaged skill.\n---\nold\n"
    )
    with pytest.raises(ConflictError):
        manager.plan_sync(["sample-skill"], on_conflict="error")
    applied = manager.apply_sync(["sample-skill"], on_conflict="backup")
    assert "Do the work" in (unmanaged / "SKILL.md").read_text()
    central_backup = (
        state.backups_dir / applied["transaction"] / "codex" / "sample-skill"
    )
    assert central_backup.is_dir()
    assert "Existing unmanaged" in (central_backup / "SKILL.md").read_text()
    assert not list(targets["codex"].glob("*.backup*"))
    assert not list(targets["codex"].glob("*.bak"))
    rollback = manager.rollback(applied["transaction"], apply=True)
    assert rollback["rollback_id"].startswith("rollback-")
    assert "Existing unmanaged" in (unmanaged / "SKILL.md").read_text()


def test_noop_sync_leaves_previous_rollback_available(managed, tmp_path: Path) -> None:
    state, manager, targets = managed
    skill = make_skill(tmp_path / "input")
    pending = state.build_pending_manifest(skill)
    transaction = manager.apply_register(pending, ["codex"], sync=True)["transaction"]
    before = state.registry_path.read_bytes()

    repeated = manager.apply_sync([pending.name])
    assert repeated["changes"] == []
    assert repeated["transaction"] is None
    assert state.registry_path.read_bytes() == before
    assert manager.rollback(transaction, apply=False)["changes"]

    manager.rollback(transaction, apply=True)
    assert pending.name not in state.registry()["skills"]
    assert not (targets["codex"] / pending.name).exists()


def test_rollback_preview_refuses_another_unfinished_transaction(managed, tmp_path: Path) -> None:
    state, manager, _ = managed
    pending = state.build_pending_manifest(make_skill(tmp_path / "input"))
    transaction = manager.apply_register(pending, ["codex"], sync=True)["transaction"]
    unfinished = state.transactions_dir / "interrupted.json"
    atomic_write_json(unfinished, {"status": "applying", "id": "interrupted"})
    for apply in (False, True):
        with pytest.raises(StateError, match="recover interrupted"):
            manager.rollback(transaction, apply=apply)


def test_add_sync_restores_files_and_registry_after_install_failure(managed, tmp_path: Path, monkeypatch) -> None:
    state, manager, targets = managed
    pending = state.build_pending_manifest(make_skill(tmp_path / "input"))
    existing = make_skill(targets["claude"], body="Unmanaged original.\n")
    before = state.registry_path.read_bytes()
    original = (existing / "SKILL.md").read_bytes()
    codex_destination = targets["codex"] / pending.name
    replace = os.replace

    def fail_codex_install(source, destination):
        if Path(destination) == codex_destination and Path(source).name.startswith(".skills-papa-"):
            assert (existing / "SKILL.md").read_bytes() != original
            raise OSError("simulated second-target install failure")
        return replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_codex_install)
    with pytest.raises(OSError, match="second-target install failure"):
        manager.apply_register(pending, ["claude", "codex"], sync=True, on_conflict="backup")

    assert state.registry_path.read_bytes() == before
    assert (existing / "SKILL.md").read_bytes() == original
    assert not codex_destination.exists()
    assert manager.doctor()["ok"]


def test_disable_removes_a_legacy_deployment_without_enablement(managed, tmp_path: Path) -> None:
    state, manager, targets = managed
    pending = state.build_pending_manifest(make_skill(tmp_path / "input"))
    manager.apply_register(pending, ["codex", "claude"], sync=True)
    registry = state.registry()
    registry["skills"][pending.name]["enabled_targets"] = ["codex"]
    state.save_registry(registry)
    claude_path = targets["claude"] / pending.name

    preview = manager.set_enabled(pending.name, "claude", False, apply=False)
    assert preview["changes"][0]["path"] == str(claude_path)
    applied = manager.set_enabled(pending.name, "claude", False, apply=True)
    assert preview["changes"] == applied["changes"]
    assert not claude_path.exists()
    assert pending.name not in state.registry()["deployments"]["claude"]
    assert (state.backups_dir / applied["transaction"] / "claude" / pending.name).is_dir()


def test_disable_enable_remove_and_out_of_order_rollback(
    managed, tmp_path: Path
) -> None:
    state, manager, targets = managed
    skill = make_skill(tmp_path / "input")
    register(state, manager, skill, ["opencode"])
    first = manager.apply_sync(["sample-skill"])
    manager.set_enabled("sample-skill", "opencode", False, apply=True)
    assert not (targets["opencode"] / "sample-skill").exists()
    manager.set_enabled("sample-skill", "opencode", True, apply=True)
    assert (targets["opencode"] / "sample-skill").is_dir()
    for apply in (False, True):
        with pytest.raises(ConflictError, match="out-of-order transaction"):
            manager.rollback(first["transaction"], apply=apply)
    removed = manager.remove("sample-skill", apply=True)
    assert removed["transaction"].startswith("remove-")
    assert "sample-skill" not in state.registry()["skills"]
    assert not (targets["opencode"] / "sample-skill").exists()


def test_symlinked_input_is_rejected(managed, tmp_path: Path) -> None:
    state, _, _ = managed
    skill = make_skill(tmp_path / "input")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    os.symlink(outside, skill / "references-link")
    with pytest.raises(ValidationError):
        state.build_pending_manifest(skill)


def test_deployed_support_file_does_not_mutate_object_store(
    managed, tmp_path: Path
) -> None:
    state, manager, targets = managed
    skill = make_skill(tmp_path / "input")
    pending = state.build_pending_manifest(skill)
    manager.apply_register(pending, ["codex"])
    manager.apply_sync(["sample-skill"])
    manifest = state.load_manifest("sample-skill", pending.content_id)
    script_record = next(
        item for item in manifest["files"] if item["path"] == "scripts/run.sh"
    )
    object_path = state.object_path(script_record["sha256"], script_record["mode"])
    deployed = targets["codex"] / "sample-skill/scripts/run.sh"
    deployed.chmod(0o755)
    deployed.write_text("#!/bin/sh\necho changed\n")
    assert object_path.read_text() == "#!/bin/sh\necho ok\n"
    assert manager.doctor()["ok"] is False


def test_recover_interrupted_transaction_blocks_other_mutations(
    managed, tmp_path: Path
) -> None:
    state, manager, targets = managed
    skill = make_skill(tmp_path / "input")
    register(state, manager, skill, ["codex"])
    applied = manager.apply_sync(["sample-skill"])
    transaction = applied["transaction"]
    journal_path = state.transactions_dir / f"{transaction}.json"
    import json

    journal = json.loads(journal_path.read_text())
    journal["status"] = "applying"
    journal_path.write_text(json.dumps(journal))
    with pytest.raises(StateError):
        manager.remove("sample-skill", apply=True)
    recovery = manager.recover(transaction, apply=True)
    assert recovery["apply"] is True
    assert not (targets["codex"] / "sample-skill").exists()
    assert state.registry()["deployments"].get("codex", {}).get("sample-skill") is None


def test_rollback_refuses_drifted_destination(managed, tmp_path: Path) -> None:
    state, manager, targets = managed
    skill = make_skill(tmp_path / "input")
    register(state, manager, skill, ["codex"])
    applied = manager.apply_sync(["sample-skill"])
    deployed = targets["codex"] / "sample-skill/SKILL.md"
    deployed.chmod(0o644)
    deployed.write_text(deployed.read_text() + "\nmanual edit\n")
    for apply in (False, True):
        with pytest.raises(ConflictError, match="has drifted"):
            manager.rollback(applied["transaction"], apply=apply)
    assert "manual edit" in deployed.read_text()


def test_recover_backup_before_replace_window(managed, tmp_path: Path) -> None:
    state, manager, targets = managed
    skill = make_skill(tmp_path / "input")
    register(state, manager, skill, ["codex"])
    destination = targets["codex"] / "sample-skill"
    destination.mkdir(parents=True)
    (destination / "SKILL.md").write_text(
        "---\nname: sample-skill\ndescription: Original unmanaged skill.\n---\noriginal\n"
    )
    applied = manager.apply_sync(["sample-skill"], on_conflict="backup")
    transaction = applied["transaction"]
    journal_path = state.transactions_dir / f"{transaction}.json"
    import json

    journal = json.loads(journal_path.read_text())
    operation = journal["operations"][0]
    stage = Path(operation["stage"])
    os.replace(destination, stage)
    operation["applied"] = False
    journal["status"] = "applying"
    journal_path.write_text(json.dumps(journal))
    manager.recover(transaction, apply=True)
    assert "Original unmanaged" in (destination / "SKILL.md").read_text()
    assert not stage.exists()


def rewrite_skill(skill: Path, *, version: str, body: str) -> None:
    (skill / "SKILL.md").write_text(
        "---\n"
        "name: sample-skill\n"
        "description: A sample skill for lifecycle tests.\n"
        "metadata:\n"
        f"  version: {version}\n"
        "---\n"
        f"{body}",
        encoding="utf-8",
    )


def test_upgrade_reports_versions_updates_all_targets_and_rolls_back(
    managed, tmp_path: Path
) -> None:
    state, manager, targets = managed
    skill = make_skill(
        tmp_path / "input",
        body="# Version one\n",
        extra_frontmatter="metadata:\n  version: 1.0.0\n",
    )
    pending_v1 = state.build_pending_manifest(
        skill, origin={"type": "local", "path": str(skill)}
    )
    manager.apply_register(pending_v1, ["codex", "claude"])
    manager.apply_sync(["sample-skill"])

    rewrite_skill(skill, version="2.0.0", body="# Version two\n")
    pending_v2 = state.build_pending_manifest(
        skill, origin={"type": "local", "path": str(skill)}
    )
    plan = manager.plan_upgrade(pending_v2)
    assert plan["status"] == "update-available"
    assert plan["previous_version"] == "1.0.0"
    assert plan["version"] == "2.0.0"
    assert plan["enabled_targets"] == ["claude", "codex"]
    assert not "Version two" in (targets["codex"] / "sample-skill/SKILL.md").read_text()

    applied = manager.apply_upgrade(pending_v2)
    assert applied["transaction"].startswith("upgrade-")
    assert state.registry()["skills"]["sample-skill"]["version"] == "2.0.0"
    for target in ("codex", "claude"):
        assert "Version two" in (targets[target] / "sample-skill/SKILL.md").read_text()
        assert (
            state.backups_dir / applied["transaction"] / target / "sample-skill"
        ).is_dir()

    manager.rollback(applied["transaction"], apply=True)
    assert state.registry()["skills"]["sample-skill"]["version"] == "1.0.0"
    for target in ("codex", "claude"):
        assert "Version one" in (targets[target] / "sample-skill/SKILL.md").read_text()
    assert manager.doctor()["ok"] is True


def test_upgrade_current_is_a_noop(managed, tmp_path: Path) -> None:
    state, manager, _ = managed
    skill = make_skill(
        tmp_path / "input", extra_frontmatter="metadata:\n  version: 1.0.0\n"
    )
    origin = {"type": "local", "path": str(skill)}
    pending = state.build_pending_manifest(skill, origin=origin)
    manager.apply_register(pending, ["codex"])
    manager.apply_sync(["sample-skill"])
    revision = state.registry()["revision"]

    plan = manager.plan_upgrade(pending)
    assert plan["status"] == "current"
    applied = manager.apply_upgrade(pending)
    assert applied["transaction"] is None
    assert state.registry()["revision"] == revision


def test_upgrade_accepts_new_origin_and_retires_migrated_variants(
    managed, tmp_path: Path
) -> None:
    state, manager, targets = managed
    make_skill(targets["codex"], body="# Codex variant\n")
    make_skill(targets["universal"], body="# Universal variant\n")
    manager.migrate(apply=True)
    entry = state.registry()["skills"]["sample-skill"]
    assert entry["target_manifests"]

    upstream = make_skill(
        tmp_path / "upstream",
        body="# Canonical upstream\n",
        extra_frontmatter="metadata:\n  version: 3.0.0\n",
    )
    pending = state.build_pending_manifest(
        upstream, origin={"type": "local", "path": str(upstream)}
    )
    applied = manager.apply_upgrade(pending)
    assert applied["retired_target_variants"]
    assert state.registry()["skills"]["sample-skill"]["target_manifests"] == {}
    assert state.registry()["skills"]["sample-skill"]["enabled_targets"] == [
        "codex",
        "universal",
    ]
    for target in ("codex", "universal"):
        assert (
            "Canonical upstream"
            in (targets[target] / "sample-skill/SKILL.md").read_text()
        )


def test_upgrade_staging_failure_leaves_registry_and_deployments_unchanged(
    managed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, manager, targets = managed
    skill = make_skill(tmp_path / "input", body="# Old\n")
    origin = {"type": "local", "path": str(skill)}
    manager.apply_register(
        state.build_pending_manifest(skill, origin=origin),
        [
            "codex",
            "claude",
        ],
    )
    manager.apply_sync(["sample-skill"])
    registry_before = state.registry()
    rewrite_skill(skill, version="2.0.0", body="# New\n")
    pending = state.build_pending_manifest(skill, origin=origin)
    original_stage = manager._stage_skill
    calls = 0

    def fail_second_stage(*args):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise StateError("injected staging failure")
        return original_stage(*args)

    monkeypatch.setattr(manager, "_stage_skill", fail_second_stage)
    with pytest.raises(StateError, match="injected staging failure"):
        manager.apply_upgrade(pending)
    assert state.registry() == registry_before
    for target in ("codex", "claude"):
        assert "# Old" in (targets[target] / "sample-skill/SKILL.md").read_text()


def test_import_vercel_origin_is_registry_only_and_rollback_safe(
    managed, tmp_path: Path
) -> None:
    state, manager, targets = managed
    make_skill(targets["codex"])
    manager.migrate(apply=True)
    deployed_before = (targets["codex"] / "sample-skill/SKILL.md").read_bytes()
    origin = {
        "type": "vercel-skills",
        "fetcher": "vercel-labs/skills",
        "source": "owner/repository/skills/sample-skill#main",
        "source_id": "owner/repository",
        "source_type": "github",
        "skill": "sample-skill",
        "package": "skills@1.5.23",
    }

    dry = manager.plan_import_origins({"sample-skill": origin})
    assert dry["counts"]["linked"] == 1
    assert state.registry()["skills"]["sample-skill"]["origin"]["type"] == ("migration")
    applied = manager.apply_import_origins({"sample-skill": origin})
    assert applied["transaction"].startswith("import-lock-")
    assert state.registry()["skills"]["sample-skill"]["origin"] == origin
    assert (targets["codex"] / "sample-skill/SKILL.md").read_bytes() == deployed_before

    manager.rollback(applied["transaction"], apply=True)
    assert state.registry()["skills"]["sample-skill"]["origin"]["type"] == ("migration")
    assert (targets["codex"] / "sample-skill/SKILL.md").read_bytes() == deployed_before


def test_import_vercel_origin_refuses_authoritative_source_without_override(
    managed, tmp_path: Path
) -> None:
    state, manager, _ = managed
    skill = make_skill(tmp_path / "input")
    manager.apply_register(state.build_pending_manifest(skill), ["codex"])
    origin = {
        "type": "vercel-skills",
        "fetcher": "vercel-labs/skills",
        "source": "owner/repository",
        "source_id": "owner/repository",
        "source_type": "github",
        "skill": "sample-skill",
    }
    dry = manager.plan_import_origins({"sample-skill": origin})
    assert dry["counts"]["conflicts"] == 1
    with pytest.raises(ConflictError, match="replace authoritative origins"):
        manager.apply_import_origins({"sample-skill": origin})
    applied = manager.apply_import_origins(
        {"sample-skill": origin}, replace_origin=True
    )
    assert applied["transaction"].startswith("import-lock-")


@pytest.mark.parametrize("failure_point", ["restore", "source-journal", "rollback-journal"])
def test_interrupted_rollback_can_finish_from_disk(managed, tmp_path, monkeypatch, failure_point):
    import skills_papa.manager as manager_module
    from skills_papa.util import read_json, tree_hash

    state, manager, targets = managed
    pending = state.build_pending_manifest(make_skill(tmp_path / "input"))
    originals = {target: make_skill(targets[target], body=f"Original {target}") for target in ("claude", "codex")}
    hashes = {target: tree_hash(path) for target, path in originals.items()}
    tx = manager.apply_register(pending, originals, sync=True, on_conflict="backup")["transaction"]
    move, write = manager_module._move_exact, manager_module.atomic_write_json

    def interrupt_restore(source, destination):
        if failure_point == "restore" and source == state.backups_dir / tx / "claude" / pending.name:
            raise OSError("interrupted rollback")
        move(source, destination)

    def interrupt_write(path, value):
        if ((failure_point == "source-journal" and value.get("status") == "rolled-back")
                or (failure_point == "rollback-journal" and value.get("action") == "rollback"
                    and value.get("status") == "completed")):
            raise OSError("interrupted rollback")
        write(path, value)

    with monkeypatch.context() as patch:
        patch.setattr(manager_module, "_move_exact", interrupt_restore)
        patch.setattr(manager_module, "atomic_write_json", interrupt_write)
        with pytest.raises(OSError, match="interrupted rollback"):
            manager.rollback(tx, apply=True)

    interrupted = next(state.transactions_dir.glob("rollback-*.json"))
    assert read_json(interrupted)["status"] == "applying"
    with pytest.raises(StateError, match="unfinished transaction"):
        manager.apply_sync()
    restarted = Manager(State(state.home))
    preview = restarted.recover(interrupted.stem, apply=False)
    restored = restarted.recover(interrupted.stem, apply=True)
    assert preview["changes"] == restored["changes"]
    assert read_json(interrupted)["status"] == "completed"
    assert read_json(state.transactions_dir / f"{tx}.json")["status"] == "rolled-back"
    assert pending.name not in state.registry()["skills"]
    assert state.registry()["revision"] == 2
    assert {target: tree_hash(path) for target, path in originals.items()} == hashes


@pytest.mark.parametrize("interrupted_move", ["save", "restore"])
@pytest.mark.parametrize("changed_copy", [False, True])
def test_rollback_recovers_only_identical_cross_device_copies(
    managed, tmp_path, monkeypatch, interrupted_move, changed_copy
):
    import errno

    from skills_papa.util import read_json, tree_hash

    class InterruptedMove(BaseException):
        pass

    state, manager, targets = managed
    pending = state.build_pending_manifest(make_skill(tmp_path / "input"))
    live = make_skill(targets["codex"], body="Original deployment")
    original_hash = tree_hash(live)
    tx = manager.apply_register(pending, ["codex"], sync=True, on_conflict="backup")["transaction"]
    installed_hash = tree_hash(live)
    backup = state.backups_dir / tx / "codex" / pending.name
    moved = live if interrupted_move == "save" else backup
    replace = os.replace

    def interrupt_after_publish(source, destination):
        if source == moved and destination.parent.name.startswith(".skills-papa-move-"):
            raise InterruptedMove()
        if source == moved:
            raise OSError(errno.EXDEV, "cross-device move")
        return replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", interrupt_after_publish)
        with pytest.raises(InterruptedMove):
            manager.rollback(tx, apply=True)

    journal = next(state.transactions_dir.glob("rollback-*.json"))
    saved = state.backups_dir / journal.stem / "codex" / pending.name
    assert read_json(journal)["status"] == "applying"
    assert tree_hash(live) == (installed_hash if interrupted_move == "save" else original_hash)
    assert tree_hash(saved) == installed_hash
    assert tree_hash(backup) == original_hash
    if changed_copy:
        (moved / "local.txt").write_text("Edited after interruption")
    before = state.registry()
    before_hashes = {path: tree_hash(path) for path in (live, backup, saved)}
    if changed_copy:
        for apply in (False, True):
            with pytest.raises(ConflictError, match="rollback files have changed"):
                manager.recover(journal.stem, apply=apply)
        assert state.registry() == before
        assert {path: tree_hash(path) for path in before_hashes} == before_hashes
        assert read_json(journal)["status"] == "applying"
    else:
        preview = manager.recover(journal.stem, apply=False)
        assert state.registry() == before
        assert {path: tree_hash(path) for path in before_hashes} == before_hashes
        recovered = manager.recover(journal.stem, apply=True)
        assert recovered["changes"] == preview["changes"]
        assert pending.name not in state.registry()["skills"]
        assert tree_hash(live) == original_hash
        assert tree_hash(saved) == installed_hash
        assert not backup.exists()
        assert read_json(journal)["status"] == "completed"


def test_remove_checks_recorded_location_before_touching_a_reconfigured_root(managed, tmp_path):
    state, manager, targets = managed
    pending = state.build_pending_manifest(make_skill(tmp_path / "input"))
    manager.apply_register(pending, ["codex"], sync=True)
    new_root = tmp_path / "replacement"
    unrelated = make_skill(new_root, body="Unmanaged skill")
    config = state.config()
    config["targets"]["codex"]["root"] = str(new_root)
    atomic_write_json(state.config_path, config)
    for apply in (False, True):
        with pytest.raises(ConflictError, match="path does not match"):
            manager.remove(pending.name, apply=apply)
    assert unrelated.is_dir() and (targets["codex"] / pending.name).is_dir()
    assert pending.name in state.registry()["skills"]


def test_same_size_corrupt_object_blocks_sync_and_export(managed, tmp_path):
    state, manager, targets = managed
    pending = state.build_pending_manifest(make_skill(tmp_path / "input"))
    manager.apply_register(pending, ["codex"])
    record = next(item for item in pending.files if item.path.endswith(".sh"))
    obj = state.object_path(record.sha256, record.mode)
    data = obj.read_bytes()
    obj.chmod(0o644)
    obj.write_bytes(bytes([data[0] ^ 1]) + data[1:])
    with pytest.raises(StateError, match="corrupt object"):
        manager.apply_sync()
    for apply in (False, True):
        with pytest.raises(StateError, match="corrupt object"):
            manager.export(pending.name, tmp_path / "export", apply=apply)
    assert not (tmp_path / "export").exists()
    assert not (targets["codex"] / pending.name).exists()


def test_recovery_retries_after_registry_restored_but_journal_write_failed(managed, tmp_path, monkeypatch):
    import skills_papa.manager as manager_module
    from skills_papa.util import read_json, tree_hash

    state, manager, targets = managed
    pending = state.build_pending_manifest(make_skill(tmp_path / "input"))
    original = make_skill(targets["codex"], body="Original deployment")
    original_hash = tree_hash(original)
    tx = manager.apply_register(pending, ["codex"], sync=True, on_conflict="backup")["transaction"]
    path = state.transactions_dir / f"{tx}.json"
    journal = read_json(path)
    journal["status"] = "applying"
    atomic_write_json(path, journal)
    write = manager_module.atomic_write_json

    def fail_on_finish(path, value):
        if value.get("status") == "recovered":
            raise OSError("recovery interrupted")
        write(path, value)

    with monkeypatch.context() as patch:
        patch.setattr(manager_module, "atomic_write_json", fail_on_finish)
        with pytest.raises(OSError, match="recovery interrupted"):
            manager.recover(tx, apply=True)
    assert manager.recover(tx, apply=True)["apply"]
    assert tree_hash(original) == original_hash
    assert state.registry() == journal["registry_before"]


def test_cross_device_copy_failure_does_not_publish_a_partial_backup(tmp_path, monkeypatch):
    import errno
    import shutil

    from skills_papa.manager import _move_exact

    source = make_skill(tmp_path / "input")
    backup = tmp_path / "backup" / source.name
    replace = os.replace

    def cross_device(left, right):
        if left == source and right == backup:
            raise OSError(errno.EXDEV, "cross-device move")
        replace(left, right)

    def partial_copy(src, dst, **kwargs):
        dst.mkdir()
        (dst / "partial").write_bytes(b"partial")
        raise OSError("copy interrupted")

    monkeypatch.setattr(os, "replace", cross_device)
    monkeypatch.setattr(shutil, "copytree", partial_copy)
    with pytest.raises(OSError, match="copy interrupted"):
        _move_exact(source, backup)
    assert (source / "SKILL.md").is_file()
    assert list(backup.parent.iterdir()) == []


def test_enable_preview_and_apply_report_same_unmanaged_conflict(managed, tmp_path):
    state, manager, targets = managed
    pending = state.build_pending_manifest(make_skill(tmp_path / "input"))
    manager.apply_register(pending, ["claude"], sync=True)
    local = make_skill(targets["codex"], body="Locally installed")
    before = state.registry()
    for apply in (False, True):
        with pytest.raises(ConflictError, match="unmanaged destination"):
            manager.set_enabled(pending.name, "codex", True, apply=apply)
    assert state.registry() == before
    assert "Locally installed" in (local / "SKILL.md").read_text()


def test_upgrade_preserves_edit_made_during_staging(managed, tmp_path, monkeypatch):
    state, manager, targets = managed
    source = make_skill(tmp_path / "input")
    original = state.build_pending_manifest(source)
    manager.apply_register(original, ["codex"], sync=True)
    rewrite_skill(source, version="2.0.0", body="Upgraded")
    updated = state.build_pending_manifest(source)
    before = state.registry()
    stage = manager._stage_skill
    new_file = targets["codex"] / original.name / "local.txt"

    def locally_edited(*args):
        result = stage(*args)
        new_file.write_text("Concurrent edit")
        return result

    monkeypatch.setattr(manager, "_stage_skill", locally_edited)
    with pytest.raises(ConflictError, match="changed during transaction"):
        manager.apply_upgrade(updated)
    assert new_file.read_text() == "Concurrent edit"
    assert state.registry() == before


def test_new_process_can_recover_after_rollback_worker_exits(managed, tmp_path):
    import subprocess
    import sys
    import textwrap

    from skills_papa.util import tree_hash

    state, manager, targets = managed
    pending = state.build_pending_manifest(make_skill(tmp_path / "input"))
    old = make_skill(targets["codex"], body="Original")
    wanted = tree_hash(old)
    tx = manager.apply_register(pending, ["codex"], sync=True, on_conflict="backup")["transaction"]
    child_code = textwrap.dedent("""
        import os
        import sys
        from pathlib import Path
        import skills_papa.manager as module
        from skills_papa.state import State

        manager = module.Manager(State(Path(sys.argv[1])))
        move = module._move_exact
        def exit_after_first_move(source, destination):
            move(source, destination)
            os._exit(91)
        module._move_exact = exit_after_first_move
        manager.rollback(sys.argv[2], apply=True)
    """)
    child = subprocess.run([sys.executable, "-c", child_code, str(state.home), tx], check=False)
    assert child.returncode == 91
    rollback = next(state.transactions_dir.glob("rollback-*.json")).stem
    assert manager.recover(rollback, apply=True)["apply"]
    assert tree_hash(old) == wanted
    assert pending.name not in state.registry()["skills"]

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import make_skill

from skills_papa import manager as manager_module
from skills_papa.errors import ConflictError
from skills_papa.util import atomic_write_json, read_json, tree_hash


class WorkerInterrupted(BaseException):
    """Leave the on-disk state at the interrupted operation."""


def _interrupted_sync(managed, tmp_path, monkeypatch, *, had_previous):
    state, manager, targets = managed
    source = make_skill(tmp_path / "input", body="New deployment\n")
    pending = state.build_pending_manifest(source)
    manager.apply_register(pending, ["codex"])
    destination = targets["codex"] / pending.name
    if had_previous:
        make_skill(targets["codex"], body="Original deployment\n")
    write = manager_module.atomic_write_json

    def stop_before_completion(path, value):
        if value.get("status") == "completed":
            raise WorkerInterrupted()
        write(path, value)

    with monkeypatch.context() as patch:
        patch.setattr(manager_module, "atomic_write_json", stop_before_completion)
        with pytest.raises(WorkerInterrupted):
            manager.apply_sync(on_conflict="backup")
    (journal_path,) = state.transactions_dir.glob("sync-*.json")
    return destination, journal_path, read_json(journal_path)


def test_recovery_retries_after_retiring_live_tree(managed, tmp_path, monkeypatch):
    state, manager, _ = managed
    destination, journal_path, journal = _interrupted_sync(
        managed, tmp_path, monkeypatch, had_previous=True
    )
    operation = journal["operations"][0]
    stage = Path(operation["stage"])
    backup = Path(operation["backup"])
    installed = tree_hash(destination)
    original = tree_hash(backup)
    move = manager_module._move_exact

    def stop_before_restoring(source, target):
        if source == backup and target == destination:
            raise WorkerInterrupted()
        move(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(manager_module, "_move_exact", stop_before_restoring)
        with pytest.raises(WorkerInterrupted):
            manager.recover(journal_path.stem, apply=True)
    assert not destination.exists()
    assert stage.parent == destination.parent
    assert tree_hash(stage) == installed
    assert tree_hash(backup) == original

    assert manager.recover(journal_path.stem, apply=False)["changes"]
    assert not destination.exists()
    assert manager.recover(journal_path.stem, apply=True)["apply"]
    assert tree_hash(destination) == original
    assert state.registry() == journal["registry_before"]
    assert not stage.exists()


@pytest.mark.parametrize("had_previous", [False, True])
def test_recovery_retries_after_partial_stage_cleanup(
    managed, tmp_path, monkeypatch, had_previous
):
    state, manager, _ = managed
    destination, journal_path, journal = _interrupted_sync(
        managed, tmp_path, monkeypatch, had_previous=had_previous
    )
    operation = journal["operations"][0]
    stage = Path(operation["stage"])
    previous = operation.pop("previous_identity")
    operation["previous_tree_hash"] = previous
    atomic_write_json(journal_path, journal)

    def stop_during_cleanup(path):
        (path / "scripts/run.sh").unlink()
        raise WorkerInterrupted()

    with monkeypatch.context() as patch:
        patch.setattr(manager_module, "_remove_exact", stop_during_cleanup)
        with pytest.raises(WorkerInterrupted):
            manager.recover(journal_path.stem, apply=True)
    assert (stage / "SKILL.md").is_file()
    assert not (stage / "scripts/run.sh").exists()
    if had_previous:
        assert tree_hash(destination) == previous
    else:
        assert not destination.exists()

    assert manager.recover(journal_path.stem, apply=True)["apply"]
    assert not stage.exists()
    assert read_json(journal_path)["status"] == "recovered"
    assert state.registry() == journal["registry_before"]


@pytest.mark.parametrize("kind", ["file", "link"])
def test_sync_rejects_changed_unmanaged_operand_after_staging(
    managed, tmp_path, monkeypatch, kind
):
    state, manager, targets = managed
    pending = state.build_pending_manifest(make_skill(tmp_path / "input"))
    manager.apply_register(pending, ["codex"])
    destination = targets["codex"] / pending.name
    destination.parent.mkdir(parents=True, exist_ok=True)
    first = tmp_path / "first"
    replacement = tmp_path / "replacement"
    if kind == "file":
        destination.write_text("Original file", encoding="utf-8")
    else:
        destination.symlink_to(first)
    before = state.registry()
    stage = manager._stage_skill

    def edit_while_staging(*args):
        result = stage(*args)
        if kind == "file":
            destination.write_text("Concurrent edit", encoding="utf-8")
        else:
            destination.unlink()
            destination.symlink_to(replacement)
        return result

    monkeypatch.setattr(manager, "_stage_skill", edit_while_staging)
    with pytest.raises(ConflictError, match="changed during transaction"):
        manager.apply_sync(on_conflict="backup")
    if kind == "file":
        assert destination.read_text(encoding="utf-8") == "Concurrent edit"
    else:
        assert destination.readlink() == replacement
    assert state.registry() == before

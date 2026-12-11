import py_compile
from pathlib import Path

import pytest
from test_library_invocation import registered_profile

from skills_papa.errors import ConflictError
from skills_papa.library import upgrade_library


def test_bytecode_repair_backs_up_the_exact_tree(managed):
    state, manager, targets, base = registered_profile(managed)
    (base / "helper.py").write_text("value = 42\n")
    upgrade_library(manager, base.name, apply=True)
    deployed = targets["codex"] / base.name
    cache = Path(py_compile.compile(str(deployed / "helper.py"), doraise=True))
    original_bytes = cache.read_bytes()
    status = manager.status()["skills"][0]["deployments"]["codex"]
    assert status["drift_kind"] == "extra-python-bytecode"
    assert any("extra Python bytecode only" in s for s in manager.doctor()["errors"])

    untracked = deployed / "untracked.txt"
    untracked.write_text("preserve my edit")
    with pytest.raises(ConflictError):
        upgrade_library(manager, base.name)
    untracked.unlink()
    preview = upgrade_library(manager, base.name)
    assert [c["target"] for c in preview["changes"]] == ["codex"]
    assert "extra Python bytecode" in preview["changes"][0]["detail"]
    assert cache.exists()
    tx = upgrade_library(manager, base.name, apply=True)["transaction"]
    backup = state.backups_dir / tx / "codex" / base.name / cache.relative_to(deployed)
    assert backup.read_bytes() == original_bytes
    assert not cache.exists()
    assert manager.doctor()["ok"]


def test_status_reads_each_drifted_deployment_file_once(managed, monkeypatch):
    from collections import Counter

    from skills_papa import util

    _state, manager, targets, base = registered_profile(managed)
    (base / "helper.py").write_text("value = 42\n")
    upgrade_library(manager, base.name, apply=True)
    deployed = targets["codex"] / base.name
    py_compile.compile(str(deployed / "helper.py"), doraise=True)
    reads = Counter()
    original_hash = util.sha256_file

    def count_reads(path):
        if path.is_relative_to(deployed):
            reads[path] += 1
        return original_hash(path)

    monkeypatch.setattr(util, "sha256_file", count_reads)
    record = manager.status()["skills"][0]["deployments"]["codex"]
    assert record["drift_kind"] == "extra-python-bytecode"
    assert reads == {path: 1 for path in deployed.rglob("*") if path.is_file()}

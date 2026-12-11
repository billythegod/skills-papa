import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import make_skill
from test_cli import invoke

from skills_papa import binding_import, bindings
from skills_papa.errors import ConflictError, ValidationError
from skills_papa.manager import Manager
from skills_papa.scopes import enroll, select
from skills_papa.state import State
from skills_papa.util import atomic_write_json, tree_hash


def call(state, verb, ident=None, *, path=None, apply=False, fingerprint=None, revision=None):
    return bindings.run(state, SimpleNamespace(verb=verb, identifier=ident, path=path, target="cindy",
                        source_owner="local", source_root=None, expect_revision=revision,
                        expect_fingerprint=fingerprint, apply=apply))


@pytest.fixture
def engines(tmp_path, monkeypatch):
    home = tmp_path / "user"
    monkeypatch.setenv("HOME", str(home))
    state = State(tmp_path / "main")
    manager = Manager(state)
    manager.init(apply=True, target_overrides={"cindy": str(home / "skillhub")})
    for name in ("alpha", "beta"):
        source = make_skill(tmp_path / "sources", name)
        manager.apply_register(state.build_pending_manifest(source), ["claude", "codex"], sync=True)
    return state, home


def test_import_preview_idempotency_selective_rollback_and_activation(engines):
    state, home = engines
    prefs = bindings._prefs_path()
    atomic_write_json(prefs, {"theme": {"color": "blue"}})
    prefs_before = prefs.read_bytes()
    roots = {e: home / root for e, root in binding_import.ENGINE_ROOTS.items()}
    src = roots["claude"] / "alpha"
    existing = call(state, "adopt", src.name, path=src, apply=True)
    unmanaged = make_skill(roots["codex"], "unmanaged")
    protected = make_skill(roots["codex"] / ".system", "vendor-skill")
    extra = make_skill(home / "skillhub", "user-skill")
    call(state, "adopt", extra.name, path=extra, apply=True)
    registry = state.registry_path.read_bytes()
    catalog = (state.home / "bindings.json").read_bytes()
    before = {p: (tree_hash(p), p.stat().st_ino) for p in [unmanaged, protected, extra, src]}
    cli = invoke(Path(__file__).parents[1], "--home", state.home, "binding", "import-engines", "--target", "cindy")
    assert cli.returncode == 0, cli.stdout
    plan = json.loads(cli.stdout)
    assert plan["counts"] == {"added": 3, "existing": 1, "eligible": 4, "registered": 4, "skipped": 0}
    assert (state.home / "bindings.json").read_bytes() == catalog
    with pytest.raises(ConflictError):
        call(state, "import-engines", apply=True, fingerprint="old")
    # Metadata-only commits do not take Cindy's preference lock.
    lock = prefs.with_name(prefs.name + ".lock")
    lock.touch()
    applied = call(state, "import-engines", apply=True, fingerprint=plan["fingerprint"], revision=plan["revision"])
    assert lock.is_file() and prefs.read_bytes() == prefs_before
    lock.unlink()
    assert state.registry_path.read_bytes() == registry
    assert before == {p: (tree_hash(p), p.stat().st_ino) for p in before}
    assert not call(state, "import-engines", apply=True)["transaction"]
    entries = call(state, "list")["bindings"]
    assert len(entries) == 5 and all(r["valid"] for r in entries)
    touched = next(r for r in entries if r["name"] == "beta" and r.get("sourceEngine") == "codex")
    switch = call(state, "disable", touched["id"], apply=True)
    after_switch = prefs.read_bytes()
    undo = call(state, "rollback", applied["transaction"], apply=True)
    assert [r["id"] for r in undo["retained"]] == [touched["id"]]
    assert len(undo["changes"]) == 2 and prefs.read_bytes() == after_switch
    remaining = call(state, "list")["bindings"]
    assert {r["name"] for r in remaining} == {"alpha", "beta", "user-skill"}
    assert next(r for r in remaining if r["id"] == existing["binding"]["id"])["owner"] == "local"
    call(state, "rollback", switch["transaction"], apply=True)
    assert next(r for r in call(state, "list")["bindings"] if r["id"] == touched["id"])["enabled"]


def test_missing_drifted_or_relocated_deployments_and_project_scope(engines, tmp_path):
    state, home = engines
    missing = home / ".codex/skills/alpha"
    missing.rename(missing.with_name("retired-alpha"))
    script = home / ".codex/skills/beta/scripts/run.sh"
    script.chmod(0o755)
    script.write_text("new local contents")
    report = call(state, "import-engines")
    assert report["counts"]["added"] == 2 and report["counts"]["skipped"] == 2
    assert {r["engine"] for r in report["skipped"]} == {"codex"}
    project = tmp_path / "workspace"
    root = project / ".claude/skills"
    root.mkdir(parents=True)
    enroll(state, project, {"cindy": str(root)}, True, "cindy", root)
    with pytest.raises(ValidationError, match="user scope"):
        call(select(state, project, "cindy", root), "import-engines", apply=True)
    assert not (state.home / "bindings.json").exists()


@pytest.mark.parametrize("fail_at", ["catalog", "receipt"])
def test_batch_recovery_commit_and_rollback(engines, monkeypatch, fail_at):
    state, _ = engines
    real = binding_import.atomic_write_json

    def interrupt(path, data):
        if (path.name == "bindings.json" and fail_at == "catalog"
                or data.get("status") == "completed" and fail_at == "receipt"):
            raise OSError("simulated interruption")
        real(path, data)

    with monkeypatch.context() as env:
        env.setattr(binding_import, "atomic_write_json", interrupt)
        with pytest.raises(OSError):
            call(state, "import-engines", apply=True)
    tx = call(state, "list")["unfinished"][0]
    assert call(state, "recover", tx)["status"] == "ready"
    recovered = call(state, "recover", tx, apply=True)
    assert recovered["status"] == "completed"
    assert len(call(state, "list")["bindings"]) == 4
    with monkeypatch.context() as env:
        env.setattr(binding_import, "atomic_write_json", interrupt)
        with pytest.raises(OSError):
            call(state, "rollback", tx, apply=True)
    undo = call(state, "list")["unfinished"][0]
    assert call(state, "recover", undo, apply=True)["status"] == "completed"
    assert not call(state, "list")["bindings"]
    assert not bindings._prefs_path().exists()

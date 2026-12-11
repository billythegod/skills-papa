import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import make_skill

from skills_papa import bindings
from skills_papa.adoption import adopt
from skills_papa.errors import ConflictError, ValidationError
from skills_papa.manager import Manager
from skills_papa.scopes import enroll, select
from skills_papa.state import State
from skills_papa.util import atomic_write_json, tree_hash


def call(state, verb, identifier=None, *, path=None, source_root=None, apply=False, fingerprint=None):
    args = SimpleNamespace(verb=verb, identifier=identifier, path=path, target="cindy",
                           source_owner="local", source_root=source_root, expect_revision=None,
                           expect_fingerprint=fingerprint, apply=apply)
    return bindings.run(state, args)


@pytest.fixture
def scoped_links(tmp_path, monkeypatch):
    home = tmp_path / "user"
    monkeypatch.setenv("HOME", str(home))
    main = State(tmp_path / "main")
    Manager(main).init(apply=True, target_overrides={"cindy": str(home / "cindy-skills")})
    prefs = home / "Library/Application Support/Cindy/skillhub/activation-preferences.json"
    prefs.parent.mkdir(parents=True)
    atomic_write_json(prefs, {"unrelated": {"enabled": True}, "disabledPaths": ["/unrelated/b", "/unrelated/a"]})
    records = []
    for project in (tmp_path / "one", tmp_path / "two"):
        root = project / ".claude/skills"
        root.mkdir(parents=True)
        source = make_skill(project / ".installer/skills", "local-skill", body=f"{project.name}\n")
        link = root / source.name
        link.symlink_to(source, target_is_directory=True)
        enroll(main, project, {"cindy": str(root)}, True, "cindy", root)
        state = select(main, project, "cindy", root)
        records.append((state, link, source))
    return main, prefs, records


def test_activation_scope_fingerprint_and_regular_ownership(scoped_links):
    _main, prefs, [(a, link, source), (b, other, remote)] = scoped_links
    initial_prefs = prefs.read_bytes()
    initial_tree = tree_hash(source)
    with pytest.raises(ValidationError):
        call(a, "adopt", other.name, path=other, apply=True)
    preview = call(a, "adopt", link.name, path=link)
    assert prefs.read_bytes() == initial_prefs and not (a.home / "bindings.json").exists()
    row = call(a, "adopt", link.name, path=link, apply=True, fingerprint=preview["fingerprint"])
    ident = row["binding"]["id"]
    second = call(b, "adopt", other.name, path=other, apply=True)["binding"]
    assert ident != second["id"]
    plan = call(a, "disable", ident)
    src = source / "SKILL.md"
    src.write_text(src.read_text() + "Owner revision.\n")
    with pytest.raises(ConflictError):
        call(a, "disable", ident, apply=True, fingerprint=plan["fingerprint"])
    assert prefs.read_bytes() == initial_prefs
    update = call(a, "disable", ident, apply=True)
    after = json.loads(prefs.read_text())
    assert after["disabledPaths"] == ["/unrelated/b", "/unrelated/a", str(source)]
    assert after["unrelated"] == {"enabled": True}
    assert call(b, "list")["bindings"][0]["enabled"] and not call(a, "list")["bindings"][0]["enabled"]
    assert link.is_symlink() and tree_hash(source) != initial_tree and remote.is_dir()
    with pytest.raises(ConflictError):
        Manager(a).apply_register(a.build_pending_manifest(source), ["cindy"], sync=True, on_conflict="backup")
    call(a, "rollback", update["transaction"], apply=True)
    assert call(a, "list")["bindings"][0]["enabled"] and link.is_symlink()
    assert json.loads(prefs.read_text())["disabledPaths"] == ["/unrelated/b", "/unrelated/a"]
    call(a, "rollback", row["transaction"], apply=True)
    assert call(a, "list")["bindings"] == []


def test_interrupted_activation_recovers_only_its_own_preimage(scoped_links, monkeypatch):
    _, prefs, [(state, link, source), _] = scoped_links
    row = call(state, "adopt", link.name, path=link, apply=True)
    ident = row["binding"]["id"]
    original = bindings.atomic_write_json

    def simulate_stop(path, value):
        if path == state.home / "bindings.json":
            raise OSError("paused before catalog commit")
        original(path, value)

    with monkeypatch.context() as env:
        env.setattr(bindings, "atomic_write_json", simulate_stop)
        with pytest.raises(OSError, match="before catalog"):
            call(state, "disable", ident, apply=True)
    assert str(source) in json.loads(prefs.read_text())["disabledPaths"]
    receipts = [p for p in (state.home / "binding-transactions").glob("*.json")
                if json.loads(p.read_text())["status"] == "applying"]
    assert len(receipts) == 1
    with pytest.raises(ConflictError):
        call(state, "enable", ident, apply=True)
    recovered = call(state, "recover", receipts[0].stem, apply=True)
    assert recovered["transaction"] == receipts[0].stem and not call(state, "list")["bindings"][0]["enabled"]
    call(state, "rollback", recovered["transaction"], apply=True)
    assert call(state, "list")["bindings"][0]["enabled"] and link.is_symlink()


def test_native_lock_and_user_directory_owner(scoped_links, monkeypatch):
    main, prefs, _ = scoped_links
    manager = Manager(main)
    directory = make_skill(main.target_specs()["cindy"].root)
    entry = adopt(manager, directory.name, "cindy", apply=True)
    with pytest.raises(ConflictError):
        call(main, "adopt", directory.name, path=directory, apply=True)
    manager.rollback(entry["transaction"], apply=True)
    row = call(main, "adopt", directory.name, path=directory, apply=True)
    ident = row["binding"]["id"]
    native_lock = prefs.with_name(prefs.name + ".lock")
    native_lock.write_text("Cindy lock already held")
    with monkeypatch.context() as env:
        moments = iter((0, 5))
        env.setattr(bindings.time, "monotonic", lambda: next(moments))
        with pytest.raises(ConflictError):
            call(main, "disable", ident, apply=True)
    assert native_lock.read_text() == "Cindy lock already held"
    assert call(main, "list")["bindings"][0]["enabled"]


def test_user_authoring_source_requires_its_exact_explicit_binding(scoped_links):
    main, prefs, _ = scoped_links
    package = make_skill(Path.home() / "projects", "authoring-skill")
    entry = main.target_specs()["cindy"].root / package.name
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.symlink_to(package, target_is_directory=True)
    unchanged = prefs.read_bytes()
    with pytest.raises(ValidationError, match="source-root"):
        call(main, "adopt", package.name, path=entry)
    with pytest.raises(ValidationError, match="exact"):
        call(main, "adopt", package.name, path=entry, source_root=package.parent)
    result = call(main, "adopt", package.name, path=entry, source_root=package, apply=True)
    assert result["binding"]["approvedSource"] == str(package)
    assert prefs.read_bytes() == unchanged and entry.is_symlink()
    assert call(main, "list")["bindings"][0]["valid"]


def test_status_and_doctor_report_bindings_without_counting_deployments(scoped_links):
    main, _, [(state, link, source), _] = scoped_links
    assert "binding_count" not in Manager(main).status()
    call(state, "adopt", link.name, path=link, apply=True)
    manager = Manager(state)
    status, doctor = manager.status(), manager.doctor()
    assert status["count"] == doctor["checked_skills"] == 0
    assert status["binding_count"] == doctor["binding_count"] == 1 and doctor["ok"]
    assert status["bindings"][0]["enabled"] and doctor["binding_errors"] == []
    link.unlink()
    assert source.is_dir()
    status, doctor = manager.status(), manager.doctor()
    assert status["invalid_binding_count"] == doctor["invalid_binding_count"] == 1
    assert not doctor["ok"] and doctor["binding_errors"][0] in doctor["errors"]
    assert status["bindings"][0]["invalid_reason"] and status["count"] == 0

import json
from pathlib import Path

from conftest import make_skill
from test_cli import invoke
from test_library_invocation import registered_profile

from skills_papa.adoption import adopt
from skills_papa.cli import _upgrade_one
from skills_papa.library import upgrade_library
from skills_papa.util import tree_hash


def cli(main, *args, error=None):
    result = invoke(Path(__file__).parents[1], "--home", main, *args)
    data = json.loads(result.stdout)
    if error:
        assert result.returncode != 0 and error in data["error"]["message"], data
    else:
        assert result.returncode == 0, data
    return data


def test_project_collisions_preview_upgrade_disable_rollback_and_scope_guards(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    main = tmp_path / "state"
    a, b = tmp_path / "A", tmp_path / "B"
    roots = [(a, "workbuddy", a / ".workbuddy/skills"), (b, "workbuddy", b / ".workbuddy/skills"),
             (a, "cindy", a / ".agents/skills"), (a, "cindy", a / ".claude/skills")]
    name = "same-name"
    cli(main, "init", "--apply")
    assert not set(cli(main, "scopes")["scopes"][0]["targets"]).intersection({"workbuddy", "cindy"})
    user_revision = (main / "registry.json").read_bytes()
    for index, (project, host, root) in enumerate(roots):
        directory = make_skill(root, name=name, body=f"independent {index}\n")
        (directory / "empty").mkdir(mode=0o750)
        directory.chmod(0o751)
        file = directory / "SKILL.md"
        file.chmod(0o640)
        before = (file.read_bytes(), file.stat().st_ino, file.stat().st_mode)
        scope = ["--project", project, "--host", host, "--root", root]
        plan = cli(main, *scope, "init", "--target", f"{host}={root}")
        assert not Path(plan["state_home"]).exists()
        cli(main, *scope, "init", "--target", f"{host}={root}", "--apply")
        preview = cli(main, *scope, "adopt", name, "--target", host)
        source = Path(preview["origin"]["path"])
        assert not source.exists()
        cli(main, *scope, "adopt", name, "--target", host, "--apply",
            "--expect-path", preview["path_fingerprint"], "--expect-revision", preview["registry_revision"])
        assert before == (file.read_bytes(), file.stat().st_ino, file.stat().st_mode)
        assert tree_hash(source) == tree_hash(directory)
        assert cli(main, *scope, "sync", name, "--apply")["changes"] == []
        assert cli(main, *scope, "upgrade", "--all")["counts"]["current"] == 1
        assert cli(main, *scope, "doctor")["ok"]
    assert len(cli(main, "scopes")["scopes"]) == 5
    assert (main / "registry.json").read_bytes() == user_revision
    cli(main, "--project", a, "upgrade", name, error="ambiguous")
    cli(main, "--project", a, "sync", name, "--target", "cindy", error="ambiguous")
    cli(main, "--project", tmp_path / "unknown", "audit", error="no enrolled")
    cli(main, "--project", a, "init", "--target", f"workbuddy={b}/.workbuddy/skills", error="inside the project")
    cli(main, "--project", a, "init", "--target", f"cindy={a}/.workbuddy/skills", error="another scope")
    host, root = roots[0][1:]
    selected = ["--project", a, "--host", host]
    d = root / name
    before = tree_hash(d)
    source = Path(cli(main, *selected, "status")["skills"][0]["origin"]["path"])
    (source / "SKILL.md").write_bytes((source / "SKILL.md").read_bytes() + b"New text.")
    change = cli(main, *selected, "upgrade", name, "--apply")
    assert tree_hash(d) == tree_hash(source) != before and (d / "SKILL.md").stat().st_mode & 0o777 == 0o640
    cli(main, "--project", b, "rollback", change["transaction"], "--apply", error="not found")
    cli(main, *selected, "rollback", change["transaction"], "--apply")
    assert tree_hash(d) == before
    disable = cli(main, *selected, "disable", name, "--target", host, "--apply")
    assert not d.exists() and source.is_dir()
    cli(main, *selected, "rollback", disable["transaction"], "--apply")
    assert tree_hash(d) == before
    cli(main, *selected, "disable", name, "--target", host, "--apply")
    cli(main, *selected, "enable", name, "--target", host, "--apply")
    assert tree_hash(d) == before
    assert d.stat().st_mode & 0o777 == 0o751 and (d / "empty").stat().st_mode & 0o777 == 0o750
    other = roots[1][2] / name
    assert (other / "SKILL.md").read_text().endswith("independent 1\n")
    (d / "SKILL.md").write_text("local edit")
    for args in (("sync", name), ("upgrade", name), ("disable", name, "--target", host), ("remove", name)):
        cli(main, *selected, *args, "--apply", error="changed outside")
    assert (d / "SKILL.md").read_text() == "local edit"
    retired = root.with_name("saved")
    root.rename(retired)
    root.symlink_to(roots[1][2], target_is_directory=True)
    cli(main, *selected, "sync", "--apply", error="moved outside")
    assert cli(main, "--project", b, "doctor")["ok"]


def test_adopt_library_host_variant_upgrades_independently(managed):
    state, manager, targets, base = registered_profile(managed)
    name = base.name
    native = make_skill(targets["workbuddy"], name, body="Local host copy.\n")
    bytecode = native / "scripts/__pycache__/script.pyc"
    bytecode.parent.mkdir()
    bytecode.write_bytes(b"existing opaque file")
    (native / "SKILL.md").chmod(0o600)
    content = tree_hash(native)
    before = state.registry()
    plan = adopt(manager, name, "workbuddy", apply=True)
    assert tree_hash(native) == content
    manager.rollback(plan["transaction"], apply=True)
    assert state.registry()["skills"] == before["skills"] and tree_hash(native) == content
    plan = adopt(manager, name, "workbuddy", apply=True)
    assert manager.plan_sync([name])["changes"] == []
    assert upgrade_library(manager, name)["status"] == "current"
    work = Path(plan["origin"]["path"])
    (work / "SKILL.md").write_text((work / "SKILL.md").read_text() + "Native only\n")
    tx = upgrade_library(manager, name, apply=True)["transaction"]
    assert tree_hash(native) == tree_hash(work)
    assert not (targets["universal"] / name / "SKILL.md").read_text().endswith("Native only\n")
    assert manager.doctor()["ok"]
    manager.rollback(tx, apply=True)
    assert tree_hash(native) == content
    manager.set_enabled(name, "workbuddy", False, apply=True)
    manager.set_enabled(name, "workbuddy", True, apply=True)
    assert tree_hash(native) == content and bytecode.read_bytes() == b"existing opaque file"


def test_same_name_host_source_with_regular_local_origin(managed, tmp_path):
    state, manager, targets = managed
    base = make_skill(tmp_path / "origin")
    manager.apply_register(state.build_pending_manifest(base), ["codex"], sync=True)
    native = make_skill(targets["cindy"], base.name, body="Cindy copy")
    local = Path(adopt(manager, base.name, "cindy", apply=True)["origin"]["path"])
    original = tree_hash(native)
    file = local / "SKILL.md"
    file.write_text(file.read_text() + "\nCindy update")
    (base / "SKILL.md").write_text((base / "SKILL.md").read_text() + "\nCommon update")
    tx = _upgrade_one(state, manager, base.name, source_override=None, subdir_override=None,
                      fetcher_override=None, on_conflict="error", apply=True)["transaction"]
    assert tree_hash(native) == tree_hash(local)
    assert (targets["codex"] / base.name / "SKILL.md").read_text().endswith("Common update")
    manager.rollback(tx, apply=True)
    assert tree_hash(native) == original

import os
import shutil
from pathlib import Path

from conftest import make_skill
from test_native_scopes import cli

from skills_papa.util import tree_hash


def guards(plan):
    return ["--expect-source", plan["source_fingerprint"], "--expect-path", plan["path_fingerprint"],
            "--expect-destination", plan["destination"], "--expect-revision", plan["registry_revision"]]


def test_one_project_root_many_readers_offline_restore(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    main = tmp_path / "state"
    cli(main, "init", "--apply")
    user_registry = (main / "registry.json").read_bytes()
    project = tmp_path / "project"
    project.mkdir()
    root = project / ".agents/skills"
    source = make_skill(tmp_path / "source", extra_frontmatter="disable-model-invocation: true\n")
    (source / "empty").mkdir(mode=0o750)
    supplied = tmp_path / "source-link"
    supplied.symlink_to(source)
    cmd = ["--project", project, "--host", "codex", "--root", root, "deploy-local", supplied,
           "--target", "codex", "--reader", "opencode"]
    info = cli(main, "inspect-local", supplied)
    preview = cli(main, *cmd)
    assert preview["source_fingerprint"] == info["source_fingerprint"]
    assert preview["scope_enrollment"]["readers"] == ["codex", "opencode"]
    assert not (main / "projects").exists() and not root.exists()
    cli(main, *cmd, "--expect-source", "bad", "--apply", error="changed since preview")
    assert not root.exists() and not (main / "projects").exists()
    receipt = cli(main, *cmd, *guards(preview), "--apply")
    path = root / source.name
    original = tree_hash(path)
    assert (path / "empty").stat().st_mode & 0o777 == 0o750
    assert (path / "SKILL.md").read_bytes() == (source / "SKILL.md").read_bytes()
    assert "allow_implicit_invocation: false" in (path / "agents/openai.yaml").read_text()
    assert not (source / "agents").exists()
    scopes = cli(main, "scopes")["scopes"]
    assert len(scopes) == 2 and scopes[1]["targets"] == {"codex": str(root)}
    alias = ["--project", project, "--host", "opencode", "--root", root]
    same = cli(main, *alias, "deploy-local", source, "--target", "opencode", "--apply")
    assert same["changes"] == [] and same["target"] == "codex" and same["transaction"] is None
    cli(main, "--project", project, "init", "--target", f"opencode={root}", error="another scope")
    storage = Path(scopes[1]["state_home"]) / "registry.json"
    assert (main / "registry.json").read_bytes() == user_registry
    cli(main, *alias, "rollback", receipt["transaction"], "--apply")
    assert not path.exists() and source.exists()
    receipt = cli(main, *cmd, "--apply")
    cli(main, *alias, "disable", source.name, "--target", "opencode", "--apply")
    shutil.rmtree(source)
    cli(main, *alias, "enable", source.name, "--target", "opencode", "--apply")
    assert tree_hash(path) == original
    assert cli(main, *alias, "upgrade", source.name)["status"] == "current"
    assert cli(main, *alias, "doctor")["ok"]
    assert storage.exists()


def test_target_variants_preserve_authority_conflicts_and_native_modes(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    main = tmp_path / "state"
    pi = tmp_path / "pi"
    zcode = tmp_path / "zcode"
    cli(main, "init", "--target", f"pi={pi}", "--target", f"zcode={zcode}", "--apply")
    sources = [make_skill(tmp_path / f"src-{index}", body=f"Version {index}\n") for index in range(3)]
    name = sources[0].name
    cli(main, "deploy-local", sources[0], "--target", "pi", "--apply")
    first = tree_hash(pi / name)
    installed = zcode / name
    shutil.copytree(sources[1], installed)
    (installed / "SKILL.md").chmod(0o444)
    inode = (installed / "SKILL.md").stat().st_ino
    preview = cli(main, "deploy-local", sources[1], "--target", "zcode")
    os.chmod(installed, 0o700)
    cli(main, "deploy-local", sources[1], "--target", "zcode", *guards(preview), "--apply", error="changed since preview")
    receipt = cli(main, "deploy-local", sources[1], "--target", "zcode", "--apply")
    assert receipt["status"] == "adopt-identical" and (installed / "SKILL.md").stat().st_ino == inode
    cli(main, "deploy-local", sources[2], "--target", "zcode", "--apply", error="different registered variant")
    assert tree_hash(pi / name) == first
    assert cli(main, "deploy-local", sources[1], "--target", "zcode")["changes"] == []
    cli(main, "rollback", receipt["transaction"], "--apply")
    assert (installed / "SKILL.md").stat().st_ino == inode and tree_hash(pi / name) == first
    variant = cli(main, "deploy-local", sources[1], "--target", "zcode", "--apply")
    (sources[1] / "SKILL.md").write_text((sources[1] / "SKILL.md").read_text() + "Updated")
    cli(main, "deploy-local", sources[1], "--target", "zcode", "--apply")
    assert (installed / "SKILL.md").read_text().endswith("Updated") and tree_hash(pi / name) == first
    assert cli(main, "sync", name)["changes"] == []
    cli(main, "rollback", variant["transaction"], error="out-of-order")


def test_external_links_and_old_cindy_root_keep_their_owner(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    main = tmp_path / "state"
    pi = tmp_path / "pi"
    cli(main, "init", "--target", f"pi={pi}", "--apply")
    project = tmp_path / "project"
    project.mkdir()
    root = project / ".agents/skills"
    scope = ["--project", project, "--host", "cindy", "--root", root]
    before = cli(main, *scope, "init", "--target", f"cindy={root}", "--apply")
    record = cli(main, *scope, "init", "--target", f"cindy={root}", "--reader", "codex", "--apply")
    assert record["state_home"] == before["state_home"]
    assert cli(main, *scope, "binding", "list", "--target", "cindy")["binding_count"] == 0
    source = make_skill(tmp_path / "source")
    other = make_skill(tmp_path / "other", body="Another variant")
    pi.mkdir()
    path = pi / source.name
    path.symlink_to(source)
    registry = (main / "registry.json").read_bytes()
    result = cli(main, "deploy-local", source, "--target", "pi", "--apply")
    assert result["managed"] and result["status"] == "adopt-link" and result["changes"]
    assert cli(main, "status")["native_link_count"] == 1
    repeated = cli(main, "deploy-local", source, "--target", "pi", "--apply")
    assert repeated["status"] == "external-link" and repeated["link_authority"] == "native-link"
    cli(main, "native-link", "rollback", result["transaction"], "--target", "pi", "--apply")
    assert cli(main, "status")["native_link_count"] == 0
    cli(main, "deploy-local", other, "--target", "pi", "--apply", error="external discovery link")
    assert path.is_symlink() and (main / "registry.json").read_bytes() == registry
    (project / ".kiro").mkdir()
    cli(main, "--project", project, "init", "--target", f"pi={project}/.kiro/skills", error="inside the project")


def test_multiple_targets_undo_only_in_reverse_order(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    main = tmp_path / "state"
    cli(main, "init", "--apply")
    source = make_skill(tmp_path / "source")
    txs = [cli(main, "deploy-local", source, "--target", host, "--apply")["transaction"]
           for host in ("claude", "codex", "opencode")]
    cli(main, "rollback", txs[0], error="out-of-order")
    cli(main, "rollback", txs[2], "--apply")
    cli(main, "rollback", txs[0], error="out-of-order")
    cli(main, "rollback", txs[1], "--apply")
    cli(main, "rollback", txs[0], "--apply")
    assert cli(main, "status")["skills"] == [] and source.exists()


def test_library_profile_keeps_canonical_and_prepared_variant(managed, tmp_path):
    from test_library_invocation import registered_profile

    from skills_papa.library import upgrade_library
    state, manager, roots, base = registered_profile(managed)
    before = state.registry()["skills"][base.name]
    source = make_skill(tmp_path / "isolated", body="Local distinct variant")
    cli(state.home, "deploy-local", source, "--target", "claude", error="different registered variant")
    cli(state.home, "deploy-local", source, "--target", "zcode", "--apply")
    after = state.registry()["skills"][base.name]
    assert after["origin"] == before["origin"] and after["manifest"] == before["manifest"]
    assert after["target_manifests"]["claude"] == before["target_manifests"]["claude"]
    shutil.rmtree(source)
    assert upgrade_library(manager, base.name)["changes"] == []
    assert manager.doctor()["ok"] and (roots["zcode"] / base.name).is_dir()


def test_same_global_physical_root_cannot_have_two_writers(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    shared = tmp_path / "shared"
    alias = tmp_path / "alias"
    shared.mkdir()
    alias.symlink_to(shared)
    main = tmp_path / "state"
    cli(main, "init", "--target", f"codex={shared}", "--target", f"claude={alias}",
        "--apply", error="overlaps")
    assert not main.exists()


def test_invocation_override_adds_and_removes_only_managed_sidecar(tmp_path, monkeypatch):
    import json

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    main = tmp_path / "state"
    cli(main, "init", "--apply")
    source = make_skill(tmp_path / "source")
    receipt = cli(main, "deploy-local", source, "--target", "codex", "--apply")
    target = Path(receipt["destination"])
    policy = tmp_path / "policy.json"
    for mode in ("manual", "inherit"):
        policy.write_text(json.dumps({"codex": {source.name: mode}}))
        cli(main, "invocation", policy, "--apply")
        assert (target / "agents/openai.yaml").exists() == (mode == "manual")
        assert cli(main, "doctor")["ok"] and cli(main, "sync", source.name)["changes"] == []
        assert cli(main, "deploy-local", source, "--target", "codex")["changes"] == []
    assert not (source / "agents").exists() and tree_hash(source) == tree_hash(target)


def test_cross_host_restrictions_keep_body_modes_and_roundtrip(tmp_path, monkeypatch):
    import yaml

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    main, pi = tmp_path / "state", tmp_path / "pi"
    cli(main, "init", "--target", f"pi={pi}", "--apply")
    body = "\n\n# Notes\n\nDo the work.\n"
    src = make_skill(tmp_path / "source", body=body)
    sidecar = src / "agents/openai.yaml"
    sidecar.parent.mkdir()
    sidecar.write_text("policy:\n  allow_implicit_invocation: false\n")
    original = tree_hash(src)
    for host in ("claude", "opencode", "pi"):
        args = ["deploy-local", src, "--target", host]
        plan = cli(main, *args)
        assert plan["policy_translation"]["status"] == "translated"
        assert plan["policy_translation"]["target_mode"] == "manual"
        rec = cli(main, *args, *guards(plan), "--apply")
        path = Path(rec["destination"])
        content = (path / "SKILL.md").read_text()
        assert content.endswith("---\n" + body)
        front = yaml.safe_load(content.split("---\n")[1])
        assert front["disable-model-invocation"] is True
        if host == "opencode":
            assert front["metadata"]["opencode/autoinvoke"] == "false"
        assert (path / "scripts/run.sh").stat().st_mode == (src / "scripts/run.sh").stat().st_mode
        assert not cli(main, *args)["changes"] and not cli(main, "sync", src.name)["changes"]
    cli(main, "deploy-local", src, "--target", "kiro", "--apply", error="cannot enforce")
    assert tree_hash(src) == original and not (tmp_path / "home/.kiro/skills" / src.name).exists()
    ws = tmp_path / "project"
    native = ws / ".agents/skills"
    directory = make_skill(native, body=body, extra_frontmatter="disable-model-invocation: true\n")
    ino = (directory / "SKILL.md").stat().st_ino
    result = cli(main, "--project", ws, "--host", "codex", "--root", native,
                 "deploy-local", directory, "--target", "codex", "--apply")
    assert result["status"] == "adopt-identical" and result["policy_translation"]["status"] == "in-place"
    assert result["policy_translation"]["target_mode"] == "auto"
    assert not (directory / "agents").exists() and (directory / "SKILL.md").stat().st_ino == ino


def test_engine_targets_preserve_independent_paths_and_invocation(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    main = tmp_path / "state"
    roots = {host: tmp_path / "homes" / host / "skills"
             for host in ("pi", "cindy-pi", "codex", "cindy-codex")}
    targets = [arg for host, root in roots.items() for arg in ("--target", f"{host}={root}")]
    cli(main, "init", *targets, "--apply")
    source = make_skill(tmp_path / "source", extra_frontmatter="disable-model-invocation: true\n")
    for host in ("cindy-codex", "cindy-pi"):
        args = ["deploy-local", source, "--target", host]
        plan = cli(main, *args)
        assert plan["policy_translation"]["target_mode"] == "manual"
        receipt = cli(main, *args, *guards(plan), "--apply")
        assert Path(receipt["destination"]) == roots[host] / source.name
        if host == "cindy-codex":
            assert "allow_implicit_invocation: false" in (roots[host] / source.name / "agents/openai.yaml").read_text()
        assert not (roots["codex"] / source.name).exists()
        assert not (roots["pi"] / source.name).exists()
        assert cli(main, "doctor")["ok"]
        cli(main, "rollback", receipt["transaction"], "--apply")
        assert not (roots[host] / source.name).exists()


def test_native_project_engine_targets_and_readers(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    main = tmp_path / "state"
    cli(main, "init", "--apply")
    project = tmp_path / "project"
    project.mkdir()
    source = make_skill(tmp_path / "source")
    for host, reader, subdir in (("pi", "cindy-pi", ".pi/skills"), ("zcode", "eworkcode", ".zcode/skills"),
                                 ("cindy-codex", "codex", ".codex/skills")):
        project_root = project / subdir
        args = ["--project", project, "--host", host, "--root", project_root]
        receipt = cli(main, *args, "deploy-local", source, "--target", host, "--reader", reader, "--apply")
        assert Path(receipt["destination"]) == project_root / source.name
        assert not cli(main, "--project", project, "--host", reader, "--root", project_root,
                       "deploy-local", source, "--target", reader)["changes"]
        cli(main, *args, "rollback", receipt["transaction"], "--apply")


def test_disclosed_readers_persist_in_the_skill_without_changing_scope(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    main = tmp_path / "state"
    cli(main, "init", "--apply")
    project = tmp_path / "project"
    project.mkdir()
    root = project / ".agents/skills"
    args = ["--project", project, "--host", "codex", "--root", root]
    cli(main, *args, "init", "--target", f"codex={root}", "--apply")
    original = cli(main, "scopes")["scopes"]
    source = make_skill(tmp_path / "input", extra_frontmatter="disable-model-invocation: true\n")
    action = ["deploy-local", source, "--target", "codex"]
    cli(main, *args, *action, "--reader", "kiro", error="cannot enforce")
    receipt = cli(main, *args, *action, "--reader", "cindy-codex", "--apply")
    assert {r["target"] for r in receipt["policy_translation"]["readers"]} == {"codex", "cindy-codex"}
    assert cli(main, "scopes")["scopes"] == original
    user_plan = cli(main, *action, "--reader", "cindy", "--reader", "cindy-codex")
    assert user_plan["policy_translation"]["target_mode"] == "manual"
    repeat = cli(main, *args, *action)
    assert repeat["changes"] == [] and len(repeat["policy_translation"]["readers"]) == 2
    cli(main, *action, "--reader", "kiro", error="cannot enforce")

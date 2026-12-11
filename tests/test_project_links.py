import json
import os
from pathlib import Path

import pytest
from conftest import make_skill
from test_native_scopes import cli

from skills_papa.util import tree_hash


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    main = tmp_path / "state"
    cli(main, "init", "--apply")
    workspace = tmp_path / "active"
    root = workspace / ".agents/skills"
    root.mkdir(parents=True)
    owner = ["--project", workspace, "--root", root, "--host", "codex"]
    scope = cli(main, *owner, "init", "--target", f"codex={root}", "--reader", "opencode", "--apply")
    alias = ["--project", workspace, "--root", root, "--host", "opencode"]
    return main, workspace, root, alias, Path(scope["state_home"])


def test_per_item_rollback_checks_head_even_when_an_old_value_reappears(project):
    main, workspace, root, scope, _ = project
    source = make_skill(workspace / "sources")
    unrelated = make_skill(workspace / "sources", name="another")
    for item in (source, unrelated):
        (root / item.name).symlink_to(item)
    command = [*scope, "project-link"]
    adopt = cli(main, *command, "adopt", source.name, "--apply")["transaction"]
    file = source / "SKILL.md"
    first = file.read_bytes()
    file.write_bytes(first + b"Changed\n")
    update = cli(main, *command, "refresh", source.name, "--apply")["transaction"]
    file.write_bytes(first)
    revert = cli(main, *command, "refresh", source.name, "--apply")["transaction"]
    cli(main, *command, "adopt", unrelated.name, "--apply")
    cli(main, *command, "rollback", adopt, error="newer")
    undo = cli(main, *command, "rollback", revert, "--apply")["transaction"]
    cli(main, *command, "rollback", undo, error="cannot be rolled back")
    cli(main, *command, "rollback", update, "--apply")
    cli(main, *command, "rollback", adopt, "--apply")
    assert [r["name"] for r in cli(main, *scope, "status")["project_links"]] == [unrelated.name]
    assert file.read_bytes() == first and (root / source.name).is_symlink()


def test_link_move_registry_exclusion_and_user_isolation(project, tmp_path):
    main, workspace, root, scope, _ = project
    user = (main / "registry.json").read_bytes()
    source = make_skill(workspace / "sources")
    other = make_skill(workspace / "alternatives")
    native = root / source.name
    native.symlink_to(source)
    forward = [*scope, "project-link"]
    receipt = cli(main, *forward, "adopt", source.name, "--apply")
    assert receipt["link"]["kind"] == "link"
    (source / "SKILL.md").write_bytes((source / "SKILL.md").read_bytes() + b"update\n")
    refreshed = cli(main, *forward, "refresh", source.name, "--apply")
    native.unlink()
    native.symlink_to(other)
    health = cli(main, *scope, "status")
    assert health["project_link_count"] == health["project_link_invalid_count"] == 1
    cli(main, *forward, "refresh", source.name, error="source link changed")
    cli(main, *forward, "rollback", refreshed["transaction"], error="moved")
    native.unlink()
    cli(main, *scope, "deploy-local", other, "--target", "opencode", "--apply", error="owns")
    native.symlink_to(source)
    cli(main, *forward, "rollback", refreshed["transaction"], "--apply")
    cli(main, *forward, "rollback", receipt["transaction"], "--apply")
    assert native.is_symlink()
    cli(main, *scope, "add", other, "--target", "opencode", "--apply")
    cli(main, *forward, "adopt", source.name, error="registered variant")
    assert (main / "registry.json").read_bytes() == user and cli(main, "doctor")["ok"]


@pytest.mark.parametrize("owner", ["external-vendor", "another-owner"])
def test_physical_publisher_reference_preserves_original_name_modes_and_internal_links(project, tmp_path, owner):
    main, _, root, scope, _ = project
    internal = make_skill(root)
    vendor = internal.with_name("publisher-sample")
    internal.rename(vendor)
    outside = tmp_path / "outside"
    outside.mkdir()
    mutable = outside / "private"
    mutable.write_bytes(b"independent")
    (vendor / "support").symlink_to(outside)
    os.chmod(vendor / "scripts/run.sh", 0o750)
    before = (tree_hash(vendor), (vendor / "SKILL.md").stat().st_ino)
    forward = [*scope, "project-link"]
    preview = cli(main, *forward, "adopt", vendor.name, "--source-owner", owner, "--path", vendor)
    assert preview["link"]["sourceOwner"] == owner and not preview["transaction"]
    rec = cli(main, *forward, "adopt", vendor.name, "--source-owner", owner, "--path", vendor,
              "--expect-revision", preview["revision"], "--expect-fingerprint", preview["fingerprint"], "--apply")
    assert rec["link"]["name"] == vendor.name and rec["link"]["manifestName"] == internal.name
    assert rec["link"]["kind"] == "owner-managed" and rec["link"]["rawLink"] is None
    mutable.write_bytes(b"new independent bytes")
    assert cli(main, *forward, "refresh", vendor.name)["changes"] == []
    assert cli(main, *scope, "doctor")["project_link_count"] == 1
    cli(main, *scope, "adopt", vendor.name, "--target", "opencode", error="owns")
    package = make_skill(tmp_path / "new", name=internal.name)
    cli(main, *scope, "deploy-local", package, "--target", "opencode", error="owns")
    old_owner = "another-owner" if owner == "external-vendor" else "external-vendor"
    cli(main, *forward, "refresh", vendor.name, "--source-owner", old_owner, error="different source owner")
    assert (tree_hash(vendor), (vendor / "SKILL.md").stat().st_ino) == before
    cli(main, *forward, "rollback", rec["transaction"], "--apply")
    assert (tree_hash(vendor), (vendor / "SKILL.md").stat().st_ino) == before
    assert mutable.read_bytes() == b"new independent bytes" and (vendor / "support").is_symlink()


def test_update_same_package_reports_execute_bits_and_preserves_invocation_override(project, tmp_path):
    main = project[0]
    source = make_skill(tmp_path / "source")
    deploy = ["deploy-local", source, "--target", "codex"]
    runner = source / "scripts/run.sh"
    runner.chmod(0o710)
    receipt = cli(main, *deploy, "--apply")
    dest = Path(receipt["destination"])
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"codex": {source.name: "manual"}}))
    cli(main, "invocation", policy, "--apply")
    runner.chmod(0o701)
    plan = cli(main, *deploy)
    assert plan["executable_changes"] == [{"file": "scripts/run.sh", "before": 0o110, "after": 0o101}]
    assert plan["invocation"] == {"before": "manual", "after": "manual", "override": "manual"}
    cli(main, *deploy, "--apply")
    assert (dest / "scripts/run.sh").stat().st_mode & 0o777 == 0o701
    assert "allow_implicit_invocation: false" in (dest / "agents/openai.yaml").read_text()
    assert not (source / "agents").exists() and not cli(main, *deploy)["changes"]


def test_project_link_and_cindy_binding_cannot_both_claim_one_entry(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    main = tmp_path / "state"
    cli(main, "init", "--apply")
    workspace = tmp_path / "active"
    root = workspace / ".claude/skills"
    root.mkdir(parents=True)
    scope = ["--project", workspace, "--host", "cindy", "--root", root]
    cli(main, *scope, "init", "--target", f"cindy={root}", "--reader", "claude", "--apply")
    for name, first_cindy in (("original-binding", True), ("original-project-link", False)):
        source = make_skill(workspace / ".installer/skills", name)
        native = root / name
        native.symlink_to(source)
        binding = [*scope, "binding", "adopt", name, "--target", "cindy", "--path", native]
        ref = [*scope, "project-link", "adopt", name, "--target", "claude", "--path", native]
        first, second = (binding, ref) if first_cindy else (ref, binding)
        cli(main, *first, "--apply")
        cli(main, *second, "--apply", error="owns")
        assert native.is_symlink() and native.resolve() == source
    assert cli(main, *scope, "doctor")["ok"]


def test_unmanaged_native_links_are_adopted_independently_and_managed_source_is_identified(tmp_path, monkeypatch):
    from test_local_package import guards

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    main, pi = tmp_path / "state", tmp_path / "pi"
    cli(main, "init", "--target", f"pi={pi}", "--apply")
    pi.mkdir()
    sources = [make_skill(tmp_path / "source", name) for name in ("one", "two")]
    for src in sources:
        (pi / src.name).symlink_to(src)
    plans = [cli(main, "deploy-local", src, "--target", "pi") for src in sources]
    txs = [cli(main, "deploy-local", src, "--target", "pi", *guards(plan), "--apply")["transaction"]
           for src, plan in zip(sources, plans, strict=True)]
    for src, tx in zip(sources, txs, strict=True):
        assert cli(main, "deploy-local", src, "--target", "pi")["link_authority"] == "native-link"
        cli(main, "native-link", "rollback", tx, "--target", "pi", "--apply")
        assert (pi / src.name).is_symlink() and (pi / src.name).resolve() == src
    src = make_skill(tmp_path / "source", "published")
    published = Path(cli(main, "deploy-local", src, "--target", "codex", "--apply")["destination"])
    (pi / src.name).symlink_to(published)
    known = cli(main, "deploy-local", published, "--target", "pi", "--apply")
    assert known["status"] == "external-link" and known["link_authority"] == "registered-deployment"
    assert not known["changes"] and known["transaction"] is None

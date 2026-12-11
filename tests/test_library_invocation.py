import os
from pathlib import Path

import pytest
import yaml
from conftest import make_skill

from skills_papa.cli import _upgrade_one
from skills_papa.errors import StateError, ValidationError
from skills_papa.frontmatter import parse_skill_markdown
from skills_papa.library import upgrade_libraries, upgrade_library
from skills_papa.util import atomic_write_json, sha256_bytes, tree_hash


def registered_profile(managed, name="sample-skill", *, origin_type="library-profile"):
    state, manager, targets = managed
    node = state.home / "library" / name
    base = make_skill(node / "base", name)
    overlay = node / "overlays" / "claude"
    overlay.mkdir(parents=True)
    (overlay / "note.md").write_text("Claude only")
    origin = {"type": origin_type, "path": str(node), "canonical_target": "universal"}
    pending = state.build_pending_manifest(base, origin=origin)
    manager.apply_register(pending, ["claude", "codex", "universal"], replace=False)
    manager.apply_sync([pending.name])
    atomic_write_json(node / "profiles.json", {"name": pending.name, "targets": {
        target: {"remove": []} for target in ("claude", "codex", "universal")}})
    upgrade_library(manager, pending.name, apply=True)
    return state, manager, targets, base


def test_library_upgrade_and_invocation_preserve_host_overlays(managed):
    state, manager, targets, base = registered_profile(managed)
    name = base.name
    policy = {"codex": {name: "manual"}, "claude": {name: "manual"}}
    before = state.registry()
    assert len(manager.invocation(policy)["changes"]) == 2
    assert state.registry() == before
    manager.invocation(policy, apply=True)
    assert not manager.invocation(policy)["changes"]
    path = targets["codex"] / name / "agents/openai.yaml"
    assert yaml.safe_load(path.read_text())["policy"]["allow_implicit_invocation"] is False
    assert not (targets["universal"] / name / "agents/openai.yaml").exists()
    manager.set_enabled(name, "claude", False, apply=True)
    base_file = base / "SKILL.md"
    base_file.write_text(base_file.read_text() + "Revised source.\n")
    plan = upgrade_library(manager, name)
    assert plan["status"] == "update-available"
    assert {r["target"] for r in plan["changes"] if r["action"] == "profile-deploy"} == {"codex", "universal"}
    tx = upgrade_library(manager, name, apply=True)["transaction"]
    assert "Revised source." in (targets["codex"] / name / "SKILL.md").read_text()
    assert yaml.safe_load(path.read_text())["policy"]["allow_implicit_invocation"] is False
    manager.rollback(tx, apply=True)
    assert "Revised source." not in (targets["codex"] / name / "SKILL.md").read_text()
    manager.set_enabled(name, "claude", True, apply=True)
    claude = targets["claude"] / name
    assert (claude / "note.md").read_text() == "Claude only"
    assert parse_skill_markdown((claude / "SKILL.md").read_bytes())[0]["disable-model-invocation"]
    with pytest.raises(ValidationError, match="preserving host overlays"):
        _upgrade_one(state, manager, name, source_override=str(base), subdir_override=None,
                     fetcher_override=None, on_conflict="error", apply=True)
    assert manager.doctor()["ok"]


def test_failed_install_restores_destination_after_backing_it_up(managed, monkeypatch):
    state, manager, targets, base = registered_profile(managed)
    name = base.name
    path = targets["codex"] / name
    recorded = tree_hash(path)
    replace = os.replace

    def fail_stage(source, destination):
        if Path(destination) == path and Path(source).name.startswith(".skills-papa-"):
            raise OSError("simulated install failure after backup")
        return replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_stage)
    with pytest.raises(OSError, match="simulated install"):
        manager.invocation({"codex": {name: "manual"}}, apply=True)
    assert tree_hash(path) == recorded
    assert not state.registry()["skills"][name].get("invocation")
    assert manager.doctor()["ok"]


@pytest.mark.parametrize("origin_type", ["library-profile", "library-overlay"])
def test_migrate_replace_preserves_the_library_and_adopts_unmanaged_skills(managed, origin_type):
    state, manager, targets, base = registered_profile(managed)
    name = base.name
    manager.invocation({"codex": {name: "manual"}}, apply=True)
    before = state.registry()
    before["skills"][name]["origin"]["type"] = origin_type
    atomic_write_json(state.registry_path, before)
    paths = {target: targets[target] / name for target in ("claude", "codex", "universal")}
    hashes = {target: tree_hash(path) for target, path in paths.items()}

    result = manager.migrate(replace=True, apply=True)
    assert state.registry() == before
    assert result["changes"] == []
    assert result["library_managed_count"] == 3

    make_skill(targets["codex"], "unmanaged-skill")
    preview = manager.migrate(replace=True, apply=False)
    assert state.registry() == before
    applied = manager.migrate(replace=True, apply=True)
    assert applied["changes"] == preview["changes"]
    assert applied["library_managed"] == preview["library_managed"]
    assert {item["origin_type"] for item in applied["library_managed"]} == {origin_type}
    after = state.registry()
    assert after["skills"][name] == before["skills"][name]
    assert after["skills"]["unmanaged-skill"]["origin"]["type"] == "migration"
    for target, path in paths.items():
        assert after["deployments"][target][name] == before["deployments"][target][name]
        assert tree_hash(path) == hashes[target]


def test_batch_publishes_disabled_profiles_and_deduplicates_snapshots(managed, monkeypatch):
    state, manager, targets, first = registered_profile(managed)
    _, _, _, second = registered_profile(managed, "second-skill")
    _, _, _, unselected = registered_profile(managed, "unselected-skill")
    manager.set_enabled(first.name, "universal", False, apply=True)
    for base in (first, second, unselected):
        skill = base / "SKILL.md"
        skill.write_bytes(skill.read_bytes() + b"Batch update.\n")
    before = state.registry()
    persisted = []
    persist = state.persist_manifest

    def record_persist(snapshot):
        persisted.append((snapshot.name, snapshot.content_id))
        persist(snapshot)

    monkeypatch.setattr(state, "persist_manifest", record_persist)
    selection = [first.name, second.name, first.name]
    preview = upgrade_libraries(manager, selection, expected_origin="library-profile")
    assert preview["transaction"] is None
    assert [plan["skill"] for plan in preview["skills"]] == [first.name, second.name]
    assert len(preview["deployments"]) == 5
    assert not persisted and state.registry() == before
    assert (first.name, "universal") not in {
        (row["skill"], row["target"]) for row in preview["deployments"]
    }

    result = upgrade_libraries(manager, selection, apply=True)
    transaction = result["transaction"]
    assert transaction.startswith("library-profile-publish-")
    assert {plan["transaction"] for plan in result["skills"]} == {transaction}
    assert result["deployments"] == preview["deployments"]
    assert len(persisted) == len(set(persisted)) == 4
    after = state.registry()
    assert after["revision"] == before["revision"] + 1
    assert after["skills"][unselected.name] == before["skills"][unselected.name]
    assert "universal" not in after["skills"][first.name]["enabled_targets"]
    assert not (targets["universal"] / first.name).exists()

    current = upgrade_libraries(manager, selection, apply=True)
    assert current["transaction"] is None and current["deployments"] == []
    assert state.registry() == after
    assert len(persisted) == 4
    manager.set_enabled(first.name, "universal", True, apply=True)
    assert "Batch update." in (targets["universal"] / first.name / "SKILL.md").read_text()


def test_batch_validates_all_sources_before_persisting_any_manifest(managed, monkeypatch):
    state, manager, targets, first = registered_profile(managed)
    _, _, _, second = registered_profile(managed, "second-skill")
    (first / "extra.md").write_text("New in the first source")
    profiles = second.parent.parent / "profiles.json"
    invalid = {"name": second.name, "targets": {host: {"remove": "extra.md"}
               for host in ("claude", "codex", "universal")}}
    atomic_write_json(profiles, invalid)
    before = state.registry()
    first_path = targets["codex"] / first.name
    prior_hash = tree_hash(first_path)

    def reject_unexpected_persist(_snapshot):
        pytest.fail("a batch must validate every source before publishing")

    monkeypatch.setattr(state, "persist_manifest", reject_unexpected_persist)
    with pytest.raises(ValidationError, match="invalid profile removals"):
        upgrade_libraries(manager, [first.name, second.name], apply=True)
    assert state.registry() == before
    assert tree_hash(first_path) == prior_hash


def test_batch_install_failure_rolls_back_earlier_skill(managed, monkeypatch):
    state, manager, targets, first = registered_profile(managed)
    _, _, _, second = registered_profile(managed, "second-skill")
    before = state.registry()
    first_path = targets["codex"] / first.name
    second_path = targets["codex"] / second.name
    hashes = {path: tree_hash(path) for path in (first_path, second_path)}
    for base in (first, second):
        (base / "extra.md").write_text("Should not remain after rollback")
    replace = os.replace

    def fail_second(source, destination):
        if Path(destination) == second_path and Path(source).name.startswith(".skills-papa-"):
            assert (first_path / "extra.md").is_file()
            raise OSError("second profile install failed")
        return replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_second)
    with pytest.raises(OSError, match="second profile install failed"):
        upgrade_libraries(manager, [first.name, second.name], apply=True)
    assert state.registry() == before
    assert {path: tree_hash(path) for path in hashes} == hashes
    assert manager.doctor()["ok"]


def test_profile_origin_constraint_and_linked_layer_fail_without_changes(managed, tmp_path):
    state, manager, _, base = registered_profile(managed)
    before = state.registry()
    with pytest.raises(ValidationError, match="expected a library-overlay origin"):
        upgrade_libraries(manager, [base.name], expected_origin="library-overlay", apply=True)
    layer = base.parent
    external = tmp_path / "external"
    layer.rename(external)
    layer.symlink_to(external, target_is_directory=True)
    with pytest.raises(StateError, match="invalid library layers"):
        upgrade_library(manager, base.name, apply=True)
    assert state.registry() == before


def test_current_profile_validates_checksums_and_keeps_existing_invocation_rendering(managed):
    state, manager, targets, base = registered_profile(managed)
    skill = base / "SKILL.md"
    skill.write_bytes(skill.read_bytes().replace(b"\n---\n#", b"\n---\n\n\n#"))
    checksum = base / "MANIFEST.sha256"
    expected = sha256_bytes(skill.read_bytes())
    checksum.write_bytes(f"# retained\r\n{expected} *./SKILL.md\r\n".encode())
    original = checksum.read_bytes()
    upgrade_library(manager, base.name, apply=True)

    target = targets["claude"] / base.name
    manager.invocation({"claude": {base.name: "manual"}}, apply=True)
    deployed = (target / "SKILL.md").read_bytes()
    assert parse_skill_markdown(deployed)[1] == parse_skill_markdown(skill.read_bytes())[1].lstrip("\n")
    actual = sha256_bytes(deployed)
    assert (target / checksum.name).read_bytes() == original.replace(expected.encode(), actual.encode())
    assert checksum.read_bytes() == original
    manager.invocation({"claude": {base.name: "inherit"}}, apply=True)
    assert (target / checksum.name).read_bytes() == original
    assert (target / "SKILL.md").read_bytes() == skill.read_bytes()

    before = state.registry()
    checksum.write_bytes(original.replace(expected.encode(), b"0" * 64))
    with pytest.raises(ValidationError, match="package checksum mismatch: SKILL.md"):
        upgrade_library(manager, base.name, apply=True)
    assert state.registry() == before


def test_legacy_refresh_keeps_native_checksum_source_and_omits_adapted_sidecar(managed):
    _, manager, targets, base = registered_profile(managed, origin_type="library-overlay")
    skill = base / "SKILL.md"
    skill.write_bytes(skill.read_bytes().replace(b"\n---\n#", b"\nversion: 2.0.0\n---\n#"))
    sidecar = base / "agents/openai.yaml"
    sidecar.parent.mkdir()
    sidecar.write_text("policy:\n  allow_implicit_invocation: false\n")
    checksum = base / "MANIFEST.sha256"
    original = f"{'0' * 64}  SKILL.md\n{'0' * 64}  agents/openai.yaml\n"
    checksum.write_text(original)
    upgrade_library(manager, base.name, apply=True)

    assert checksum.read_text() == original
    for host in ("claude", "codex", "universal"):
        target = targets[host] / base.name
        lines = (target / checksum.name).read_text().splitlines()
        skill_digest = sha256_bytes((target / "SKILL.md").read_bytes())
        assert lines[0] == f"{skill_digest}  SKILL.md"
        assert parse_skill_markdown((target / "SKILL.md").read_bytes())[0]["metadata"]["version"] == "2.0.0"
        if host == "codex":
            digest = sha256_bytes((target / "agents/openai.yaml").read_bytes())
            assert lines[1:] == [f"{digest}  agents/openai.yaml"]
        else:
            assert len(lines) == 1
    assert upgrade_library(manager, base.name)["status"] == "current"

import json
from pathlib import Path

import pytest
from conftest import make_skill
from test_cli import invoke
from test_library_invocation import registered_profile

from skills_papa.errors import ConflictError, ValidationError
from skills_papa.frontmatter import adapt_skill, parse_skill_markdown
from skills_papa.invocation import apply_invocation, invocation_mode
from skills_papa.library import upgrade_library
from skills_papa.manager import Manager
from skills_papa.models import NATIVE_TARGETS, SCOPED_TARGETS
from skills_papa.state import State, default_config
from skills_papa.util import atomic_write_json, sha256_bytes, tree_hash


@pytest.mark.parametrize("host", NATIVE_TARGETS)
def test_existing_config_enrolls_native_host_only_on_explicit_init_target(host, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    config = default_config()
    spec = config["targets"].pop(host, {"root": str(tmp_path / host), "protected_names": []})
    skill = make_skill(Path(spec["root"]), "native-only")
    state = State(tmp_path / "papa")
    state.initialize(config)
    manager = Manager(state)
    original = state.config_path.read_bytes()
    assert manager.init(apply=True)["config"] == config
    assert host not in manager.audit()["targets"]
    assert manager.migrate(apply=True)["skills"] == {}
    with pytest.raises(ValidationError, match=f"unknown target: {host}"):
        manager.plan_sync(targets=[host])
    assert state.config_path.read_bytes() == original
    override = {host: spec["root"]}
    preview = manager.init(apply=False, target_overrides=override)
    assert state.config_path.read_bytes() == original
    assert manager.init(apply=True, target_overrides=override)["config"] == preview["config"]
    assert state.config() == {**config, "targets": {**config["targets"], host: spec}}
    assert manager.audit()["skills"][skill.name][host]["kind"] == "directory"
    migration = manager.migrate(apply=True)
    if host in SCOPED_TARGETS:
        assert migration["native_adoption_candidates"] == [{"target": host, "skill": skill.name, "path": str(skill)}]
        assert not state.registry()["skills"]
    else:
        assert migration["skills"][skill.name]["canonical_target"] == host


@pytest.mark.parametrize("host", NATIVE_TARGETS)
def test_native_enrollment_refuses_a_shared_root_and_silent_remapping(host, tmp_path):
    config = default_config()
    config["targets"].pop(host, None)
    config["targets"]["universal"]["root"] = str(tmp_path / "shared")
    state = State(tmp_path / "papa")
    state.initialize(config)
    manager = Manager(state)
    for proposed in (tmp_path / "shared", tmp_path / "shared" / "nested"):
        with pytest.raises(ConflictError, match="overlaps"):
            manager.init(apply=True, target_overrides={host: str(proposed)})
        assert state.config() == config
    manager.init(apply=True, target_overrides={host: str(tmp_path / "private")})
    with pytest.raises(ConflictError, match="already enrolled"):
        manager.init(apply=True, target_overrides={host: str(tmp_path / "another")})


@pytest.mark.parametrize("host", NATIVE_TARGETS)
def test_native_cli_lifecycle_preserves_shared_deployments(host, managed, tmp_path):
    state, _, targets = managed
    project = Path(__file__).parents[1]

    def cli(*args):
        result = invoke(project, "--home", state.home, *args)
        assert result.returncode == 0, result.stdout
        return json.loads(result.stdout)

    source = make_skill(tmp_path / "input", extra_frontmatter="unknown-key: remove\n")
    name = source.name
    sidecar = source / "agents" / "openai.yaml"
    sidecar.parent.mkdir()
    sidecar.write_text("policy:\n  allow_implicit_invocation: false\n")
    origin_skill = source / "SKILL.md"
    checksum = source / "MANIFEST.sha256"

    def write_checksums():
        checksum.write_text("".join(f"{sha256_bytes(path.read_bytes())}  {path.relative_to(source)}\n"
                                    for path in (origin_skill, sidecar)))

    write_checksums()
    path = targets[host] / name
    before = state.registry_path.read_bytes()
    assert cli("add", source, "--target", host, "--sync")["targets"] == [host]
    assert state.registry_path.read_bytes() == before and not path.exists()
    cli("add", source, "--target", host, "--sync", "--apply")
    assert path.is_dir() and not path.is_symlink()
    assert not any((root / name).exists() for other, root in targets.items() if other != host)
    assert not (path / "agents/openai.yaml").exists()
    expected = {"name": name, "description": "A sample skill for lifecycle tests."}
    if host != "qoder":
        expected["unknown-key"] = "remove"
        assert (path / "SKILL.md").read_bytes() == origin_skill.read_bytes()
    assert parse_skill_markdown((path / "SKILL.md").read_bytes())[0] == expected
    assert (path / checksum.name).read_text() == f"{sha256_bytes((path / 'SKILL.md').read_bytes())}  SKILL.md\n"
    assert cli("sync", name, "--target", host)["changes"] == []
    assert cli("audit")["skills"][name][host]["kind"] == "directory"
    assert cli("status")["skills"][0]["deployments"][host]["status"] == "ok"
    assert cli("doctor")["ok"]

    original_tree = tree_hash(path)
    origin_skill.write_text(origin_skill.read_text() + "Updated.\n")
    write_checksums()
    update = cli("upgrade", name, "--apply")
    assert (path / "SKILL.md").read_text().endswith("Updated.\n")
    exported = tmp_path / "export"
    cli("export", name, exported, "--target", host, "--apply")
    assert (exported / "SKILL.md").read_bytes() == origin_skill.read_bytes()
    cli("rollback", update["transaction"], "--apply")
    assert tree_hash(path) == original_tree
    disable = cli("disable", name, "--target", host, "--apply")
    assert not path.exists()
    cli("rollback", disable["transaction"], "--apply")
    assert tree_hash(path) == original_tree


@pytest.mark.parametrize("host", NATIVE_TARGETS)
def test_native_adopt_link_conflict_backup_and_rollback(host, managed, tmp_path):
    state, manager, targets = managed
    source = make_skill(tmp_path / "input")
    manager.apply_register(state.build_pending_manifest(source), ["universal"], sync=True)
    path = targets[host] / source.name
    path.parent.mkdir()
    shared = targets["universal"] / source.name
    path.symlink_to(shared, target_is_directory=True)
    original = tree_hash(shared)
    assert manager.audit()["skills"][source.name][host]["kind"] == "symlink"
    plan = manager.migrate(apply=False)
    assert plan["linked_skills"] == [{"target": host, "skill": source.name, "path": str(path)}]
    assert plan["skills"][source.name]["targets"] == ["universal"]

    with pytest.raises(ConflictError, match="unmanaged"):
        manager.set_enabled(source.name, host, True, apply=False)
    tx = manager.set_enabled(source.name, host, True, apply=True, on_conflict="backup")["transaction"]
    assert path.is_dir() and not path.is_symlink()
    assert tree_hash(shared) == original
    manager.rollback(tx, apply=True)
    assert path.is_symlink() and path.readlink() == shared
    assert tree_hash(shared) == original


@pytest.mark.parametrize("origin_type", ["library-profile", "library-overlay"])
def test_portable_profile_fallback_uses_universal_source_and_explicit_profile_takes_precedence(managed, origin_type):
    _state, manager, targets, base = registered_profile(managed, origin_type=origin_type)
    name = base.name
    root = base.parent.parent
    universal = root / "overlays/universal"
    universal.mkdir()
    (universal / "common.txt").write_text("Universal profile")
    upgrade_library(manager, name, apply=True)
    manager.invocation({"codex-universal": {name: "manual"}}, apply=True)
    manager.set_enabled(name, "qoder", True, apply=True)
    path = targets["qoder"] / name
    assert (path / "common.txt").read_text() == "Universal profile"
    assert not (path / "agents/openai.yaml").exists()
    manager.invocation({"qoder": {name: "manual"}}, apply=True)
    (base / "common-new.txt").write_text("New base asset")
    upgrade_library(manager, name, apply=True)
    assert (path / "common-new.txt").is_file()
    assert parse_skill_markdown((path / "SKILL.md").read_bytes())[0]["disable-model-invocation"]
    assert manager.plan_sync([name], ["qoder"])["changes"] == []

    layer = root / "overlays/qoder"
    layer.mkdir()
    (layer / "local.txt").write_text("Qoder content")
    profile = root / "profiles.json"
    settings = json.loads(profile.read_bytes())
    settings["targets"]["qoder"] = {"remove": ["common-new.txt"]}
    atomic_write_json(profile, settings)
    tx = upgrade_library(manager, name, apply=True)["transaction"]
    assert (path / "local.txt").is_file() and not (path / "common.txt").exists()
    assert not (path / "common-new.txt").exists()
    assert manager.doctor()["ok"]
    manager.rollback(tx, apply=True)
    assert (path / "common.txt").is_file() and not (path / "local.txt").exists()


@pytest.mark.parametrize("host", NATIVE_TARGETS)
def test_native_dedicated_profile_keeps_all_prepared_files_and_native_format(host, managed):
    _, manager, targets, base = registered_profile(managed)
    root = base.parent.parent
    layer = root / "overlays" / host
    sidecar = layer / "agents" / "openai.yaml"
    sidecar.parent.mkdir(parents=True)
    sidecar.write_bytes(b"# Stored as package data\n")
    doc = layer / "SKILL.md"
    doc.write_bytes((base / "SKILL.md").read_bytes().replace(b"\n---\n#", b"\ndisable-model-invocation: true\n---\n\n\n#"))
    config_file = root / "profiles.json"
    config = json.loads(config_file.read_bytes())
    config["targets"][host] = {"remove": []}
    atomic_write_json(config_file, config)
    with pytest.raises(ValidationError, match="unpublished"):
        manager.set_enabled(base.name, host, True, apply=True)
    upgrade_library(manager, base.name, apply=True)
    manager.set_enabled(base.name, host, True, apply=True)
    path = targets[host] / base.name
    assert (path / "SKILL.md").read_bytes() == doc.read_bytes()
    assert (path / "agents/openai.yaml").read_bytes() == sidecar.read_bytes()


def test_qoder_policy_preserves_author_restrictions_and_has_no_effect_on_other_hosts(managed, tmp_path):
    state, manager, targets = managed
    source = make_skill(tmp_path / "input", extra_frontmatter=(
        "metadata:\n  skills-papa/target-policies: '{\"qoder\":false}'\n"
    ))
    manager.apply_register(state.build_pending_manifest(source), ["qoder", "universal"], sync=True)
    name = source.name
    file = targets["qoder"] / name / "SKILL.md"
    shared = targets["universal"] / name
    original = file.read_bytes()
    shared_hash = tree_hash(shared)
    assert parse_skill_markdown(original)[0]["disable-model-invocation"] is True
    plan = manager.invocation({"qoder": {name: "auto"}})
    assert plan["changes"][0]["before_mode"] == "manual"
    applied = manager.invocation({"qoder": {name: "auto"}}, apply=True, expect_revision=plan["registry_revision"])
    assert applied["changes"][0]["effective_mode"] == "auto" and tree_hash(shared) == shared_hash
    with pytest.raises(ConflictError, match="registry revision"):
        manager.invocation({"qoder": {name: "inherit"}}, apply=True, expect_revision=plan["registry_revision"])
    manager.invocation({"qoder": {name: "inherit"}}, apply=True)
    assert file.read_bytes() == original
    original = original.replace(b"disable-model-invocation: true", b"userInvocable: ' FALSE '\ndisable_model_invocation: ' TRUE '")
    files = {"SKILL.md": original.replace(b'{"qoder":false}', b'{}')}
    adapted = adapt_skill(files, {"SKILL.md": 0o644}, "qoder")
    assert invocation_mode(adapted, "qoder") == "disabled"
    with pytest.raises(ValidationError, match="requires user-invocable"):
        apply_invocation(adapted, "qoder", "manual")
    assert invocation_mode(apply_invocation(adapted, "qoder", "auto"), "qoder") == "auto"


@pytest.mark.parametrize("host", NATIVE_TARGETS)
def test_toggle_guards_and_metadata_only_transactions(host, managed, tmp_path):
    state, manager, targets = managed
    source = make_skill(tmp_path / "input")
    name = source.name
    path = targets[host] / name
    manager.apply_register(state.build_pending_manifest(source), [host], sync=True)
    preview = manager.set_enabled(name, host, False, apply=False)
    guard = {"expect_path": preview["path_fingerprint"], "expect_revision": preview["registry_revision"],
                 "expect_destination": preview["changes"][0]["path"]}
    before = state.registry()
    with pytest.raises(ConflictError, match="destination changed"):
        manager.set_enabled(name, host, False, apply=True, **{**guard, "expect_destination": str(source)})
    with pytest.raises(ConflictError, match="registry revision"):
        manager.set_enabled(name, host, False, apply=True, **{**guard, "expect_revision": -1})
    saved = tmp_path / "saved"
    path.rename(saved)
    with pytest.raises(ConflictError, match="changed since preview"):
        manager.set_enabled(name, host, False, apply=True, **guard)
    assert state.registry() == before
    disabled = manager.set_enabled(name, host, False, apply=True, expect_path="absent")
    assert disabled["transaction"]
    manager.rollback(disabled["transaction"], apply=True)
    assert host in state.registry()["skills"][name]["enabled_targets"]
    manager.set_enabled(name, host, False, apply=True)
    saved.rename(path)
    adopted = manager.set_enabled(name, host, True, apply=True)
    assert adopted["transaction"] and state.registry()["deployments"][host][name]["adopted"]
    manager.rollback(adopted["transaction"], apply=True)
    assert path.is_dir() and host not in state.registry()["skills"][name]["enabled_targets"]


@pytest.mark.parametrize("host", ["kiro", "antigravity"])
@pytest.mark.parametrize("origin_type", ["library-profile", "library-overlay"])
def test_new_hosts_use_published_universal_source_then_explicit_overlay(managed, host, origin_type):
    _, manager, targets, base = registered_profile(managed, origin_type=origin_type)
    root = base.parent.parent
    universal = root / "overlays/universal"
    universal.mkdir()
    (universal / "common.txt").write_text("Published universal content.")
    sidecar = base / "agents/openai.yaml"
    sidecar.parent.mkdir()
    sidecar.write_text("policy:\n  allow_implicit_invocation: false\n")
    upgrade_library(manager, base.name, apply=True)
    manager.set_enabled(base.name, host, True, apply=True)
    path = targets[host] / base.name
    assert (path / "common.txt").is_file()
    assert not (path / "agents/openai.yaml").exists()
    assert "disable-model-invocation" not in parse_skill_markdown((path / "SKILL.md").read_bytes())[0]

    profile = root / "profiles.json"
    settings = json.loads(profile.read_bytes())
    settings["targets"][host] = {"remove": []}
    atomic_write_json(profile, settings)
    layer = root / "overlays" / host
    layer.mkdir()
    (layer / "host.txt").write_text("Prepared host content.")
    tx = upgrade_library(manager, base.name, apply=True)["transaction"]
    assert (path / "host.txt").is_file() and not (path / "common.txt").exists()
    assert (path / "agents/openai.yaml").exists() == (origin_type == "library-profile")
    assert not manager.plan_sync([base.name], [host])["changes"]
    manager.rollback(tx, apply=True)
    assert (path / "common.txt").is_file() and not (path / "host.txt").exists()
    assert not manager.plan_sync([base.name], [host])["changes"]


@pytest.mark.parametrize("host", ["kiro", "antigravity"])
def test_identical_explicit_profile_and_fallback_have_distinct_sidecar_handling(managed, host):
    state, manager, targets, base = registered_profile(managed)
    root = base.parent.parent
    sidecar = base / "agents/openai.yaml"
    sidecar.parent.mkdir()
    sidecar.write_text("# Included in the prepared package.\n")
    upgrade_library(manager, base.name, apply=True)
    path = targets[host] / base.name
    manager.set_enabled(base.name, host, True, apply=True)
    assert not (path / "agents/openai.yaml").exists()
    manager.set_enabled(base.name, host, False, apply=True)
    profile = root / "profiles.json"
    settings = json.loads(profile.read_bytes())
    settings["targets"][host] = {"remove": []}
    atomic_write_json(profile, settings)
    with pytest.raises(ValidationError, match="unpublished"):
        manager.set_enabled(base.name, host, True, apply=True)
    upgrade_library(manager, base.name, apply=True)
    entry = state.registry()["skills"][base.name]
    assert entry["manifest"] == entry["target_manifests"][host]
    manager.set_enabled(base.name, host, True, apply=True)
    assert (path / "agents/openai.yaml").read_bytes() == sidecar.read_bytes()
    del settings["targets"][host]
    atomic_write_json(profile, settings)
    tx = upgrade_library(manager, base.name, apply=True)["transaction"]
    assert not (path / "agents/openai.yaml").exists()
    assert host not in state.registry()["skills"][base.name]["target_manifests"]
    manager.rollback(tx, apply=True)
    assert (path / "agents/openai.yaml").is_file()
    assert not manager.plan_sync([base.name], [host])["changes"]


@pytest.mark.parametrize("host", ["kiro", "antigravity"])
@pytest.mark.parametrize("origin_type", ["library-profile", "library-overlay"])
def test_declarative_host_frontmatter_follows_base_and_keeps_checksum(managed, host, origin_type):
    _, manager, targets, base = registered_profile(managed, origin_type=origin_type)
    root = base.parent.parent
    skill = base / "SKILL.md"
    checksum = base / "MANIFEST.sha256"
    profile = root / "profiles.json"
    settings = json.loads(profile.read_bytes())
    settings["targets"][host] = {"remove": [], "frontmatter": {"disable-model-invocation": True}}
    atomic_write_json(profile, settings)
    checksum.write_text(f"{sha256_bytes(skill.read_bytes())}  SKILL.md\n")
    upgrade_library(manager, base.name, apply=True)
    manager.set_enabled(base.name, host, True, apply=True)
    for suffix in ("", "New body from base.\n"):
        if suffix:
            skill.write_text(skill.read_text() + suffix)
            checksum.write_text(f"{sha256_bytes(skill.read_bytes())}  SKILL.md\n")
            upgrade_library(manager, base.name, apply=True)
        path = targets[host] / base.name
        deployed = (path / "SKILL.md").read_bytes()
        fields, body = parse_skill_markdown(deployed)
        assert fields["disable-model-invocation"] is True and body.endswith(suffix)
        assert "disable-model-invocation" not in parse_skill_markdown(skill.read_bytes())[0]
        assert (path / checksum.name).read_text() == f"{sha256_bytes(deployed)}  SKILL.md\n"
        assert not manager.plan_sync([base.name], [host])["changes"]


@pytest.mark.parametrize("host, fields", [
    ("kiro", {"disable-model-invocation": "true"}),
    ("antigravity", {"description": False}),
    ("claude", {"disable-model-invocation": True}),
])
def test_reject_invalid_profile_frontmatter_without_publishing(managed, host, fields):
    state, manager, _, base = registered_profile(managed)
    profile = base.parent.parent / "profiles.json"
    settings = json.loads(profile.read_bytes())
    settings["targets"][host] = {"remove": [], "frontmatter": fields}
    atomic_write_json(profile, settings)
    before = state.registry()
    with pytest.raises(ValidationError, match="invalid profile frontmatter"):
        upgrade_library(manager, base.name, apply=True)
    assert state.registry() == before


@pytest.mark.parametrize("host", NATIVE_TARGETS)
def test_revalidate_target_roots_when_an_enrolled_root_becomes_a_shared_link(managed, tmp_path, host):
    state, manager, targets = managed
    source = make_skill(tmp_path / "input")
    manager.apply_register(state.build_pending_manifest(source), ["universal"], sync=True)
    targets[host].symlink_to(targets["universal"], target_is_directory=True)
    before = state.registry()
    original = tree_hash(targets["universal"] / source.name)
    with pytest.raises(ConflictError, match="overlaps"):
        manager.set_enabled(source.name, host, True, apply=True, on_conflict="backup")
    assert state.registry() == before
    assert tree_hash(targets["universal"] / source.name) == original


@pytest.mark.parametrize("host", ["kiro", "antigravity"])
def test_portable_source_matches_existing_universal_deployment_byte_for_byte(managed, tmp_path, host):
    state, manager, targets = managed
    skill = make_skill(tmp_path / "input", body="\n\n# Portable\n")
    doc = skill / "SKILL.md"
    doc.write_bytes(doc.read_bytes().replace(b"description: A sample skill for lifecycle tests.",
                                             b"description: >-\n  A sample skill for\n  lifecycle tests."))
    sidecar = skill / "agents/openai.yaml"
    sidecar.parent.mkdir()
    sidecar.write_text("policy:\n  allow_implicit_invocation: false\n")
    manager.apply_register(state.build_pending_manifest(skill), ["universal", host], sync=True)
    assert tree_hash(targets[host] / skill.name) == tree_hash(targets["universal"] / skill.name)


def test_antigravity_native_policy_is_independent_from_kiro_and_preserves_author_data(managed, tmp_path):
    state, manager, targets = managed
    skill = make_skill(tmp_path / "input", extra_frontmatter=(
        "user-invocable: false\n"
        "metadata:\n  skills-papa/target-policies: '{\"antigravity\":false}'\n"
    ))
    manager.apply_register(state.build_pending_manifest(skill), ["antigravity", "kiro", "universal"], sync=True)
    name = skill.name
    deployed = targets["antigravity"] / name / "SKILL.md"
    original = deployed.read_bytes()
    kiro = (targets["kiro"] / name / "SKILL.md").read_bytes()
    assert kiro == (skill / "SKILL.md").read_bytes()
    assert parse_skill_markdown(original)[0]["disable-model-invocation"] is True
    with pytest.raises(ValidationError, match="unsupported invocation target: kiro"):
        manager.invocation({"kiro": {name: "manual"}}, apply=True)
    tx = manager.invocation({"antigravity": {name: "auto"}}, apply=True)
    assert tx["changes"][0]["before_mode"] == "manual"
    assert tx["changes"][0]["effective_mode"] == "auto"
    assert parse_skill_markdown(deployed.read_bytes())[0]["disable-model-invocation"] is False
    fields = parse_skill_markdown(deployed.read_bytes())[0]
    assert fields["user-invocable"] is False
    manager.rollback(tx["transaction"], apply=True)
    assert deployed.read_bytes() == original
    assert (targets["kiro"] / name / "SKILL.md").read_bytes() == kiro
    assert manager.doctor()["ok"]


def test_antigravity_invocation_overrides_and_inherits_explicit_library_profile(managed):
    _, manager, targets, base = registered_profile(managed)
    name = base.name
    profile = base.parent.parent / "profiles.json"
    settings = json.loads(profile.read_bytes())
    settings["targets"]["antigravity"] = {"remove": [], "frontmatter": {"disable-model-invocation": True}}
    atomic_write_json(profile, settings)
    upgrade_library(manager, name, apply=True)
    manager.set_enabled(name, "antigravity", True, apply=True)
    skill = targets["antigravity"] / name / "SKILL.md"
    original = skill.read_bytes()
    for mode, desired in (("auto", False), ("manual", True), ("inherit", True)):
        manager.invocation({"antigravity": {name: mode}}, apply=True)
        fields, _ = parse_skill_markdown(skill.read_bytes())
        assert fields["disable-model-invocation"] is desired
        assert manager.plan_sync([name], ["antigravity"])["changes"] == []
    assert skill.read_bytes() == original


def test_antigravity_target_policy_normalizes_integer_flag_before_deployment():
    files = {"SKILL.md": b'---\nname: demo\ndescription: Demo\ndisable-model-invocation: 1\n'
             b'metadata:\n  skills-papa/target-policies: \'{"antigravity":false}\'\n---\nBody\n'}
    result = adapt_skill(files, {"SKILL.md": 0o644}, "antigravity")
    assert parse_skill_markdown(result.files["SKILL.md"])[0]["disable-model-invocation"] is True

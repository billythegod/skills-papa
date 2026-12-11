"""Build local library profiles without discarding host-specific files."""
from __future__ import annotations

import shutil
import stat
import tempfile
from collections.abc import Iterable
from contextlib import ExitStack, nullcontext
from copy import deepcopy
from pathlib import Path

from .adoption import layout_matches, read_source
from .errors import StateError, ValidationError
from .frontmatter import (
    parse_codex_sidecar,
    parse_skill_markdown,
    render_skill_markdown,
)
from .invocation import CHECKSUM, SIDECAR, apply_invocation, refresh_checksums
from .manager import LIBRARY_ORIGINS, _desired_tree_hash
from .models import AUTHOR_FRONTMATTER_TARGETS, ENGINE_TARGETS, NATIVE_TARGETS
from .state import IGNORED_NAMES
from .util import read_json, utc_now, validate_relative_path, validate_skill_name

__all__ = ["LIBRARY_ORIGINS", "assert_published_profile", "upgrade_libraries", "upgrade_library"]


def _render(root, target, profile, destination):
    removals = profile.get("remove", []) if isinstance(profile, dict) else None
    if not isinstance(removals, list) or not all(isinstance(value, str) for value in removals):
        raise ValidationError(f"invalid profile removals: {root.name}/{target}")
    removed = {validate_relative_path(value) for value in removals}
    base = root / "base" / root.name
    overlay = root / "overlays" / target
    if (
        not base.is_dir()
        or any(layer.is_symlink() for layer in (base, base.parent, overlay, overlay.parent))
        or any(layer.exists() and not layer.is_dir() for layer in (overlay, overlay.parent))
    ):
        raise StateError(f"invalid library layers: {root.name}/{target}")
    for layer, skip in ((base, removed), (overlay, set())):
        for source in sorted(layer.rglob("*")):
            relative = source.relative_to(layer)
            if any(part in IGNORED_NAMES for part in relative.parts):
                continue
            if source.is_symlink():
                raise ValidationError(f"symlink in library layer: {source}")
            if source.is_file() and relative.suffix not in {".pyc", ".pyo"} and relative.as_posix() not in skip:
                path = destination / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.unlink(missing_ok=True)
                shutil.copy2(source, path)


def _write_stage(path, data):
    path.chmod(stat.S_IMODE(path.stat().st_mode) | stat.S_IWUSR)
    path.write_bytes(data)


def _snapshot(manager, source, name, host, origin):
    state = manager.state
    legacy = origin["type"] == "library-overlay"
    if legacy:
        file = source / "SKILL.md"
        if file.is_file():
            frontmatter, body = parse_skill_markdown(file.read_bytes())
            metadata = frontmatter.get("metadata", {})
            if "version" in frontmatter:
                if not isinstance(metadata, dict):
                    raise ValidationError(f"legacy skill metadata must be a mapping: {name}/{host}")
                if not metadata.get("version"):
                    frontmatter.setdefault("metadata", {})["version"] = str(frontmatter["version"])
                    _write_stage(file, render_skill_markdown(frontmatter, body))
    snapshot = state.build_pending_manifest(source, expected_name=name, origin=origin)
    result = manager._adapt_pending(snapshot, host)
    if CHECKSUM in result.files:
        if legacy:
            data = refresh_checksums(result.files, lambda _name: True, omit_codex_sidecar=True)
            if data != result.files[CHECKSUM]:
                _write_stage(source / CHECKSUM, data)
                snapshot = state.build_pending_manifest(source, expected_name=name, origin=origin)
                result = manager._adapt_pending(snapshot, host)
        else:
            refresh_checksums(result.files, lambda _name: True, verify_original=True)
    if not legacy and host in {"codex", "universal"} and SIDECAR in result.files:
        parse_codex_sidecar(result.files[SIDECAR])
    return snapshot, result


def _profile(state, name, entry):
    origin = entry.get("origin", {})
    if origin.get("type") not in LIBRARY_ORIGINS:
        raise ValidationError(f"skill does not have a library profile: {name}")
    root = state.home / "library" / name
    profile_path = root / "profiles.json"
    if origin.get("path") != str(root) or root.is_symlink() or root.parent.is_symlink():
        raise ValidationError(f"library origin is outside its registered path: {name}")
    if profile_path.is_symlink():
        raise ValidationError(f"symlinked profiles.json: {name}")
    try:
        profile = read_json(profile_path)
    except UnicodeDecodeError as exc:
        raise ValidationError(f"profiles.json must be UTF-8: {name}") from exc
    if not isinstance(profile, dict) or profile.get("name") != name:
        raise ValidationError(f"invalid profiles.json: {name}")
    targets = profile.get("targets")
    enabled = set(entry["enabled_targets"])
    canonical_host = origin.get("canonical_target", "universal")
    if (
        not isinstance(canonical_host, str)
        or profile.get("canonical_target", canonical_host) != canonical_host
        or not isinstance(targets, dict)
        or not enabled.issubset(set(targets) | set(entry.get("host_sources", {})) | ({*NATIVE_TARGETS, *ENGINE_TARGETS} if canonical_host == "universal" else set()))
        or not set(targets).issubset(state.target_specs())
        or canonical_host not in targets
    ):
        raise ValidationError(f"invalid library target map: {name}")
    return root, origin, targets, enabled, canonical_host


def _snapshot_profile(manager, root, name, host, layer, stage, origin):
    source = stage / host / name
    _render(root, host, layer, source)
    snapshot, result = _snapshot(manager, source, name, host, origin)
    if "frontmatter" not in layer:
        return snapshot, result
    fields = layer["frontmatter"]
    key = "disable-model-invocation"
    if (host not in AUTHOR_FRONTMATTER_TARGETS or not isinstance(fields, dict)
            or set(fields) != {key} or type(fields[key]) is not bool):
        raise ValidationError(f"invalid profile frontmatter: {name}/{host}")
    skill = source / "SKILL.md"
    frontmatter, body = parse_skill_markdown(skill.read_bytes())
    if frontmatter.get(key) is fields[key]:
        return snapshot, result
    frontmatter[key] = fields[key]
    rendered = render_skill_markdown(frontmatter, body)
    _write_stage(skill, rendered)
    if origin["type"] == "library-profile" and CHECKSUM in result.files:
        # The original full profile was verified before changing its declared field.
        files = {**result.files, "SKILL.md": rendered}
        _write_stage(source / CHECKSUM, refresh_checksums(files, lambda path: path == "SKILL.md"))
    return _snapshot(manager, source, name, host, origin)


def assert_published_profile(manager, name, target, entry):
    """Check that a target without a published variant can use the canonical source."""
    root, origin, targets, _, canonical_host = _profile(manager.state, name, entry)
    if target not in targets:
        if target not in (*NATIVE_TARGETS, *ENGINE_TARGETS) or canonical_host != "universal":
            raise ValidationError(f"no prepared library profile for {target}/{name}")
        if manager._entry_manifest(entry, target) != entry["manifest"] or (
            target in AUTHOR_FRONTMATTER_TARGETS and target in entry.get("target_manifests", {})
        ):
            raise ValidationError(f"unpublished library profile for {target}/{name}; upgrade {name} first")
        return
    if target == canonical_host or target in entry.get("target_manifests", {}):
        return
    with tempfile.TemporaryDirectory(prefix="skills-papa-library-") as temporary:
        snapshot, _ = _snapshot_profile(manager, root, name, target, targets[target], Path(temporary), origin)
    if (snapshot.content_id != manager._entry_manifest(entry, target)
            or (origin["type"] == "library-profile" and target in AUTHOR_FRONTMATTER_TARGETS)):
        raise ValidationError(f"unpublished library profile for {target}/{name}; upgrade {name} first")


def _plan_upgrade(manager, name, before, after, stage, *, apply, expected_origin):
    manager._reject_owner_managed(name)
    entry = after["skills"].get(name)
    if entry is None:
        raise ValidationError(f"skill is not registered: {name}")
    root, origin, targets, enabled, canonical_host = _profile(manager.state, name, entry)
    if expected_origin is not None and origin["type"] != expected_origin:
        raise ValidationError(f"expected a {expected_origin} origin for {name}")
    prior_id = entry["manifest"]
    prior_version = entry.get("version")
    changes, operations, results, snapshots, deployments = [], [], {}, {}, []
    hosts = sorted(targets)
    # Render the canonical source once so a fallback always shares that exact snapshot.
    if canonical_host == "universal":
        requested = enabled | set(entry.get("target_manifests", {}))
        hosts.extend(host for host in (*NATIVE_TARGETS, *ENGINE_TARGETS) if host in requested and host not in targets)
    native_sources = entry.get("host_sources", {})
    hosts.extend(host for host in native_sources if host not in hosts)
    for host in hosts:
        if host in native_sources:
            snapshot = read_source(manager.state, name, host, native_sources[host])
            result = manager._adapt_pending(snapshot, host)
        elif host in targets:
            snapshot, result = _snapshot_profile(manager, root, name, host, targets[host], stage, origin)
        else:
            snapshot = snapshots[canonical_host]
            result = manager._adapt_pending(snapshot, host, canonical_fallback=host in AUTHOR_FRONTMATTER_TARGETS)
        snapshots[host] = snapshot
        old_id = manager._entry_manifest(entry, host)
        if old_id != snapshot.content_id:
            changes.append({"action": "profile-source", "skill": name, "target": host,
                            "detail": f"{old_id[:12]} -> {snapshot.content_id[:12]}"})
        if host not in enabled:
            continue
        destination, recorded = manager._managed_destination(before, host, name, repair_bytecode=True)
        result = apply_invocation(result, "codex" if host == "universal" else host,
                                  entry.get("invocation", {}).get(host))
        desired = _desired_tree_hash(result)
        changes_tree = desired != recorded["tree_hash"] or not layout_matches(destination, result.directories)
        changes_manifest = snapshot.content_id != recorded["manifest"]
        if not (changes_tree or changes_manifest):
            continue
        deployments.append({"skill": name, "target": host, "version": snapshot.version,
                            "changes_tree": changes_tree, "changes_manifest": changes_manifest})
        after["deployments"][host][name].update(
            manifest=snapshot.content_id, tree_hash=desired, deployed_at=utc_now())
        if changes_manifest and old_id == snapshot.content_id:
            changes.append({"action": "profile-record", "skill": name, "target": host})
        if changes_tree:
            changes.append({"action": "profile-deploy", "skill": name, "target": host,
                            "path": str(destination)})
            if recorded.get("extra_bytecode"):
                changes[-1]["detail"] = "back up the previous tree including its extra Python bytecode"
            operations.append({"kind": "install", "target": host, "skill": name,
                               "destination": str(destination), "desired_tree_hash": desired,
                               "previous_tree_hash": recorded["tree_hash"]})
            if apply:
                results[host, name] = result
    canonical = snapshots[canonical_host]
    if (prior_id, prior_version) != (canonical.content_id, canonical.version) and not changes:
        changes.append({"action": "profile-record", "skill": name, "target": canonical_host})
    previous_variants = entry.get("target_manifests", {})
    variants = {host: manifest for host, manifest in previous_variants.items() if host not in snapshots}
    for host, snapshot in snapshots.items():
        # Explicit full profiles retain even an identical source byte-for-byte.
        # Fallbacks run through the host adapter and may omit the Codex sidecar.
        explicit_profile = (origin["type"] == "library-profile" and host in AUTHOR_FRONTMATTER_TARGETS
                            and host in targets and host != canonical_host)
        if snapshot.content_id != canonical.content_id or explicit_profile or host in native_sources:
            variants[host] = snapshot.content_id
        if host in AUTHOR_FRONTMATTER_TARGETS and (host in variants) != (host in previous_variants) and not any(
            change.get("target") == host for change in changes
        ):
            changes.append({"action": "profile-record", "skill": name, "target": host})
    if changes:
        entry.update(manifest=canonical.content_id, version=canonical.version,
                     updated_at=utc_now(), target_manifests=variants)
    plan = {"operation": "upgrade", "skill": name, "apply": apply, "transaction": None,
            "status": ("upgraded" if apply else "update-available") if changes else "current",
            "previous_version": prior_version, "version": canonical.version,
            "previous_manifest": prior_id, "manifest": canonical.content_id,
            "origin": origin, "origin_changed": False, "enabled_targets": sorted(enabled),
            "retired_target_variants": [], "changes": changes, "warnings": []}
    return plan, operations, results, snapshots if changes else {}, deployments


def upgrade_libraries(
    manager, names: Iterable[str], *, apply=False, action="library-profile-publish", expected_origin=None
):
    """Plan selected profiles together and commit all changes in one transaction."""
    state = manager.state
    names = list(dict.fromkeys(validate_skill_name(name) for name in names))
    with state.exclusive_lock() if apply else nullcontext():
        before = state.registry()
        after = deepcopy(before)
        plans, operations, results, pending, deployments = [], [], {}, {}, []
        with ExitStack() as staging:
            for name in names:
                temporary = tempfile.TemporaryDirectory(prefix="skills-papa-library-")
                stage = Path(staging.enter_context(temporary))
                plan, installs, adapted, snapshots, updates = _plan_upgrade(
                    manager, name, before, after, stage, apply=apply, expected_origin=expected_origin)
                plans.append(plan)
                deployments.extend(updates)
                if apply and snapshots:
                    operations.extend(installs)
                    results.update(adapted)
                    pending.update({(name, snapshot.content_id): snapshot for snapshot in snapshots.values()})
                else:
                    temporary.cleanup()
            transaction = None
            if apply and pending:
                for snapshot in pending.values():
                    state.persist_manifest(snapshot)
                transaction = manager._apply_operations(action, before, after, operations, results)
                for plan in plans:
                    if plan["changes"]:
                        plan["transaction"] = transaction
    return {"transaction": transaction, "skills": plans, "deployments": deployments}


def upgrade_library(manager, name, *, apply=False):
    return upgrade_libraries(manager, [name], apply=apply, action="library-upgrade")["skills"][0]

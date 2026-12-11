"""Record an existing native directory without rewriting its files or changing their modes."""
from __future__ import annotations

import os
import shutil
import tempfile
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path

from . import bindings
from .errors import ConflictError, ValidationError
from .models import SUPPORTED_TARGETS, FileRecord, PendingManifest, manifest_content_id
from .util import ensure_exact_child, tree_hash, utc_now, validate_skill_name


def source_path(state, target, name):
    if target not in SUPPORTED_TARGETS:
        raise ValidationError(f"native source adoption is unsupported for {target}")
    path = state.home / "adopted-sources" / target / validate_skill_name(name)
    if path.resolve() != path:
        raise ConflictError(f"adopted source path contains a symlink: {path}")
    return path


def read_source(state, name, target, origin):
    if origin.get("type") == "local-package":
        snapshot = state.load_manifest(name, origin["snapshot"])
        records = [FileRecord.from_dict(row) for row in snapshot["files"]]
        paths = {row.path: state.object_path(row.sha256, row.mode) for row in records}
        return PendingManifest(name, snapshot["description"], snapshot.get("version"), snapshot["content_id"],
                               records, paths, origin, directories=snapshot.get("directories", {}))
    path = source_path(state, target, name)
    if origin != {"type": "adopted-local", "host": target, "path": str(path)}:
        raise ValidationError(f"invalid adopted source binding: {target}/{name}")
    return state.build_pending_manifest(path, origin=origin, expected_name=name)


def layout_matches(path, directories):
    if not directories:
        return True
    path = Path(path)
    actual = {".": path.stat().st_mode & 0o7777}
    actual.update({item.relative_to(path).as_posix(): item.stat().st_mode & 0o7777
                   for item in path.rglob("*") if not item.is_symlink() and item.is_dir()})
    return actual == directories


def check_drift(state, entry, target, deployment, current):
    if deployment and (target in entry.get("host_sources", {})
                       or entry.get("origin", {}).get("type") == "adopted-local"
                       and entry["origin"]["host"] == target):
        manifest = state.load_manifest(Path(deployment["path"]).name, deployment["manifest"])
        if current != deployment["tree_hash"] or not layout_matches(deployment["path"], deployment.get("directories", manifest.get("directories"))):
            raise ConflictError(f"adopted deployment changed outside Skills Papa: {target}; inspect the editable source")


def adopt(manager, name, target, *, apply, expected_tree=None, expected_revision=None):
    state = manager.state
    with state.exclusive_lock() if apply else nullcontext():
        manager._reject_owner_managed(name)
        manager._validate_targets([target])
        bindings.assert_unbound(state, target, name)
        source = source_path(state, target, name)
        spec = state.target_specs()[target]
        if name in spec.protected_names:
            raise ConflictError(f"protected skill: {target}/{name}")
        destination = ensure_exact_child(spec.root, name)
        if destination.is_symlink() or not destination.is_dir():
            raise ValidationError("adopt requires a physical skill directory; use binding for a native link")
        before = state.registry()
        parent = before["skills"].get(name)
        recorded = before["deployments"].get(target, {}).get(name)
        origin = {"type": "adopted-local", "host": target, "path": str(source)}
        snapshot = state.build_pending_manifest(destination, origin=origin, expected_name=name)
        actual = tree_hash(destination)
        if actual != manifest_content_id(snapshot.files, {}) or expected_tree not in (None, actual):
            raise ConflictError("native directory changed since preview")
        if expected_revision not in (None, before["revision"]):
            raise ConflictError("registry revision changed since preview")
        result = {"operation": "adopt", "apply": apply, "skill": name, "target": target,
                  "path": str(destination), "origin": origin, "path_fingerprint": actual,
                  "registry_revision": before["revision"], "changes": [], "transaction": None}
        if recorded:
            if parent and (parent.get("origin") == origin or parent.get("host_sources", {}).get(target) == origin):
                check_drift(state, parent, target, recorded, actual)
                return result
            raise ConflictError("target already has a registered deployment")
        if parent and parent.get("origin", {}).get("type") in {"library-profile", "library-overlay"}:
            from .library import _profile
            if target in _profile(state, name, parent)[2]:
                raise ConflictError("target already has a registered library profile")
        if parent and (target in parent.get("enabled_targets", []) or target in parent.get("target_manifests", {})):
            raise ConflictError("target already has a registered skill variant")
        if source.exists() and (not source.is_dir() or tree_hash(source) != actual
                                or not layout_matches(source, snapshot.directories)):
            raise ConflictError(f"retained editable source differs: {source}")
        result["changes"] = [{"action": "adopt-directory", "skill": name, "target": target,
                              "path": str(destination), "editable_source": str(source)}]
        if not apply:
            return result
        if not source.exists():
            source.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=source.parent) as temporary:
                staged = Path(temporary) / name
                shutil.copytree(destination, staged, symlinks=True)
                if tree_hash(staged) != actual or not layout_matches(staged, snapshot.directories):
                    raise ConflictError("native directory changed while copying its editable source")
                os.rename(staged, source)
        if (tree_hash(destination) != actual or tree_hash(source) != actual
                or not all(layout_matches(path, snapshot.directories) for path in (destination, source))):
            raise ConflictError("native directory changed while recording adoption")
        state.persist_manifest(snapshot)
        after = deepcopy(before)
        now = utc_now()
        if parent:
            entry = after["skills"][name]
            entry.setdefault("host_sources", {})[target] = origin
            entry.setdefault("target_manifests", {})[target] = snapshot.content_id
            entry["enabled_targets"] = sorted(set(entry["enabled_targets"]) | {target})
            entry["updated_at"] = now
        else:
            after["skills"][name] = {"manifest": snapshot.content_id, "target_manifests": {},
                                     "origin": origin, "version": snapshot.version, "enabled_targets": [target],
                                     "created_at": now, "updated_at": now}
        after["deployments"].setdefault(target, {})[name] = {
            "path": str(destination), "manifest": snapshot.content_id, "tree_hash": actual,
            "deployed_at": now, "adopted": True,
        }
        result["transaction"] = manager._apply_operations("adopt", before, after, [], {})
        return result

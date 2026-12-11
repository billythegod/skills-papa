from __future__ import annotations

import errno
import json
import os
import shutil
import tempfile
from collections import defaultdict
from collections.abc import Iterable
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from typing import Any

from . import bindings, project_links
from .adoption import check_drift, layout_matches, read_source
from .errors import ConflictError, SkillsPapaError, StateError, ValidationError
from .frontmatter import adapt_skill, parse_skill_markdown, validate_adapted_skill
from .invocation import (
    CHECKSUM,
    apply_invocation,
    invocation_mode,
    refresh_checksums,
    translate_exact,
)
from .models import (
    AUTHOR_FRONTMATTER_TARGETS,
    ENGINE_TARGETS,
    NATIVE_TARGETS,
    PROJECT_HOSTS,
    SCOPED_TARGETS,
    SUPPORTED_TARGETS,
    AdapterResult,
    Change,
    FileRecord,
    PendingManifest,
)
from .state import State, default_config, validate_target_roots
from .util import (
    atomic_write_json,
    content_id,
    ensure_exact_child,
    immutable_mode,
    materialize_shared_file,
    read_json,
    sha256_bytes,
    sha256_file,
    transaction_id,
    tree_hash,
    tree_hashes,
    utc_now,
    validate_skill_name,
)

LIBRARY_ORIGINS = {"library-profile", "library-overlay"}


def _registry_digest(registry):
    payload = {key: value for key, value in registry.items() if key not in {"revision", "updated_at"}}
    return sha256_bytes(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())


def _desired_tree_hash(result: AdapterResult) -> str:
    return content_id(
        (
            path,
            sha256_bytes(data),
            result.modes[path] if result.preserve_modes else immutable_mode(result.modes.get(path, 0o644)),
        )
        for path, data in result.files.items()
    )


def _check_recorded_path(record: dict[str, Any] | None, destination: Path, target: str, name: str) -> None:
    if record is not None and record.get("path") != str(destination):
        raise ConflictError(f"deployment path does not match config: {target}/{name}")


def _path_fingerprint(path: Path) -> str | None:
    """Identify an exact rollback operand, including unmanaged files and links."""
    if path.is_symlink():
        return "link:" + sha256_bytes(os.fsencode(os.readlink(path)))
    if path.is_dir():
        return tree_hash(path)
    if path.is_file():
        return f"file:{path.stat().st_mode:o}:{sha256_file(path)}"
    if path.exists():
        raise StateError(f"unsupported transaction operand: {path}")
    return None


def _remove_exact(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _move_exact(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(source, destination)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    # Publish only a complete copy. A failed copy must leave the source intact.
    with tempfile.TemporaryDirectory(prefix=".skills-papa-move-", dir=destination.parent) as temp:
        copied = Path(temp) / "payload"
        if source.is_symlink():
            os.symlink(os.readlink(source), copied)
        elif source.is_dir():
            shutil.copytree(source, copied, symlinks=True)
        else:
            shutil.copy2(source, copied, follow_symlinks=False)
        # Detach the original with one rename. Recursive cleanup may fail partway.
        with tempfile.TemporaryDirectory(
            prefix=".skills-papa-move-", dir=source.parent, ignore_cleanup_errors=True
        ) as retired:
            os.replace(copied, destination)
            try:
                os.replace(source, Path(retired) / "payload")
            except OSError:
                os.replace(destination, copied)
                raise


def _is_legacy_backup_name(name: str) -> bool:
    return ".backup-" in name or name.endswith((".bak", ".backup", "~"))


def _lexical_absolute(path: Path) -> Path:
    return Path(os.path.abspath(os.path.expanduser(str(path))))


class Manager:
    def __init__(self, state: State):
        self.state = state

    def init(
        self, *, apply: bool, target_overrides: dict[str, str] | None = None,
        project: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        defaults = default_config()
        if project is not None:
            defaults.update(scope=project, default_targets=[], targets={})
        existing = self.state.initialized
        lock = self.state.exclusive_lock() if existing and apply and target_overrides else nullcontext()
        with lock:
            config = self.state.config() if existing else deepcopy(defaults)
            changed = False
            for target, path in (target_overrides or {}).items():
                if target not in defaults["targets"] and target not in PROJECT_HOSTS:
                    raise ValidationError(f"unsupported target override: {target}")
                if existing and target in config["targets"]:
                    if target in (*NATIVE_TARGETS, *ENGINE_TARGETS) and Path(config["targets"][target]["root"]).expanduser().resolve() != Path(path).expanduser().resolve():
                        raise ConflictError(f"{target} is already enrolled at a different root")
                    continue  # An established root may already own deployments.
                spec = defaults["targets"].get(target, {"protected_names": []}).copy()
                spec["root"] = str(Path(path).expanduser().resolve())
                config["targets"][target] = spec
                changed = True
            if project is not None:
                if not config["targets"]:
                    raise ValidationError("project enrollment requires an explicit --target NAME=PATH")
                config["default_targets"] = sorted(config["targets"])
            if not existing or target_overrides:
                validate_target_roots({name: Path(spec["root"]) for name, spec in config["targets"].items()})
            if apply and not existing:
                self.state.initialize(config)
            elif apply and changed:
                atomic_write_json(self.state.config_path, config)
        return {"operation": "init", "apply": apply, "state_home": str(self.state.home), "config": config}

    def _owner_managed_entry(self, name: str) -> dict[str, str] | None:
        return self.state.owner_managed_skills().get(name)

    def _reject_owner_managed(self, name: str) -> None:
        entry = self._owner_managed_entry(name)
        if entry is None:
            return
        detail = f" ({entry['reason']})" if entry.get("reason") else ""
        raise ConflictError(
            f"skill {name!r} is managed by {entry['owner']}, not Skills Papa{detail}; "
            f"run 'skills-papa include {name} --apply' only when ownership is intentionally transferred"
        )

    def set_owner_managed(
        self,
        name: str,
        *,
        owner: str | None,
        reason: str = "",
        apply: bool,
    ) -> dict[str, Any]:
        name = validate_skill_name(name)
        if owner is not None:
            owner = owner.strip()
            reason = reason.strip()
            if not owner or len(owner) > 128 or any(c in owner for c in "\x00\r\n"):
                raise ValidationError("owner must be a non-empty single-line string")
            if len(reason) > 1024 or any(c in reason for c in "\x00\r\n"):
                raise ValidationError(
                    "reason must be a single line of at most 1024 characters"
                )
        registry = self.state.registry()
        if owner is not None and name in registry["skills"]:
            raise ConflictError(
                f"skill {name!r} is still registered; remove it before assigning external ownership"
            )
        current = self.state.owner_managed_skills().get(name)
        desired = {"owner": owner, "reason": reason} if owner is not None else None
        changed = current != desired
        action = (
            "exclude-owner-managed" if owner is not None else "include-for-management"
        )
        result = {
            "operation": "exclude" if owner is not None else "include",
            "skill": name,
            "owner": owner,
            "reason": reason if owner is not None else None,
            "apply": apply,
            "changes": [Change(action, None, name, detail=owner).as_dict()]
            if changed
            else [],
        }
        if not apply or not changed:
            return result
        with self.state.exclusive_lock():
            registry = self.state.registry()
            if owner is not None and name in registry["skills"]:
                raise ConflictError(
                    f"skill {name!r} became registered; remove it before assigning external ownership"
                )
            config = read_json(self.state.config_path)
            raw = config.setdefault("owner_managed_skills", {})
            if not isinstance(raw, dict):
                raise StateError("config.owner_managed_skills must be a mapping")
            if owner is None:
                raw.pop(name, None)
            else:
                raw[name] = {"owner": owner, "reason": reason}
            atomic_write_json(self.state.config_path, config)
        return result

    def plan_register(
        self,
        pending: PendingManifest,
        targets: Iterable[str],
        *,
        replace: bool = False,
        sync: bool = False,
        on_conflict: str = "error",
    ) -> dict[str, Any]:
        plan, _, _ = self._plan_register(
            self.state.registry(), pending, targets,
            replace=replace, sync=sync, on_conflict=on_conflict,
        )
        return plan

    def _plan_register(
        self,
        registry: dict[str, Any],
        pending: PendingManifest,
        targets: Iterable[str],
        *,
        replace: bool,
        sync: bool,
        on_conflict: str,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], dict[tuple[str, str], AdapterResult]]:
        name = pending.name
        self._reject_owner_managed(name)
        selected = self._validate_targets(targets)
        for target in selected:
            bindings.assert_unbound(self.state, target, name)
        previous = registry["skills"].get(name)
        exists = previous is not None
        if pending.origin.get("type") == "local":
            source = Path(pending.origin["path"]).resolve()
            project_scope = self.state.config().get("scope", {}).get("type") == "project"
            if any(source == ensure_exact_child(self.state.target_specs()[target].root, name).resolve()
                   for target in selected if project_scope or target in (*SCOPED_TARGETS, *ENGINE_TARGETS)):
                raise ConflictError("source is the host deployment; use adopt for an existing native directory")
        if previous is not None:
            if previous.get("host_sources") or previous.get("origin", {}).get("type") in {"adopted-local", "local-package"}:
                raise ConflictError("use upgrade to preserve the adopted source")
            if previous.get("origin", {}).get("type") in LIBRARY_ORIGINS:
                raise ConflictError("use library upgrade to preserve existing host overlays")
            if not replace:
                raise ConflictError(
                    f"skill {name!r} is already registered; pass --replace to update it"
                )
            active_targets = set(previous.get("enabled_targets", []))
            active_targets.update(
                target for target, entries in registry["deployments"].items() if name in entries
            )
            omitted = sorted(active_targets - set(selected))
            if omitted:
                raise ConflictError(
                    f"replacement would drop targets for {name}: {', '.join(omitted)}; "
                    "keep them in --target or disable them explicitly before replacing"
                )
        now = utc_now()
        entry = {
            "manifest": pending.content_id,
            "target_manifests": {},
            "origin": pending.origin,
            "version": pending.version,
            "enabled_targets": selected,
            "created_at": previous.get("created_at", now) if previous else now,
            "updated_at": now,
        }
        if previous and previous.get("invocation"):
            entry["invocation"] = previous["invocation"]
        registry["skills"][name] = entry
        plan = {
            "operation": "register",
            "skill": name,
            "manifest": pending.content_id,
            "version": pending.version,
            "targets": selected,
            "replace": exists,
            "origin": pending.origin,
            "warnings": pending.warnings,
            "changes": [
                Change(
                    "update-source" if exists else "add-source",
                    None,
                    name,
                    detail=f"manifest {pending.content_id[:12]}",
                ).as_dict()
            ],
        }
        if not sync:
            return plan, [], {}
        sync_plan, operations, adapted = self._plan_sync(
            registry, [name], selected, on_conflict=on_conflict, pending=pending
        )
        plan["sync"] = {**sync_plan, "apply": False}
        return plan, operations, adapted

    def apply_register(
        self,
        pending: PendingManifest,
        targets: Iterable[str],
        *,
        replace: bool = False,
        sync: bool = False,
        on_conflict: str = "error",
    ) -> dict[str, Any]:
        with self.state.exclusive_lock():
            registry_before = self.state.registry()
            registry_after = deepcopy(registry_before)
            plan, operations, adapted = self._plan_register(
                registry_after, pending, targets,
                replace=replace, sync=sync, on_conflict=on_conflict,
            )
            self.state.persist_manifest(pending)
            if sync:
                transaction = self._apply_operations(
                    "sync", registry_before, registry_after, operations, adapted
                )
                plan["transaction"] = transaction
                plan["sync"].update(apply=True, transaction=transaction)
            else:
                self.state.save_registry(registry_after)
            return plan

    def _validate_targets(self, targets: Iterable[str]) -> list[str]:
        available = self.state.target_specs()
        selected: list[str] = []
        for target in targets:
            if target not in SUPPORTED_TARGETS or target not in available:
                raise ValidationError(f"unknown target: {target}")
            if target not in selected:
                selected.append(target)
        if not selected:
            raise ValidationError("at least one target is required")
        return selected

    def _entry_manifest(self, entry: dict[str, Any], target: str) -> str:
        variants = entry.get("target_manifests", {})
        if isinstance(variants, dict) and isinstance(variants.get(target), str):
            return variants[target]
        manifest_id = entry.get("manifest")
        if not isinstance(manifest_id, str):
            raise StateError("skill entry has no manifest")
        return manifest_id

    def _adapt_files(self, files, modes, target, origin, *, canonical_fallback=False):
        origin_type = origin.get("type")
        if origin_type == "local-package" or origin_type == "adopted-local" and origin.get("host") == target:
            return AdapterResult(files, modes, preserve_modes=True)
        if origin_type == "library-profile" and not canonical_fallback:
            return AdapterResult(files, modes)
        result = adapt_skill(files, modes, target)
        validate_adapted_skill(result, target)
        if target in NATIVE_TARGETS and CHECKSUM in files:
            if origin_type != "library-overlay":
                refresh_checksums(files, lambda _path: True, verify_original=True)
            result.files[CHECKSUM] = refresh_checksums(
                result.files, lambda _path: True, omit_codex_sidecar=True
            )
        return result

    def _adapt(self, name: str, entry: dict[str, Any], target: str) -> AdapterResult:
        manifest_id = self._entry_manifest(entry, target)
        files, modes = self.state.manifest_files(name, manifest_id)
        origin = entry.get("origin", {})
        canonical_fallback = (target in AUTHOR_FRONTMATTER_TARGETS
                              and origin.get("canonical_target", "universal") == "universal"
                              and target not in entry.get("target_manifests", {}))
        origin = entry.get("host_sources", {}).get(target, origin)
        result = self._adapt_files(files, modes, target, origin, canonical_fallback=canonical_fallback)
        if result.preserve_modes:
            result.directories = self.state.load_manifest(name, manifest_id).get("directories", {})
        if origin.get("type") == "local-package" and origin.get("policy_targets"):
            targets = origin["policy_targets"] if origin["host"] == target else [target]
            result, _ = translate_exact(result, targets, owner=target, override=entry.get("invocation", {}).get(target),
                                        in_place=origin.get("in_place", False) and origin["host"] == target)
        return apply_invocation(result, "codex" if target == "universal" else target,
                                entry.get("invocation", {}).get(target))

    def _adapt_pending(self, pending: PendingManifest, target: str, *, canonical_fallback=False) -> AdapterResult:
        files: dict[str, bytes] = {}
        modes: dict[str, int] = {}
        for record in pending.files:
            source = pending.source_paths[record.path]
            data = source.read_bytes()
            if len(data) != record.size or sha256_bytes(data) != record.sha256:
                raise StateError(f"upgrade source changed while planning: {source}")
            files[record.path] = data
            modes[record.path] = record.mode
        result = self._adapt_files(files, modes, target, pending.origin, canonical_fallback=canonical_fallback)
        if result.preserve_modes:
            result.directories = pending.directories
        if pending.origin.get("type") == "local-package" and pending.origin.get("policy_targets"):
            targets = pending.origin["policy_targets"] if pending.origin["host"] == target else [target]
            result, _ = translate_exact(result, targets, in_place=pending.origin.get("in_place", False)
                                        and pending.origin["host"] == target)
        return result

    def _entry_version(self, name: str, entry: dict[str, Any]) -> str | None:
        value = entry.get("version")
        if value is not None and str(value).strip():
            return str(value).strip()
        manifest_id = entry.get("manifest")
        if not isinstance(manifest_id, str):
            return None
        files, _ = self.state.manifest_files(name, manifest_id)
        skill_md = files.get("SKILL.md")
        if skill_md is None:
            return None
        frontmatter, _ = parse_skill_markdown(skill_md)
        metadata = frontmatter.get("metadata")
        raw = metadata.get("version") if isinstance(metadata, dict) else None
        if raw is None:
            raw = frontmatter.get("version")
        return str(raw).strip() if raw is not None and str(raw).strip() else None

    def _plan_upgrade_with_registry(
        self,
        pending: PendingManifest,
        registry: dict[str, Any],
        *,
        on_conflict: str,
    ) -> tuple[dict[str, Any], dict[tuple[str, str], AdapterResult], list[dict[str, Any]], dict[str, PendingManifest]]:
        if on_conflict not in {"error", "backup"}:
            raise ValidationError("--on-conflict must be 'error' or 'backup'")
        entry = registry["skills"].get(pending.name)
        if entry is None:
            raise ValidationError(f"skill is not registered: {pending.name}")
        if entry.get("origin", {}).get("type") in LIBRARY_ORIGINS:
            raise ValidationError(
                "library profiles must be upgraded in the library, preserving host overlays"
            )
        previous_manifest = entry.get("manifest")
        if not isinstance(previous_manifest, str):
            raise StateError(f"skill entry has no manifest: {pending.name}")
        source_changed = previous_manifest != pending.content_id
        origin_changed = entry.get("origin") != pending.origin
        canonical_changed = source_changed or origin_changed
        specs = self.state.target_specs()
        enabled_targets = sorted(set(entry.get("enabled_targets", [])))
        host_snapshots = {target: read_source(self.state, pending.name, target, origin)
                          for target, origin in entry.get("host_sources", {}).items()}
        retired_variants = (
            sorted(set(entry.get("target_manifests", {})) - set(host_snapshots))
            if canonical_changed and isinstance(entry.get("target_manifests"), dict)
            else []
        )
        changes: list[dict[str, Any]] = []
        warnings: list[str] = list(pending.warnings)
        adapted: dict[tuple[str, str], AdapterResult] = {}
        operations: list[dict[str, Any]] = []
        if source_changed:
            changes.append(
                Change(
                    "upgrade-source",
                    None,
                    pending.name,
                    detail=(
                        f"manifest {previous_manifest[:12]} -> "
                        f"{pending.content_id[:12]}"
                    ),
                ).as_dict()
            )
        elif origin_changed:
            changes.append(
                Change(
                    "upgrade-origin",
                    None,
                    pending.name,
                    detail="accept replacement source provenance",
                ).as_dict()
            )
        for target, snapshot in host_snapshots.items():
            if self._entry_manifest(entry, target) != snapshot.content_id:
                changes.append(Change("upgrade-native-source", target, pending.name).as_dict())
        for target in enabled_targets:
            bindings.assert_unbound(self.state, target, pending.name)
            if target not in specs:
                raise StateError(f"configured target is missing: {target}")
            target_pending = host_snapshots.get(target, pending)
            target_manifest = (target_pending.content_id if target in host_snapshots or canonical_changed
                               else self._entry_manifest(entry, target))
            result = (
                apply_invocation(self._adapt_pending(target_pending, target), "codex" if target == "universal" else target,
                                 entry.get("invocation", {}).get(target))
                if canonical_changed or target in host_snapshots
                else self._adapt(pending.name, entry, target)
            )
            adapted[(target, pending.name)] = result
            warnings.extend(
                f"{target}:{pending.name}: {item}" for item in result.warnings
            )
            desired = _desired_tree_hash(result)
            destination = ensure_exact_child(specs[target].root, pending.name)
            deployment = registry["deployments"].get(target, {}).get(pending.name)
            _check_recorded_path(deployment, destination, target, pending.name)
            current = _path_fingerprint(destination)
            check_drift(self.state, entry, target, deployment, current)
            if current is not None:
                if current == desired and layout_matches(destination, result.directories):
                    if deployment is None:
                        changes.append(
                            Change(
                                "adopt-matching",
                                target,
                                pending.name,
                                str(destination),
                                f"tree {desired[:12]}",
                            ).as_dict()
                        )
                    elif (deployment.get("tree_hash") != desired or deployment.get("manifest") !=
                            target_manifest):
                        changes.append(Change("refresh-deployment-record", target, pending.name, str(destination)).as_dict())
                    continue
                if deployment is None and on_conflict == "error":
                    raise ConflictError(
                        f"unmanaged destination differs: {destination}; "
                        "use --on-conflict backup"
                    )
                action = "replace-unmanaged" if deployment is None else "upgrade"
            else:
                action = "install"
            operations.append({
                "kind": "install", "target": target, "skill": pending.name,
                "destination": str(destination), "desired_tree_hash": desired, "previous_identity": current,
            })
            changes.append(
                Change(
                    action,
                    target,
                    pending.name,
                    str(destination),
                    f"tree {desired[:12]}",
                ).as_dict()
            )
        if canonical_changed or any(c["action"] == "upgrade-native-source" for c in changes):
            status = "update-available"
        elif changes:
            status = "redeploy-required"
        else:
            status = "current"
            changes.append(Change("current", None, pending.name).as_dict())
        return (
            {
                "operation": "upgrade",
                "skill": pending.name,
                "status": status,
                "previous_manifest": previous_manifest,
                "manifest": pending.content_id,
                "origin_changed": origin_changed,
                "previous_version": self._entry_version(pending.name, entry),
                "version": pending.version,
                "origin": pending.origin,
                "enabled_targets": enabled_targets,
                "retired_target_variants": retired_variants,
                "changes": changes,
                "warnings": sorted(set(warnings)),
                "on_conflict": on_conflict,
            },
            adapted,
            operations,
            host_snapshots,
        )

    def plan_upgrade(
        self, pending: PendingManifest, *, on_conflict: str = "error"
    ) -> dict[str, Any]:
        result, _, _, _ = self._plan_upgrade_with_registry(
            pending, self.state.registry(), on_conflict=on_conflict
        )
        result["apply"] = False
        return result

    def apply_upgrade(
        self, pending: PendingManifest, *, on_conflict: str = "error"
    ) -> dict[str, Any]:
        with self.state.exclusive_lock():
            registry_before = self.state.registry()
            plan, adapted, operations, host_snapshots = self._plan_upgrade_with_registry(
                pending, registry_before, on_conflict=on_conflict
            )
            source_changed = plan["previous_manifest"] != pending.content_id
            canonical_changed = source_changed or bool(plan["origin_changed"])
            deployment_changes = [
                item for item in plan["changes"] if item.get("target") is not None
            ]
            if not canonical_changed and not deployment_changes:
                plan["apply"] = True
                plan["transaction"] = None
                return plan
            if source_changed:
                self.state.persist_manifest(pending)
            registry_after = read_json(self.state.registry_path)
            entry_after = registry_after["skills"][pending.name]
            if canonical_changed:
                entry_after["manifest"] = pending.content_id
                entry_after["target_manifests"] = {}
                entry_after["origin"] = pending.origin
                entry_after["version"] = pending.version
                entry_after["updated_at"] = utc_now()
            for target, snapshot in host_snapshots.items():
                self.state.persist_manifest(snapshot)
                entry_after["target_manifests"][target] = snapshot.content_id
            specs = self.state.target_specs()
            for target in plan["enabled_targets"]:
                result = adapted[(target, pending.name)]
                desired = _desired_tree_hash(result)
                destination = ensure_exact_child(specs[target].root, pending.name)
                registry_after["deployments"].setdefault(target, {})[pending.name] = {
                    "path": str(destination),
                    "tree_hash": desired,
                    "manifest": self._entry_manifest(entry_after, target),
                    "deployed_at": utc_now(),
                    "adopted": False,
                }
            if operations or canonical_changed or deployment_changes:
                plan["transaction"] = self._apply_operations(
                    "upgrade", registry_before, registry_after, operations, adapted
                )
            else:
                self.state.save_registry(registry_after)
                plan["transaction"] = None
            plan["status"] = "upgraded" if plan["status"] == "update-available" else "redeployed"
            plan["apply"] = True
            return plan

    def _plan_origin_import(
        self,
        registry: dict[str, Any],
        origins: dict[str, dict[str, Any]],
        *,
        replace_origin: bool,
    ) -> dict[str, Any]:
        changes: list[dict[str, Any]] = []
        current: list[str] = []
        missing: list[str] = []
        conflicts: list[dict[str, str]] = []
        accepted: dict[str, dict[str, Any]] = {}
        replaceable_types = {"migration", "skills-cli", "vercel-skills"}
        for name, origin in sorted(origins.items()):
            entry = registry["skills"].get(name)
            if entry is None:
                missing.append(name)
                continue
            if not isinstance(origin, dict) or origin.get("type") != "vercel-skills":
                raise ValidationError(f"invalid Vercel origin for skill: {name}")
            if not isinstance(origin.get("source"), str):
                raise ValidationError(f"Vercel origin has no source for skill: {name}")
            previous = entry.get("origin", {})
            if previous == origin:
                current.append(name)
                continue
            previous_type = (
                str(previous.get("type")) if isinstance(previous, dict) else "invalid"
            )
            if (previous_type in LIBRARY_ORIGINS or previous_type in {"adopted-local", "local-package"}
                    or (previous_type not in replaceable_types and not replace_origin)):
                conflicts.append({"skill": name, "origin_type": previous_type})
                continue
            accepted[name] = origin
            changes.append(
                Change(
                    "replace-origin" if previous_type != "migration" else "link-origin",
                    None,
                    name,
                    detail=str(origin["source"]),
                ).as_dict()
            )
        return {
            "operation": "import-lock",
            "replace_origin": replace_origin,
            "accepted": accepted,
            "changes": changes,
            "current": current,
            "missing": missing,
            "conflicts": conflicts,
            "counts": {
                "lock_skills": len(origins),
                "linked": len(accepted),
                "current": len(current),
                "not_registered": len(missing),
                "conflicts": len(conflicts),
            },
        }

    def plan_import_origins(
        self,
        origins: dict[str, dict[str, Any]],
        *,
        replace_origin: bool = False,
    ) -> dict[str, Any]:
        result = self._plan_origin_import(
            self.state.registry(), origins, replace_origin=replace_origin
        )
        result["apply"] = False
        return result

    def apply_import_origins(
        self,
        origins: dict[str, dict[str, Any]],
        *,
        replace_origin: bool = False,
    ) -> dict[str, Any]:
        with self.state.exclusive_lock():
            registry_before = self.state.registry()
            result = self._plan_origin_import(
                registry_before, origins, replace_origin=replace_origin
            )
            if result["conflicts"]:
                names = ", ".join(item["skill"] for item in result["conflicts"])
                raise ConflictError(
                    f"lock import would replace authoritative origins for: {names}; "
                    "review and pass --replace-origin"
                )
            if not result["accepted"]:
                result["apply"] = True
                result["transaction"] = None
                return result
            registry_after = read_json(self.state.registry_path)
            now = utc_now()
            for name, origin in result["accepted"].items():
                registry_after["skills"][name]["origin"] = dict(origin)
                registry_after["skills"][name]["updated_at"] = now
            result["transaction"] = self._apply_operations(
                "import-lock", registry_before, registry_after, [], {}
            )
            result["apply"] = True
            return result

    def plan_sync(
        self,
        names: Iterable[str] | None = None,
        targets: Iterable[str] | None = None,
        *,
        on_conflict: str = "error",
    ) -> dict[str, Any]:
        plan, _, _ = self._plan_sync(
            self.state.registry(), names, targets, on_conflict=on_conflict
        )
        return plan

    def _plan_sync(
        self,
        registry: dict[str, Any],
        names: Iterable[str] | None,
        targets: Iterable[str] | None,
        *,
        on_conflict: str,
        pending: PendingManifest | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], dict[tuple[str, str], AdapterResult]]:
        if on_conflict not in {"error", "backup"}:
            raise ValidationError("--on-conflict must be 'error' or 'backup'")
        specs = self.state.target_specs()
        selected_names = sorted(set(names or registry["skills"].keys()))
        selected_targets = set(self._validate_targets(targets)) if targets else set(specs)
        changes: list[dict[str, Any]] = []
        warnings: list[str] = []
        operations: list[dict[str, Any]] = []
        adapted: dict[tuple[str, str], AdapterResult] = {}
        for name in selected_names:
            validate_skill_name(name)
            entry = registry["skills"].get(name)
            if entry is None:
                raise ValidationError(f"skill is not registered: {name}")
            enabled = set(entry.get("enabled_targets", []))
            for target in sorted(enabled & selected_targets):
                bindings.assert_unbound(self.state, target, name)
                if target not in specs:
                    raise StateError(f"configured target is missing: {target}")
                spec = specs[target]
                if name in spec.protected_names or name.startswith("."):
                    raise ConflictError(
                        f"refusing to manage protected skill {target}:{name}"
                    )
                destination = ensure_exact_child(spec.root, name)
                if pending is None:
                    result = self._adapt(name, entry, target)
                else:
                    result = apply_invocation(
                        self._adapt_pending(pending, target),
                        "codex" if target == "universal" else target,
                        entry.get("invocation", {}).get(target),
                    )
                warnings.extend(f"{target}:{name}: {item}" for item in result.warnings)
                desired = _desired_tree_hash(result)
                deployment = registry["deployments"].get(target, {}).get(name)
                _check_recorded_path(deployment, destination, target, name)
                manifest = self._entry_manifest(entry, target)
                current = _path_fingerprint(destination)
                check_drift(self.state, entry, target, deployment, current)
                matches = current == desired and layout_matches(destination, result.directories)
                if matches:
                    if deployment is None:
                        action = "adopt-identical"
                    elif (
                        deployment.get("path") != str(destination)
                        or deployment.get("tree_hash") != desired
                        or deployment.get("manifest") != manifest
                    ):
                        action = "refresh-deployment-record"
                    else:
                        continue
                elif current is not None:
                    if deployment is None and on_conflict == "error":
                        raise ConflictError(
                            f"unmanaged destination differs: {destination}; use --on-conflict backup"
                        )
                    action = "replace-unmanaged" if deployment is None else "update"
                else:
                    action = "install"
                changes.append(
                    Change(action, target, name, str(destination), f"tree {desired[:12]}").as_dict()
                )
                if not matches:
                    adapted[target, name] = result
                    operations.append({
                        "kind": "install", "target": target, "skill": name,
                        "destination": str(destination), "desired_tree_hash": desired,
                        "previous_identity": current,
                    })
                registry["deployments"].setdefault(target, {})[name] = {
                    "path": str(destination),
                    "tree_hash": desired,
                    "manifest": manifest,
                    "deployed_at": utc_now(),
                    "adopted": matches and (
                        deployment is None or deployment.get("adopted", False)
                    ),
                }
        plan = {
            "operation": "sync",
            "changes": changes,
            "warnings": sorted(set(warnings)),
            "on_conflict": on_conflict,
        }
        return plan, operations, adapted

    def apply_sync(
        self,
        names: Iterable[str] | None = None,
        targets: Iterable[str] | None = None,
        *,
        on_conflict: str = "error",
    ) -> dict[str, Any]:
        with self.state.exclusive_lock():
            registry_before = self.state.registry()
            registry_after = deepcopy(registry_before)
            plan, operations, adapted = self._plan_sync(
                registry_after, names, targets, on_conflict=on_conflict
            )
            plan["transaction"] = None
            if operations:
                plan["transaction"] = self._apply_operations(
                    "sync", registry_before, registry_after, operations, adapted
                )
            elif plan["changes"]:
                self.state.save_registry(registry_after)
            plan["apply"] = True
            return plan

    def _managed_destination(self, registry, target, name, *, repair_bytecode=False):
        bindings.assert_unbound(self.state, target, name)
        recorded = registry["deployments"].get(target, {}).get(name)
        destination = ensure_exact_child(self.state.target_specs()[target].root, name)
        if (not recorded or destination.is_symlink() or not destination.is_dir()
                or str(destination) != recorded.get("path")):
            raise ConflictError(f"deployment missing or changed outside Skills Papa: {target}/{name}")
        current, without_bytecode = tree_hashes(destination, classify_bytecode=repair_bytecode)
        check_drift(self.state, registry["skills"][name], target, recorded, current)
        if current != recorded["tree_hash"]:
            if not repair_bytecode or without_bytecode != recorded["tree_hash"]:
                raise ConflictError(f"deployment missing or changed outside Skills Papa: {target}/{name}")
            # Keep the complete preimage for the normal transactional backup and race check.
            recorded = {**recorded, "tree_hash": current, "extra_bytecode": True}
        return destination, recorded

    def _invocation_plan(self, policy, *, apply, expect_revision):
        before = self.state.registry()
        if expect_revision is not None and before["revision"] != expect_revision:
            raise ConflictError("registry revision changed since preview")
        after = deepcopy(before)
        changes, operations, adapted = [], [], {}
        if not isinstance(policy, dict) or not policy:
            raise ValidationError("policy must map targets to skill invocation modes")
        for selector, entries in sorted(policy.items()):
            if selector not in {"claude", "codex", "opencode", "qoder", "antigravity", "workbuddy", "cindy-codex", "cindy-pi", "codex-universal"}:
                raise ValidationError(f"unsupported invocation target: {selector}")
            target = "universal" if selector == "codex-universal" else selector
            adapter = "codex" if target == "universal" else target
            if not isinstance(entries, dict) or not entries:
                raise ValidationError(f"policy for {target} must map skill names to modes")
            for name, mode in sorted(entries.items()):
                validate_skill_name(name)
                if mode not in ("manual", "auto", "inherit"):
                    raise ValidationError(f"unsupported invocation mode: {target}/{name}")
                old_entry = before["skills"].get(name)
                if not old_entry or target not in old_entry.get("enabled_targets", []):
                    raise ValidationError(f"skill target is not enabled: {target}/{name}")
                self._reject_owner_managed(name)
                path, recorded = self._managed_destination(before, target, name)
                entry = after["skills"][name]
                modes = entry.setdefault("invocation", {})
                previous = modes.get(target)
                if mode == "inherit":
                    modes.pop(target, None)
                else:
                    modes[target] = mode
                if not modes:
                    entry.pop("invocation", None)
                if modes.get(target) == previous:
                    continue
                old_result = self._adapt(name, old_entry, target)
                result = self._adapt(name, entry, target)
                desired = _desired_tree_hash(result)
                changes.append({"target": target, "skill": name, "mode": mode,
                                **({"mode_source": "author-frontmatter"} if target == "workbuddy" else {}),
                                "before_mode": invocation_mode(old_result, adapter),
                                "effective_mode": invocation_mode(result, adapter),
                                "changes_tree": desired != recorded["tree_hash"]})
                if desired != recorded["tree_hash"]:
                    adapted[target, name] = result
                    operations.append({"kind": "install", "target": target, "skill": name,
                                       "destination": str(path), "desired_tree_hash": desired,
                                       "previous_tree_hash": recorded["tree_hash"]})
                    after["deployments"][target][name].update(tree_hash=desired, deployed_at=utc_now())
        tx = self._apply_operations("invocation", before, after, operations, adapted) if apply and changes else None
        return {"operation": "invocation", "apply": apply, "changes": changes, "transaction": tx,
                "registry_revision": before["revision"]}

    def invocation(self, policy, *, apply=False, expect_revision=None):
        with self.state.exclusive_lock() if apply else nullcontext():
            return self._invocation_plan(policy, apply=apply, expect_revision=expect_revision)

    def _write_generated(self, path: Path, data: bytes, mode: int) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(immutable_mode(mode))

    def _stage_skill(
        self, target: str, name: str, result: AdapterResult
    ) -> tuple[Path, dict[str, int]]:
        spec = self.state.target_specs()[target]
        spec.root.mkdir(parents=True, exist_ok=True)
        stage = Path(tempfile.mkdtemp(prefix=f".skills-papa-{name}-", dir=spec.root))
        strategies: dict[str, int] = defaultdict(int)
        try:
            for relative, data in sorted(result.files.items()):
                destination = stage / relative
                mode = result.modes.get(relative, 0o644)
                file_hash = sha256_bytes(data)
                object_path = self.state.object_path(file_hash, mode)
                if result.preserve_modes:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    destination.write_bytes(data)
                    destination.chmod(mode)
                    strategies["preserved-copy"] += 1
                elif (
                    relative != "SKILL.md"
                    and object_path.is_file()
                    and sha256_file(object_path) == file_hash
                ):
                    strategy = materialize_shared_file(object_path, destination, mode)
                    strategies[strategy] += 1
                else:
                    self._write_generated(destination, data, mode)
                    strategies["generated-copy"] += 1
            for relative in sorted(result.directories, key=lambda key: len(Path(key).parts), reverse=True):
                directory = stage / relative
                directory.mkdir(parents=True, exist_ok=True)
                directory.chmod(result.directories[relative])
            return stage, dict(strategies)
        except Exception:
            _remove_exact(stage)
            raise

    def _apply_operations(
        self,
        action: str,
        registry_before: dict[str, Any],
        registry_after: dict[str, Any],
        operations: list[dict[str, Any]],
        adapted: dict[tuple[str, str], AdapterResult],
    ) -> str:
        txid = transaction_id(action)
        backup_root = self.state.backups_dir / txid
        journal_path = self.state.transactions_dir / f"{txid}.json"
        journal: dict[str, Any] = {
            "schema_version": 1,
            "id": txid,
            "action": action,
            "status": "applying",
            "created_at": utc_now(),
            "registry_before": registry_before,
            "operations": [],
        }
        staged: dict[tuple[str, str], Path] = {}
        try:
            for operation in operations:
                key = (operation["target"], operation["skill"])
                if operation["kind"] == "install":
                    stage, strategies = self._stage_skill(*key, adapted[key])
                    staged[key] = stage
                    operation["stage"] = str(stage)
                    operation["materialization"] = strategies
                destination = Path(operation["destination"])
                if operation["kind"] == "install" and adapted[key].directories:
                    operation["desired_directories"] = adapted[key].directories
                    deployment = registry_after["deployments"].get(key[0], {}).get(key[1])
                    if deployment is not None:
                        deployment["directories"] = adapted[key].directories
                operation["backup"] = str(
                    backup_root / operation["target"] / operation["skill"]
                )
                if "previous_identity" not in operation:
                    if operation.get("expected_absent"):
                        operation["previous_identity"] = None
                    elif operation.get("previous_tree_hash") is not None:
                        operation["previous_identity"] = operation["previous_tree_hash"]
                    else:
                        operation["previous_identity"] = _path_fingerprint(destination)
                operation["had_previous"] = operation["previous_identity"] is not None
                journal["operations"].append(operation)
            atomic_write_json(journal_path, journal)
        except Exception:
            for stage in staged.values():
                if stage.exists() or stage.is_symlink():
                    _remove_exact(stage)
            raise
        applied: list[dict[str, Any]] = []
        try:
            specs = self.state.target_specs()
            for operation in journal["operations"]:
                target = operation["target"]
                name = operation["skill"]
                destination = ensure_exact_child(specs[target].root, name)
                if destination != _lexical_absolute(Path(operation["destination"])):
                    raise StateError(
                        f"journal destination does not match configured target: {destination}"
                    )
                backup = Path(operation["backup"])
                current = _path_fingerprint(destination)
                exists = current is not None
                if current != operation["previous_identity"]:
                    raise ConflictError(f"deployment changed during transaction: {target}/{name}")
                if exists:
                    _move_exact(destination, backup)
                # The backup rename is already a live change, even if install fails.
                applied.append(operation)
                if operation["kind"] == "install":
                    stage = staged[(target, name)]
                    os.replace(stage, destination)
                elif operation["kind"] != "remove":
                    raise StateError(
                        f"unknown transaction operation: {operation['kind']}"
                    )
                operation["applied"] = True
                atomic_write_json(journal_path, journal)
            self.state.save_registry(registry_after)
            journal["registry_after_revision"] = registry_after.get("revision")
            journal["registry_after_digest"] = _registry_digest(registry_after)
            journal["status"] = "completed"
            journal["completed_at"] = utc_now()
            atomic_write_json(journal_path, journal)
            return txid
        except Exception as exc:
            for operation in reversed(applied):
                destination = Path(operation["destination"])
                backup = Path(operation["backup"])
                if destination.exists() or destination.is_symlink():
                    _remove_exact(destination)
                if backup.exists() or backup.is_symlink():
                    _move_exact(backup, destination)
            for stage in staged.values():
                if stage.exists() or stage.is_symlink():
                    _remove_exact(stage)
            if read_json(self.state.registry_path) != registry_before:
                atomic_write_json(self.state.registry_path, registry_before)
            journal["status"] = "rolled-back-after-error"
            journal["error"] = str(exc)
            journal["completed_at"] = utc_now()
            atomic_write_json(journal_path, journal)
            raise

    def set_enabled(
        self,
        name: str,
        target: str,
        enabled: bool,
        *,
        apply: bool,
        on_conflict: str = "error",
        expect_revision: int | None = None,
        expect_path: str | None = None,
        expect_destination: str | None = None,
    ) -> dict[str, Any]:
        with self.state.exclusive_lock() if apply else nullcontext():
            if on_conflict not in {"error", "backup"}:
                raise ValidationError("--on-conflict must be 'error' or 'backup'")
            registry = self.state.registry()
            if expect_revision is not None and registry["revision"] != expect_revision:
                raise ConflictError("registry revision changed since preview")
            specs = self.state.target_specs()
            if name not in registry["skills"]:
                raise ValidationError(f"skill is not registered: {name}")
            if target not in specs:
                raise ValidationError(f"unknown target: {target}")
            bindings.assert_unbound(self.state, target, name)
            entry = registry["skills"][name]
            current = set(entry.get("enabled_targets", []))
            recorded = registry["deployments"].get(target, {}).get(name)
            destination = ensure_exact_child(specs[target].root, name)
            _check_recorded_path(recorded, destination, target, name)
            if expect_destination is not None and str(destination) != expect_destination:
                raise ConflictError(f"deployment destination changed since preview: {target}/{name}")
            current_tree = _path_fingerprint(destination)
            check_drift(self.state, entry, target, recorded, current_tree)
            path_fingerprint = current_tree or "absent"
            if expect_path is not None and path_fingerprint != expect_path:
                raise ConflictError(f"deployment changed since preview: {target}/{name}")
            action = "enable" if enabled else "disable"
            changes: list[dict[str, Any]] = []
            if enabled and target not in current:
                if entry.get("origin", {}).get("type") in LIBRARY_ORIGINS:
                    from .library import assert_published_profile

                    if target not in entry.get("host_sources", {}):
                        assert_published_profile(self, name, target, entry)
                changes.append(Change("enable", target, name, str(destination)).as_dict())
            elif not enabled and (target in current or recorded is not None):
                changes.append(Change("disable", target, name, str(destination)).as_dict())
            result = {"operation": action, "changes": changes, "apply": apply,
                      "registry_revision": registry["revision"], "path_fingerprint": path_fingerprint}
            if not changes:
                return result
            registry_before = registry
            registry_after = deepcopy(registry)
            entry_after = registry_after["skills"][name]
            enabled_targets = set(entry_after.get("enabled_targets", []))
            if enabled:
                enabled_targets.add(target)
                entry_after["enabled_targets"] = sorted(enabled_targets)
                adapted = self._adapt(name, entry_after, target)
                desired = _desired_tree_hash(adapted)
                deployment = registry_after["deployments"].get(target, {}).get(name)
                if current_tree is not None:
                    if current_tree == desired and layout_matches(destination, adapted.directories):
                        if not apply:
                            return result
                        registry_after["deployments"].setdefault(target, {})[name] = {
                            "path": str(destination),
                            "tree_hash": desired,
                            "manifest": self._entry_manifest(entry_after, target),
                            "deployed_at": utc_now(),
                            "adopted": deployment is None,
                        }
                        result["transaction"] = self._apply_operations(
                            "enable", registry_before, registry_after, [], {}
                        )
                        return result
                    if deployment is None and on_conflict == "error":
                        raise ConflictError(
                            f"unmanaged destination differs: {destination}; "
                            "use --on-conflict backup"
                        )
                if not apply:
                    return result
                operation = {
                    "kind": "install", "previous_identity": current_tree,
                    "target": target,
                    "skill": name,
                    "destination": str(destination),
                    "desired_tree_hash": desired,
                }
                registry_after["deployments"].setdefault(target, {})[name] = {
                    "path": str(destination),
                    "tree_hash": desired,
                    "manifest": self._entry_manifest(entry_after, target),
                    "deployed_at": utc_now(),
                    "adopted": False,
                }
                result["transaction"] = self._apply_operations(
                    "enable",
                    registry_before,
                    registry_after,
                    [operation],
                    {(target, name): adapted},
                )
                return result
            if not apply:
                return result
            enabled_targets.discard(target)
            entry_after["enabled_targets"] = sorted(enabled_targets)
            deployment = registry_after["deployments"].get(target, {}).pop(name, None)
            operations: list[dict[str, Any]] = []
            if deployment and current_tree is not None:
                operations.append(
                    {
                        "kind": "remove",
                        "target": target,
                        "skill": name,
                        "destination": str(destination),
                        "previous_identity": current_tree,
                    }
                )
            result["transaction"] = self._apply_operations(
                "disable", registry_before, registry_after, operations, {}
            )
            return result

    def remove(self, name: str, *, apply: bool) -> dict[str, Any]:
        with self.state.exclusive_lock() if apply else nullcontext():
            registry = self.state.registry()
            entry = registry["skills"].get(name)
            if entry is None:
                raise ValidationError(f"skill is not registered: {name}")
            specs = self.state.target_specs()
            operations: list[dict[str, Any]] = []
            changes: list[dict[str, Any]] = []
            for target, deployments in registry["deployments"].items():
                if name not in deployments:
                    continue
                bindings.assert_unbound(self.state, target, name)
                if target not in specs:
                    raise ConflictError(f"deployment target missing from config: {target}/{name}")
                destination = ensure_exact_child(specs[target].root, name)
                _check_recorded_path(deployments[name], destination, target, name)
                check_drift(self.state, entry, target, deployments[name], _path_fingerprint(destination))
                changes.append(
                    Change("remove-deployment", target, name, str(destination)).as_dict()
                )
                if destination.exists() or destination.is_symlink():
                    operations.append(
                        {
                            "kind": "remove",
                            "target": target,
                            "skill": name,
                            "destination": str(destination),
                        }
                    )
            changes.append(Change("unregister", None, name).as_dict())
            result = {"operation": "remove", "changes": changes, "apply": apply}
            if not apply:
                return result
            registry_before = registry
            registry_after = deepcopy(registry)
            registry_after["skills"].pop(name, None)
            for deployments in registry_after["deployments"].values():
                if isinstance(deployments, dict):
                    deployments.pop(name, None)
            if operations:
                result["transaction"] = self._apply_operations(
                    "remove", registry_before, registry_after, operations, {}
                )
            else:
                self.state.save_registry(registry_after)
                result["transaction"] = None
            return result

    def _plan_rollback(
        self, txid: str
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[tuple[dict[str, Any], Path, Path]]]:
        if "/" in txid or ".." in txid:
            raise ValidationError("invalid transaction id")
        journal_path = self.state.transactions_dir / f"{txid}.json"
        journal = read_json(journal_path)
        if not isinstance(journal, dict) or journal.get("id") != txid:
            raise ValidationError(f"transaction not found: {txid}")
        if journal.get("status") != "completed":
            raise ConflictError(
                f"transaction is not rollback-ready: {journal.get('status')}"
            )
        current_registry = self.state.registry()
        revision = current_registry["revision"]
        expected = journal.get("registry_after_revision")
        digest = _registry_digest(current_registry)
        if revision != expected:
            # Follow only completed rollbacks that restored this exact registry payload.
            receipts = {}
            for file in self.state.transactions_dir.glob("rollback-*.json"):
                receipt = read_json(file)
                if receipt.get("status") == "completed" and receipt.get("restored_digest") == digest:
                    receipts[receipt.get("registry_after_revision")] = receipt.get("restored_revision")
            while revision != expected and revision in receipts:
                prior = receipts[revision]
                if type(prior) is not int or prior >= revision:
                    break
                revision = prior
        if revision != expected or journal.get("registry_after_digest", digest) != digest:
            raise ConflictError(
                "cannot roll back an out-of-order transaction; newer registry changes exist"
            )
        registry_before = journal.get("registry_before")
        if not isinstance(registry_before, dict):
            raise StateError("transaction has no registry snapshot")
        specs = self.state.target_specs()
        changes: list[dict[str, Any]] = []
        checked: list[tuple[dict[str, Any], Path, Path]] = []
        for item in reversed(journal.get("operations", [])):
            target = item["target"]
            name = item["skill"]
            bindings.assert_unbound(self.state, target, name)
            if target not in specs:
                raise StateError(f"transaction references unknown target: {target}")
            destination = ensure_exact_child(specs[target].root, name)
            if destination != _lexical_absolute(Path(item["destination"])):
                raise StateError(f"transaction target moved since creation: {target}:{name}")
            backup = _lexical_absolute(Path(item["backup"]))
            expected_backup = self.state.backups_dir / txid / target / name
            if backup != expected_backup:
                raise StateError(f"unsafe rollback backup path: {backup}")
            if item.get("had_previous") and not (backup.exists() or backup.is_symlink()):
                raise StateError(f"rollback backup is missing: {backup}")
            if item.get("kind") == "install" and not destination.exists():
                raise ConflictError(f"rollback destination is missing: {destination}")
            if destination.exists() or destination.is_symlink():
                if item.get("kind") != "install" or not destination.is_dir() or destination.is_symlink():
                    raise ConflictError(
                        f"rollback destination changed outside Skills Papa: {destination}"
                    )
                expected_tree = item.get("desired_tree_hash")
                if (not isinstance(expected_tree, str) or tree_hash(destination) != expected_tree
                        or not layout_matches(destination, item.get("desired_directories"))):
                    raise ConflictError(f"rollback destination has drifted: {destination}")
            preimage = item.get("previous_identity", item.get("previous_tree_hash"))
            if preimage is not None and _path_fingerprint(backup) != preimage:
                raise StateError(f"rollback backup has drifted: {backup}")
            checked.append((item, destination, backup))
            changes.append(Change("restore", target, name, str(destination)).as_dict())
        if not changes:
            changes.append(
                {
                    "action": "restore-registry",
                    "skill": "*",
                    "detail": f"registry snapshot from {txid}",
                }
            )
        result = {
            "operation": "rollback",
            "transaction": txid,
            "changes": changes,
            "apply": False,
        }
        return result, journal, registry_before, checked

    def rollback(self, txid: str, *, apply: bool) -> dict[str, Any]:
        if not apply:
            self.state.require_no_unfinished_transactions()
            result, _, _, _ = self._plan_rollback(txid)
            return result
        with self.state.exclusive_lock():
            result, _, _, checked = self._plan_rollback(txid)
            rollback_id = transaction_id("rollback")
            rollback_backup = self.state.backups_dir / rollback_id
            operations = []
            for item, destination, backup in checked:
                original = _path_fingerprint(backup) if item["had_previous"] else None
                operations.append({
                    "target": item["target"], "skill": item["skill"], "destination": str(destination),
                    "installed": item.get("desired_tree_hash") if item["kind"] == "install" else None,
                    "original": original,
                })
            rollback_journal = {
                "schema_version": 1, "id": rollback_id, "action": "rollback",
                "status": "applying", "created_at": utc_now(), "source_transaction": txid,
                "backup_root": str(rollback_backup), "operations": operations,
                "registry_start_revision": self.state.registry()["revision"],
            }
            atomic_write_json(self.state.transactions_dir / f"{rollback_id}.json", rollback_journal)
            self._resume_rollback(rollback_journal, apply=True)
            result.update(apply=True, rollback_id=rollback_id)
            return result

    def _resume_rollback(self, journal: dict[str, Any], *, apply: bool) -> None:
        source_id = journal["source_transaction"]
        if not isinstance(source_id, str) or "/" in source_id or ".." in source_id:
            raise StateError("invalid rollback source transaction")
        source_path = self.state.transactions_dir / f"{source_id}.json"
        source = read_json(source_path)
        if not isinstance(source, dict) or source.get("id") != source_id or (
            source.get("status") != "completed"
            and not (source.get("status") == "rolled-back" and source.get("rollback_id") == journal["id"])
        ):
            raise StateError(f"rollback source transaction changed: {source_id}")
        registry = self.state.registry()
        snapshot = source["registry_before"]
        revision = journal.get("registry_start_revision", source["registry_after_revision"])
        registry_restored = registry["revision"] == revision + 1 and registry == {
            **snapshot, "revision": revision + 1, "updated_at": registry["updated_at"],
        }
        if not registry_restored and (registry["revision"] != revision or
                source.get("registry_after_digest", _registry_digest(registry)) != _registry_digest(registry)):
            raise ConflictError("registry changed during rollback")

        specs = self.state.target_specs()
        moves: list[tuple[Path, Path, str, bool]] = []
        for item in journal["operations"]:
            name, target = item["skill"], item["target"]
            if target not in specs:
                raise StateError(f"rollback references unknown target: {target}")
            destination = ensure_exact_child(specs[target].root, name)
            if str(destination) != item["destination"]:
                raise StateError(f"rollback target moved: {target}/{name}")
            backup = self.state.backups_dir / source_id / target / name
            saved = self.state.backups_dir / journal["id"] / target / name
            installed, original = item["installed"], item["original"]
            observed = tuple(_path_fingerprint(path) for path in (destination, backup, saved))
            if observed == (original, None, installed):
                continue
            if original is not None and observed == (original, original, installed):
                # A cross-device restore published the copy before retiring its source.
                moves.append((backup, destination, original, True))
                continue
            if installed is not None and observed == (installed, original, installed):
                # The installed tree is already saved. Retire the checked duplicate.
                moves.append((destination, saved, installed, True))
            elif observed == (installed, original, None):
                if installed is not None:
                    moves.append((destination, saved, installed, False))
            elif observed != (None, original, installed):
                raise ConflictError(f"rollback files have changed: {target}/{name}")
            if original is not None:
                moves.append((backup, destination, original, False))

        if apply:
            for origin, destination, identity, duplicate in moves:
                if (_path_fingerprint(origin) != identity
                        or _path_fingerprint(destination) != (identity if duplicate else None)):
                    raise ConflictError(f"rollback files changed during recovery: {origin}")
                if duplicate:
                    with tempfile.TemporaryDirectory(
                        prefix=".skills-papa-move-", dir=origin.parent, ignore_cleanup_errors=True
                    ) as retired:
                        os.replace(origin, Path(retired) / "payload")
                else:
                    _move_exact(origin, destination)
            if not registry_restored:
                self.state.save_registry(deepcopy(snapshot))
            if source.get("status") != "rolled-back":
                source.update(status="rolled-back", rolled_back_at=utc_now(), rollback_id=journal["id"])
                atomic_write_json(source_path, source)
            journal.update(status="completed", completed_at=utc_now(), registry_after_revision=revision + 1,
                           restored_revision=snapshot["revision"], restored_digest=_registry_digest(snapshot))
            atomic_write_json(self.state.transactions_dir / f"{journal['id']}.json", journal)

    def recover(self, txid: str, *, apply: bool) -> dict[str, Any]:
        if "/" in txid or ".." in txid:
            raise ValidationError("invalid transaction id")
        journal_path = self.state.transactions_dir / f"{txid}.json"
        with self.state.exclusive_lock(allow_unfinished=True) if apply else nullcontext():
            journal = read_json(journal_path)
            if not isinstance(journal, dict) or journal.get("id") != txid:
                raise ValidationError(f"transaction not found: {txid}")
            if journal.get("status") != "applying":
                raise ConflictError(
                    f"transaction does not require recovery: {journal.get('status')}"
                )
            if journal.get("action") == "rollback":
                self._resume_rollback(journal, apply=apply)
                return {
                    "operation": "recover", "transaction": txid, "apply": apply,
                    "changes": [Change("finish-rollback", item["target"], item["skill"],
                                       item["destination"]).as_dict() for item in journal["operations"]],
                }
            changes: list[dict[str, Any]] = []
            result = {"operation": "recover", "transaction": txid, "changes": changes, "apply": apply}
            registry_before = journal.get("registry_before")
            if not isinstance(registry_before, dict):
                raise StateError("transaction has no registry snapshot")
            current_registry = self.state.registry()
            if (current_registry != registry_before and
                    current_registry.get("revision") != registry_before.get("revision", 0) + 1):
                raise ConflictError("registry changed after the interrupted transaction")
            specs = self.state.target_specs()
            checked: list[
                tuple[Path, Path, Path | None, str | None, str | None, bool, bool]
            ] = []
            learned_preimage = False
            for item in reversed(journal.get("operations", [])):
                target = item["target"]
                name = item["skill"]
                if target not in specs:
                    raise StateError(f"transaction references unknown target: {target}")
                destination = ensure_exact_child(specs[target].root, name)
                if destination != _lexical_absolute(Path(item["destination"])):
                    raise StateError(
                        f"transaction target moved since creation: {target}:{name}"
                    )
                backup = _lexical_absolute(Path(item["backup"]))
                expected_backup = self.state.backups_dir / txid / target / name
                if backup != expected_backup:
                    raise StateError(f"unsafe recovery backup path: {backup}")
                stage_value = item.get("stage")
                stage: Path | None = None
                if stage_value:
                    stage = _lexical_absolute(Path(stage_value))
                    if (stage.parent != specs[target].root.expanduser().resolve()
                            or not stage.name.startswith(f".skills-papa-{name}-")):
                        raise StateError(f"unsafe staged path in journal: {stage}")
                had_previous = item.get("had_previous")
                previous = item.get("previous_identity", item.get("previous_tree_hash"))
                current = _path_fingerprint(destination)
                backed = _path_fingerprint(backup)
                if backed is not None:
                    if not had_previous or (previous is not None and backed != previous):
                        raise StateError(f"recovery backup has drifted: {backup}")
                    if previous is None:
                        # Older journals did not record an identity for preexisting files or links.
                        item["previous_identity"] = backed
                        learned_preimage = True
                elif had_previous and item.get("applied") and (
                    previous is None or current != previous
                ):
                    raise StateError(f"recovery backup is missing: {backup}")

                restore = backed is not None and current != backed
                retire = current is not None and (not had_previous or restore)
                staged = stage is not None and (stage.exists() or stage.is_symlink())
                if retire:
                    if item.get("kind") != "install" or current != item.get("desired_tree_hash"):
                        raise ConflictError(f"recovery destination has drifted: {destination}")
                    if stage is None:
                        raise StateError(f"recovery has no staging path for: {destination}")
                    if staged:
                        raise ConflictError(f"recovery staging path is occupied: {stage}")
                if restore or retire or staged:
                    changes.append(Change("recover", target, name, str(destination)).as_dict())
                    checked.append((destination, backup, stage, current, backed, retire, restore))
            if current_registry != registry_before and not changes:
                changes.append(Change("restore-registry", None, "*").as_dict())
            if not apply:
                return result
            if learned_preimage:
                atomic_write_json(journal_path, journal)
            for destination, backup, stage, current, backed, retire, restore in checked:
                if _path_fingerprint(destination) != current or _path_fingerprint(backup) != backed:
                    raise ConflictError(f"deployment changed during recovery: {destination}")
                if retire:
                    assert stage is not None
                    if stage.exists() or stage.is_symlink():
                        raise ConflictError(f"recovery staging path is occupied: {stage}")
                    # The recorded stage is on the target volume and was vacated on publish.
                    os.replace(destination, stage)
                if restore:
                    if destination.exists() or destination.is_symlink():
                        raise ConflictError(f"recovery destination became occupied: {destination}")
                    _move_exact(backup, destination)
                if stage is not None and (stage.exists() or stage.is_symlink()):
                    _remove_exact(stage)
            if self.state.registry() != registry_before:
                atomic_write_json(self.state.registry_path, registry_before)
            journal["status"] = "recovered"
            journal["recovered_at"] = utc_now()
            atomic_write_json(journal_path, journal)
            return result

    def status(self) -> dict[str, Any]:
        registry = self.state.registry()
        specs = self.state.target_specs()
        skills: list[dict[str, Any]] = []
        for name, entry in sorted(registry["skills"].items()):
            deployments: dict[str, Any] = {}
            for target in sorted(set(entry.get("enabled_targets", [])) | set(specs)):
                deployment = registry["deployments"].get(target, {}).get(name)
                if deployment is None:
                    deployments[target] = {"status": "not-deployed"}
                    continue
                destination = Path(deployment["path"])
                if destination.is_symlink() or not destination.is_dir():
                    deployments[target] = {
                        "status": "missing",
                        "path": str(destination),
                    }
                    continue
                current, without_bytecode = tree_hashes(destination)
                deployments[target] = {
                    "status": "ok"
                    if current == deployment.get("tree_hash")
                    else "drifted",
                    "path": str(destination),
                    "expected": deployment.get("tree_hash"),
                    "actual": current,
                }
                expected = deployment.get("tree_hash")
                if current == expected:
                    try:
                        check_drift(self.state, entry, target, deployment, current)
                    except ConflictError:
                        deployments[target].update(status="drifted", drift_kind="directory-layout")
                if current != expected and without_bytecode == expected:
                    deployments[target]["drift_kind"] = "extra-python-bytecode"
            skills.append(
                {
                    "name": name,
                    "manifest": entry.get("manifest"),
                    "version": self._entry_version(name, entry),
                    "enabled_targets": entry.get("enabled_targets", []),
                    "origin": entry.get("origin", {}),
                    **({"host_sources": entry["host_sources"]} if entry.get("host_sources") else {}),
                    "deployments": deployments,
                }
            )
        return {
            "state_home": str(self.state.home),
            "skills": skills,
            "count": len(skills),
            "owner_managed_skills": self.state.owner_managed_skills(),
            **bindings.inventory(self.state, registry),
            **project_links.inventory(self.state),
        }

    def doctor(self) -> dict[str, Any]:
        registry = self.state.registry()
        errors: list[str] = []
        warnings: list[str] = []
        specs = self.state.target_specs()
        for name, entry in sorted(registry["skills"].items()):
            manifest_ids = {entry.get("manifest")}
            variants = entry.get("target_manifests", {})
            if isinstance(variants, dict):
                manifest_ids.update(variants.values())
            for manifest_id in manifest_ids:
                if not isinstance(manifest_id, str):
                    errors.append(f"{name}: invalid manifest reference")
                    continue
                try:
                    manifest = self.state.load_manifest(name, manifest_id)
                    for raw in manifest["files"]:
                        record = FileRecord.from_dict(raw)
                        obj = self.state.object_path(record.sha256, record.mode)
                        if not obj.is_file():
                            errors.append(f"{name}: missing object {record.sha256}")
                        elif sha256_file(obj) != record.sha256:
                            errors.append(f"{name}: corrupt object {record.sha256}")
                except SkillsPapaError as exc:
                    errors.append(f"{name}: {exc}")
            for target in entry.get("enabled_targets", []):
                try:
                    result = self._adapt(name, entry, target)
                    warnings.extend(
                        f"{target}:{name}: {item}" for item in result.warnings
                    )
                    if target in entry.get("invocation", {}):
                        deployment = registry["deployments"].get(target, {}).get(name, {})
                        if _desired_tree_hash(result) != deployment.get("tree_hash"):
                            errors.append(f"{target}:{name}: deployment does not match invocation policy")
                except SkillsPapaError as exc:
                    errors.append(f"{target}:{name}: {exc}")
        for target, deployments in registry["deployments"].items():
            if target not in specs:
                errors.append(f"deployment references unknown target: {target}")
                continue
            for name, deployment in deployments.items():
                expected_path = ensure_exact_child(specs[target].root, name)
                if expected_path != _lexical_absolute(Path(deployment.get("path", ""))):
                    errors.append(
                        f"{target}:{name}: deployment path does not match config"
                    )
                    continue
                if expected_path.is_symlink() or not expected_path.is_dir():
                    errors.append(f"{target}:{name}: deployment is missing")
                    continue
                actual, without_bytecode = tree_hashes(expected_path)
                if actual == deployment.get("tree_hash"):
                    try:
                        check_drift(self.state, registry["skills"].get(name, {}), target, deployment, actual)
                    except SkillsPapaError as exc:
                        errors.append(f"{target}:{name}: {exc}")
                else:
                    detail = "deployed tree has drifted"
                    if without_bytecode == deployment.get("tree_hash"):
                        detail += " (extra Python bytecode only)"
                    errors.append(f"{target}:{name}: {detail}")
        for journal_path in sorted(self.state.transactions_dir.glob("*.json")):
            journal = read_json(journal_path)
            if isinstance(journal, dict) and journal.get("status") == "applying":
                errors.append(
                    f"unfinished transaction requires inspection: {journal.get('id')}"
                )
        for target, spec in specs.items():
            if not spec.root.is_dir():
                continue
            for stage in spec.root.glob(".skills-papa-*"):
                warnings.append(f"{target}: stale staging directory: {stage}")
        binding_report = bindings.inventory(self.state, registry)
        errors.extend(binding_report.get("binding_errors", []))
        links = project_links.inventory(self.state)
        errors.extend(links["project_link_errors"])
        errors.extend(links.get("native_link_errors", []))
        return {
            **binding_report, **links,
            "ok": not errors,
            "errors": errors,
            "warnings": sorted(set(warnings)),
            "checked_skills": len(registry["skills"]),
        }

    def audit(self) -> dict[str, Any]:
        specs = self.state.target_specs()
        owner_managed = self.state.owner_managed_skills()
        records: dict[str, dict[str, Any]] = defaultdict(dict)
        errors: list[dict[str, str]] = []
        legacy_backups: list[dict[str, str]] = []
        inode_groups: dict[tuple[int, int], list[str]] = defaultdict(list)
        for target, spec in specs.items():
            if not spec.root.is_dir():
                continue
            for skill_dir in sorted(spec.root.iterdir()):
                if (
                    skill_dir.name.startswith(".")
                    or skill_dir.name in spec.protected_names
                ):
                    continue
                if _is_legacy_backup_name(skill_dir.name):
                    legacy_backups.append(
                        {
                            "target": target,
                            "name": skill_dir.name,
                            "path": str(skill_dir),
                        }
                    )
                    continue
                skill_md = skill_dir / "SKILL.md"
                if not skill_md.is_file():
                    continue
                try:
                    frontmatter, _ = parse_skill_markdown(skill_md.read_bytes())
                    name = str(frontmatter["name"])
                    if skill_dir.name != name:
                        raise ValidationError(
                            f"directory name {skill_dir.name!r} does not match skill name {name!r}"
                        )
                    digest = tree_hash(skill_dir)
                    records[name][target] = {
                        "path": str(skill_dir),
                        "tree_hash": digest,
                    }
                    if target in (*NATIVE_TARGETS, *ENGINE_TARGETS):
                        records[name][target]["kind"] = "symlink" if skill_dir.is_symlink() else "directory"
                    file_stat = skill_md.stat()
                    inode_groups[(file_stat.st_dev, file_stat.st_ino)].append(
                        f"{target}:{name}"
                    )
                except (OSError, SkillsPapaError) as exc:
                    errors.append(
                        {"target": target, "path": str(skill_dir), "error": str(exc)}
                    )
        divergent = {
            name: variants
            for name, variants in records.items()
            if name not in owner_managed
            and len({item["tree_hash"] for item in variants.values()}) > 1
        }
        shared = [items for items in inode_groups.values() if len(items) > 1]
        return {
            "targets": {name: str(spec.root) for name, spec in specs.items()},
            "skills": records,
            "skill_count": len(records),
            "divergent": divergent,
            "divergent_count": len(divergent),
            "shared_inode_groups": shared,
            "shared_inode_group_count": len(shared),
            "legacy_backups": legacy_backups,
            "legacy_backup_count": len(legacy_backups),
            "errors": errors,
            "owner_managed": {
                name: {
                    "policy": owner_managed[name],
                    "placements": records.get(name, {}),
                }
                for name in sorted(owner_managed)
            },
            "owner_managed_count": len(owner_managed),
        }

    def migrate(self, *, apply: bool, replace: bool = False) -> dict[str, Any]:
        specs = self.state.target_specs()
        owner_managed = self.state.owner_managed_skills()
        registered = self.state.registry()["skills"]
        occurrences: dict[str, dict[str, PendingManifest]] = defaultdict(dict)
        invalid: list[dict[str, str]] = []
        skipped_owner_managed: list[dict[str, str]] = []
        skipped_library_managed: list[dict[str, str]] = []
        linked_skills: list[dict[str, str]] = []
        native_candidates: list[dict[str, str]] = []
        project_scope = self.state.config().get("scope", {}).get("type") == "project"
        for target, spec in specs.items():
            if not spec.root.is_dir():
                continue
            for skill_dir in sorted(spec.root.iterdir()):
                if (
                    skill_dir.name.startswith(".")
                    or skill_dir.name in spec.protected_names
                    or _is_legacy_backup_name(skill_dir.name)
                ):
                    continue
                if skill_dir.name in owner_managed:
                    skipped_owner_managed.append(
                        {
                            "target": target,
                            "skill": skill_dir.name,
                            "path": str(skill_dir),
                            "owner": owner_managed[skill_dir.name]["owner"],
                        }
                    )
                    continue
                if not (skill_dir / "SKILL.md").is_file():
                    continue
                if target in (*NATIVE_TARGETS, *ENGINE_TARGETS) and skill_dir.is_symlink():
                    linked_skills.append({"target": target, "skill": skill_dir.name, "path": str(skill_dir)})
                    continue
                existing = registered.get(skill_dir.name, {})
                origin_type = existing.get("origin", {}).get("type")
                if target in (*SCOPED_TARGETS, *ENGINE_TARGETS) or project_scope:
                    native_candidates.append({"target": target, "skill": skill_dir.name, "path": str(skill_dir)})
                    continue
                if origin_type in LIBRARY_ORIGINS or origin_type == "adopted-local" or existing.get("host_sources"):
                    skipped_library_managed.append({
                        "target": target, "skill": skill_dir.name, "path": str(skill_dir),
                        "origin_type": origin_type,
                    })
                    continue
                try:
                    pending = self.state.build_pending_manifest(
                        skill_dir,
                        origin={
                            "type": "migration",
                            "target": target,
                            "path": str(skill_dir),
                        },
                    )
                    occurrences[pending.name][target] = pending
                except (OSError, SkillsPapaError) as exc:
                    invalid.append(
                        {"target": target, "path": str(skill_dir), "error": str(exc)}
                    )
        priority = ("universal", "claude", "codex", "opencode", *NATIVE_TARGETS)
        changes: list[dict[str, Any]] = []
        summaries: dict[str, Any] = {}
        for name, variants in sorted(occurrences.items()):
            canonical_target = next(target for target in priority if target in variants)
            canonical = variants[canonical_target]
            divergent_targets = {
                target: pending.content_id
                for target, pending in variants.items()
                if pending.content_id != canonical.content_id
            }
            summaries[name] = {
                "canonical_target": canonical_target,
                "manifest": canonical.content_id,
                "targets": sorted(variants),
                "target_variants": divergent_targets,
            }
            changes.append(
                Change(
                    "adopt" if not divergent_targets else "adopt-with-variants",
                    None,
                    name,
                    detail=f"from {canonical_target}",
                ).as_dict()
            )
        result = {
            "operation": "migrate",
            "apply": apply,
            "skills": summaries,
            "changes": changes,
            "invalid": invalid,
            "invalid_count": len(invalid),
            "owner_managed": skipped_owner_managed,
            "owner_managed_count": len(skipped_owner_managed),
            "library_managed": skipped_library_managed,
            "library_managed_count": len(skipped_library_managed),
            "linked_skills": linked_skills,
            "native_adoption_candidates": native_candidates,
        }
        if not apply or not occurrences:
            return result
        with self.state.exclusive_lock():
            registry = self.state.registry()
            newly_excluded = set(self.state.owner_managed_skills()) & set(occurrences)
            if newly_excluded:
                raise ConflictError(
                    "migration candidates became owner-managed: "
                    + ", ".join(sorted(newly_excluded))
                )
            for name in sorted(occurrences):
                existing = registry["skills"].get(name)
                if existing is None:
                    continue
                if (existing.get("origin", {}).get("type") in LIBRARY_ORIGINS | {"adopted-local"}
                        or existing.get("host_sources")):
                    raise ConflictError(f"migration candidate became library-managed: {name}")
                if not replace:
                    raise ConflictError(
                        f"migration would replace registered skill {name!r}; pass --replace"
                    )
            for name, variants in sorted(occurrences.items()):
                canonical_target = summaries[name]["canonical_target"]
                canonical = variants[canonical_target]
                for pending in variants.values():
                    self.state.persist_manifest(pending)
                now = utc_now()
                existing = registry["skills"].get(name)
                target_manifests = {
                    target: pending.content_id
                    for target, pending in variants.items()
                    if pending.content_id != canonical.content_id
                }
                registry["skills"][name] = {
                    "manifest": canonical.content_id,
                    "target_manifests": target_manifests,
                    "origin": {
                        "type": "migration",
                        "canonical_target": canonical_target,
                        "sources": {
                            target: str(pending.source_paths["SKILL.md"].parent)
                            for target, pending in variants.items()
                        },
                    },
                    "enabled_targets": sorted(variants),
                    "created_at": existing.get("created_at", now) if existing else now,
                    "updated_at": now,
                }
                for target, pending in variants.items():
                    destination = ensure_exact_child(specs[target].root, name)
                    registry["deployments"].setdefault(target, {})[name] = {
                        "path": str(destination),
                        "tree_hash": tree_hash(destination),
                        "manifest": pending.content_id,
                        "deployed_at": now,
                        "adopted": True,
                    }
            self.state.save_registry(registry)
        return result

    def export(
        self, name: str, destination: Path, *, target: str | None = None, apply: bool = True
    ) -> dict[str, Any]:
        validate_skill_name(name)
        if target is not None:
            self._validate_targets([target])
        entry = self.state.registry()["skills"].get(name)
        if entry is None:
            raise ValidationError(f"skill is not registered: {name}")
        destination = _lexical_absolute(destination)
        if destination.exists() or destination.is_symlink():
            raise ConflictError(f"export destination already exists: {destination}")
        for parent in destination.parents:
            if parent.is_dir():
                break
            if parent.exists() or parent.is_symlink():
                raise ConflictError(f"export parent is not a directory: {parent}")
        manifest_id = self._entry_manifest(entry, target) if target else entry["manifest"]
        files, modes = self.state.manifest_files(name, manifest_id)
        if apply:
            destination.mkdir(parents=True)
            try:
                for relative, data in files.items():
                    output = destination / relative
                    output.parent.mkdir(parents=True, exist_ok=True)
                    output.write_bytes(data)
                    output.chmod(modes[relative])
                directories = self.state.load_manifest(name, manifest_id).get("directories", {})
                for relative in sorted(directories, key=lambda key: len(Path(key).parts), reverse=True):
                    folder = destination / relative
                    folder.mkdir(parents=True, exist_ok=True)
                    folder.chmod(directories[relative])
            except Exception:
                _remove_exact(destination)
                raise
        return {
            "operation": "export", "apply": apply, "skill": name,
            "target_variant": target, "destination": str(destination), "manifest": manifest_id,
            "changes": [{"action": "export", "skill": name, "target": target, "path": str(destination)}],
        }

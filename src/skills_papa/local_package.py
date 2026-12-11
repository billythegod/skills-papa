"""Inspect and deploy one exact, local skill package without replacing other authorities."""
from __future__ import annotations

import os
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

from . import bindings, project_links
from .adoption import check_drift, layout_matches
from .errors import ConflictError, ValidationError
from .invocation import apply_invocation, invocation_mode, translate_exact
from .manager import (
    LIBRARY_ORIGINS,
    Manager,
    _check_recorded_path,
    _desired_tree_hash,
    _path_fingerprint,
)
from .scopes import enroll, resolve_target, select
from .state import State, empty_registry
from .util import content_id, ensure_exact_child, sha256_bytes, utc_now


class _PreviewState(State):
    """Read the configuration of an unenrolled project without creating any state files."""
    def __init__(self, proposal):
        super().__init__(Path(proposal["state_home"]))
        self.proposal = proposal

    def config(self):
        return self.proposal["config"]

    def registry(self):
        return empty_registry()


def inspect(state, source):
    supplied = Path(os.path.abspath(source.expanduser()))
    resolved = supplied.resolve(strict=True)
    origin = {"type": "local-package", "path": str(supplied), "resolved": str(resolved)}
    pending = state.build_pending_manifest(resolved, origin=origin)
    fingerprint = sha256_bytes(f"{supplied}\0{resolved}\0{pending.content_id}".encode())
    return pending, {"skill": pending.name, "version": pending.version, "source": str(supplied),
                     "source_resolved": str(resolved), "source_fingerprint": fingerprint,
                     "snapshot": pending.content_id}


def _compatible(package, result):
    # Native installations can be read-only. Preserve their permissions on adoption.
    return (set(result.files) == set(package.source_paths) and all(
        sha256_bytes(result.files[row.path]) == row.sha256
        and (result.modes[row.path] & 0o111) == (row.mode & 0o111)
        for row in package.files
    ) and (not result.directories or set(result.directories) == set(package.directories)))


def _destination_fingerprint(path, file_hash):
    if not path.is_dir():
        return file_hash or "absent"
    resolved = path.resolve(strict=True)
    layout = [(".", "", resolved.stat().st_mode & 0o7777)]
    layout.extend((item.relative_to(resolved).as_posix(), "", item.stat().st_mode & 0o7777)
                  for item in resolved.rglob("*") if not item.is_symlink() and item.is_dir())
    if path.is_symlink():
        from .util import tree_hash
        file_hash = f"{file_hash}:{resolved}:{tree_hash(resolved)}"
    return sha256_bytes(f"{file_hash}:{content_id(layout)}".encode())


def _assert_expected(expected, actual, what):
    if expected is not None and expected != actual:
        raise ConflictError(f"{what} changed since preview")


def _profile_owns(state, name, target, entry):
    if entry.get("origin", {}).get("type") not in LIBRARY_ORIGINS:
        return False
    from .library import _profile
    _, _, prepared, _, _ = _profile(state, name, entry)
    return target in prepared


def _link_owner(state, target, name, destination):
    source = destination.resolve(strict=True)
    record = project_links.reference(state, target, name)
    if record:
        if (record["path"] != str(destination) or record["source"] != str(source)
                or record["rawLink"] != os.readlink(destination)):
            raise ConflictError("Registered native reference has moved; inspect its original owner")
        return ("native-link" if record["kind"] == "external-link" else "project-link"), str(state.home)
    if target == "cindy":
        for row in bindings._catalog(state)["bindings"].values():
            if row["entry"] == str(destination):
                if row["source"] != str(source):
                    raise ConflictError("The Cindy binding now points to a different source")
                return "cindy-binding", str(state.home)
    states = [state]
    if state.config().get("scope", {}).get("type") == "project":
        states.append(State(state.home.parents[2]))
    for bank in states:
        reg = bank.registry()
        for items in reg["deployments"].values():
            row = items.get(name)
            if row and Path(row["path"]) == source and not Path(row["path"]).is_symlink():
                from .util import tree_hash
                if tree_hash(source) != row["tree_hash"]:
                    raise ConflictError("The registered deployment used by this link has drifted")
                return "registered-deployment", row["path"]
        entry = reg["skills"].get(name, {})
        for origin in (entry.get("origin", {}), *entry.get("host_sources", {}).values()):
            if origin.get("type") == "adopted-local" and origin.get("path") == str(source):
                return "registered-editable-source", str(source)
    return None, None


def _translate_plan(plan, raw, targets, owner, override, *, in_place):
    result, reports = translate_exact(raw, targets, owner=owner, override=override, in_place=in_place)
    if reports:
        summary = next((report for report in reports if report["target"] == owner), reports[0])
        plan["policy_translation"] = {**summary, "readers": reports}
    return result


def deploy(state, args, *, apply):
    manager = Manager(state)
    with state.exclusive_lock() if apply else nullcontext():
        pending, info = inspect(state, args.source)
        name = pending.name
        target = resolve_target(state, args.target)
        manager._validate_targets([target])
        manager._reject_owner_managed(name)
        spec = state.target_specs()[target]
        if name in spec.protected_names:
            raise ConflictError(f"protected skill: {target}/{name}")
        destination = ensure_exact_child(spec.root, name)
        before = state.registry()
        entry = before["skills"].get(name, {})
        recorded = before["deployments"].get(target, {}).get(name)
        _check_recorded_path(recorded, destination, target, name)
        current = _path_fingerprint(destination)
        fingerprint = _destination_fingerprint(destination, current)
        if destination.is_symlink():
            link_owner, owner_path = _link_owner(state, target, name, destination)
            catalog = project_links._catalog(project_links.native_state(state, target))
            link_revision = catalog.get("entry_revisions", {}).get(name, catalog.get("heads", {}).get(name))
            fingerprint = sha256_bytes(f"{fingerprint}:{link_revision}:{link_owner}:{owner_path}".encode())
        _assert_expected(args.expect_source, info["source_fingerprint"], "source package")
        _assert_expected(args.expect_revision, before["revision"], "registry revision")
        _assert_expected(args.expect_destination, str(destination), "destination path")
        _assert_expected(args.expect_path, fingerprint, "destination")
        plan = {**info, "operation": "deploy-local", "apply": apply, "target": target,
                "requested_target": args.target, "destination": str(destination),
                "registry_revision": before["revision"], "path_fingerprint": fingerprint,
                "changes": [], "transaction": None}
        source_result = manager._adapt_pending(pending, target)
        owns = (recorded or target in entry.get("enabled_targets", ()) or target in entry.get("target_manifests", {})
                or target in entry.get("host_sources", {}) or _profile_owns(state, name, target, entry))
        readers = state.config().get("scope", {}).get("readers", [target])
        previous = entry.get("host_sources", {}).get(target, entry.get("origin", {}))
        saved_readers = previous.get("policy_targets", ()) if previous.get("host") == target else ()
        policy_targets = list(dict.fromkeys((target, *readers, *saved_readers, *args.reader)))
        override = entry.get("invocation", {}).get(target)
        if destination.is_symlink():
            _translate_plan(plan, source_result, policy_targets, target, override, in_place=True)
            if owns:
                raise ConflictError(f"registered variant has an external discovery link: {destination}; inspect its owner")
            linked = state.build_pending_manifest(destination, origin={"type": "local-package"}, expected_name=name)
            if not _compatible(linked, source_result):
                raise ConflictError(f"external discovery link has different contents: {destination}; keep its source or select another root")
            plan.update(link_source=str(destination.resolve()), link_authority=link_owner, managed=False)
            if link_owner:
                referenced = link_owner in {"native-link", "project-link", "cindy-binding"}
                return {**plan, "status": "external-link", "authority_path": owner_path,
                        "managed": referenced, "link_entry_managed": referenced,
                        "content_managed": link_owner == "registered-deployment"}
            ref = SimpleNamespace(command="native-link", verb="adopt", identifier=name, target=target,
                                  path=destination, source=destination.resolve(), source_owner=None,
                                  apply=apply, expect_revision=None, expect_fingerprint=None)
            receipt = project_links.run(state, ref, locked=apply)
            return {**plan, "status": "adopt-link", "changes": receipt["changes"], "managed": apply,
                    "link_authority": "native-link", "link_entry_managed": apply, "content_managed": False,
                    "rollback_command": "native-link", "transaction": receipt["transaction"]}

        bindings.assert_unbound(state, target, name)
        origin = {**pending.origin, "host": target, "snapshot": pending.content_id, "input_snapshot": pending.content_id}
        same_source = (previous.get("type") == "local-package" and previous.get("host") == target
                       and all(previous.get(key) == origin[key] for key in ("path", "resolved")))
        same_input = pending.content_id == previous.get("input_snapshot", previous.get("snapshot"))
        in_place = (current is not None and not recorded or owns and not same_source
                    or same_input and previous.get("in_place", False))
        desired = _translate_plan(plan, source_result, policy_targets, target, override, in_place=bool(in_place))
        origin.update(policy_targets=policy_targets, in_place=bool(in_place))
        if recorded and current is not None:
            check_drift(state, entry, target, recorded, current)
            if current != recorded["tree_hash"]:
                raise ConflictError(f"registered destination changed outside Skills Papa: {destination}")
        if owns:
            registered = manager._adapt(name, entry, target)
            same_payload = _compatible(pending, registered)
            # A stored invocation override can alter the deployed files after import.
            if not same_payload and not same_input and not same_source:
                raise ConflictError(f"{target}/{name} already has a different registered variant; use its registered source and upgrade, or choose a different project root")
            if not same_source or (same_input and set(policy_targets) == set(saved_readers)):
                return _publish_registered(manager, before, entry, target, plan, registered, current, apply)

        desired = apply_invocation(desired, "codex" if target == "universal" else target,
                                   entry.get("invocation", {}).get(target))
        if owns and same_source:
            plan["executable_changes"] = [
                {"file": file, "before": registered.modes.get(file, 0) & 0o111,
                 "after": desired.modes.get(file, 0) & 0o111}
                for file in sorted(registered.files.keys() | desired.files.keys())
                if (registered.modes.get(file, 0) ^ desired.modes.get(file, 0)) & 0o111
            ]
            adapter = "codex" if target == "universal" else target
            if adapter in {"codex", "claude", "opencode", "qoder", "workbuddy", "antigravity"}:
                plan["invocation"] = {"before": invocation_mode(registered, adapter),
                                      "after": invocation_mode(desired, adapter),
                                      "override": entry.get("invocation", {}).get(target)}
        if current is not None and not recorded:
            if not destination.is_dir():
                raise ConflictError(f"destination contains an unmanaged file: {destination}")
            installed = state.build_pending_manifest(destination, origin={"type": "local-package"}, expected_name=name)
            if not _compatible(installed, desired):
                raise ConflictError(f"unmanaged destination differs: {destination}; adopt its existing directory, or choose another root")
            if installed.content_id != pending.content_id:
                # Keep the existing native layout and modes as the managed variant.
                pending = installed
                origin["snapshot"] = installed.content_id
                desired = manager._adapt_pending(installed, target)
        pending.origin = origin
        now = utc_now()
        after = deepcopy(before)
        if not entry:
            after["skills"][name] = {"manifest": pending.content_id, "origin": origin, "version": pending.version,
                                     "target_manifests": {}, "enabled_targets": [], "created_at": now}
        row = after["skills"][name]
        if same_source and entry.get("origin") == previous and set(entry["enabled_targets"]) <= {target} and not (
            set(entry.get("target_manifests", {})) - {target}
        ):
            row.update(origin=origin, manifest=pending.content_id, version=pending.version)
        row.setdefault("host_sources", {})[target] = origin
        row.setdefault("target_manifests", {})[target] = pending.content_id
        row["enabled_targets"] = sorted({*row["enabled_targets"], target})
        row["updated_at"] = now
        if apply:
            state.persist_manifest(pending)
        return _commit(manager, before, after, target, plan, desired, current, apply)


def _publish_registered(manager, before, entry, target, plan, result, current, apply):
    name = plan["skill"]
    recorded = before["deployments"].get(target, {}).get(name)
    if current is not None:
        if current != _desired_tree_hash(result) or not layout_matches(plan["destination"], result.directories):
            raise ConflictError(f"destination differs from the registered variant: {plan['destination']}")
        if recorded and target in entry.get("enabled_targets", ()):
            return {**plan, "status": "current", "managed": True}
    after = deepcopy(before)
    row = after["skills"][name]
    row["enabled_targets"] = sorted({*entry["enabled_targets"], target})
    row["updated_at"] = utc_now()
    return _commit(manager, before, after, target, plan, result, current, apply)


def _commit(manager, before, after, target, plan, result, current, apply):
    name, path = plan["skill"], plan["destination"]
    desired = _desired_tree_hash(result)
    matches = current == desired and layout_matches(path, result.directories)
    action = "adopt-identical" if matches else "update" if current else "install"
    plan.update(status=action, managed=True, changes=[{"action": action, "skill": name, "target": target, "path": path}])
    details = [f"{item['file']} execute bits {item['before']:03o} -> {item['after']:03o}"
               for item in plan.get("executable_changes", [])]
    policy = plan.get("policy_translation", {})
    for report in policy.get("readers", []):
        details.append(f"{report['target']} {report['source_mode']} -> {report['target_mode']} ({report['status']})")
    invocation = plan.get("invocation")
    if invocation and invocation["before"] != invocation["after"]:
        details.append(f"invocation {invocation['before']} -> {invocation['after']}")
    if details:
        plan["changes"][0]["detail"] = ", ".join(details)
    if not apply:
        return plan
    entry = after["skills"][name]
    after["deployments"].setdefault(target, {})[name] = {
        "path": path, "tree_hash": desired, "manifest": manager._entry_manifest(entry, target),
        "deployed_at": utc_now(), "adopted": matches,
    }
    operations = [] if matches else [{"kind": "install", "target": target, "skill": name, "destination": path,
                                      "desired_tree_hash": desired, "previous_identity": current}]
    if matches and (_destination_fingerprint(Path(path), _path_fingerprint(Path(path))) != plan["path_fingerprint"]
                    or not layout_matches(path, result.directories)):
        raise ConflictError(f"destination changed during adoption: {path}")
    plan["transaction"] = manager._apply_operations("deploy-local", before, after, operations, {(target, name): result})
    return plan


def run(main, project, root, args):
    main.require_initialized()
    if args.command == "inspect-local":
        _, result = inspect(main, args.source)
        return {**result, "operation": "inspect-local"}
    if project is None:
        return deploy(main, args, apply=args.apply)
    host = args.host or args.target
    try:
        state = select(main, project, host, root)
    except ValidationError as exc:
        if root is None or "no enrolled root" not in str(exc):
            raise
        proposal = enroll(main, project, {host: str(root)}, False, host, root, args.reader)
        preview_state = _PreviewState(proposal)
        plan = deploy(preview_state, args, apply=False)
        plan["scope_enrollment"] = proposal["config"]["scope"]
        if not args.apply or not plan["changes"]:
            return plan
        enroll(main, project, {host: str(root)}, True, host, root, args.reader)
        state = select(main, project, host, root)
        return {**deploy(state, args, apply=True), "scope_enrollment": plan["scope_enrollment"]}
    return deploy(state, args, apply=args.apply)

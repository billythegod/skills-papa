"""Capture existing skills as a base plus per-host deltas and deploy via Skills Papa."""

import argparse
import copy
import json
import os
import shutil
import sys
import tempfile
from contextlib import nullcontext
from pathlib import Path

from .errors import SkillsPapaError
from .invocation import apply_invocation
from .library import _snapshot, upgrade_libraries
from .manager import Manager, _desired_tree_hash
from .state import State
from .util import atomic_write_json, tree_hash, utc_now, validate_skill_name

TARGETS = ("universal", "claude", "codex", "opencode")


def _overlay_names(state):
    return tuple(sorted(
        name for name, row in state.registry()["skills"].items()
        if row.get("origin", {}).get("type") == "library-overlay"
    ))


def _selected_names(state, args):
    names = tuple(dict.fromkeys(getattr(args, "skills", None) or ()))
    for name in names:
        validate_skill_name(name)
    if names:
        return names
    established = _overlay_names(state)
    if established:
        return established
    raise ValueError("Specify the skill names to capture")


def records(pending):
    return {r.path: (r.sha256, r.mode & 0o555) for r in pending.files}


def clone(source, dest, mode):
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, dest)
    dest.chmod(mode)


def capture(state, manager, names):
    inputs = {}
    plan = {}
    for name in names:
        manager._reject_owner_managed(name)
        profiles = {}
        for target in TARGETS:
            path = state.target_specs()[target].root / name
            if path.is_symlink():
                raise ValueError(f"Expected a real directory: {path}")
            profiles[target] = state.build_pending_manifest(path, expected_name=name)
        base = records(profiles["universal"])
        per_host = {}
        for target, snapshot in profiles.items():
            current = records(snapshot)
            adapted = manager._adapt_pending(snapshot, target)
            support_changes = [
                rel
                for rel, (digest, _) in current.items()
                if rel not in ("SKILL.md", "agents/openai.yaml")
                and (
                    rel not in adapted.files
                    or adapted.files[rel] != snapshot.source_paths[rel].read_bytes()
                )
            ]
            if support_changes:
                raise ValueError(
                    f"Adapter changed support files for {name}/{target}: {support_changes}"
                )
            overlay = sorted(rel for rel in current if base.get(rel) != current[rel])
            removed = sorted(base.keys() - current.keys())
            per_host[target] = {
                "version": snapshot.version,
                "shared": len(current) - len(overlay),
                "overlay": overlay,
                "removed": removed,
            }
        plan[name] = per_host
        inputs[name] = profiles
    return inputs, plan


def assemble(directory, inputs, plan):
    for name, profiles in inputs.items():
        skill = directory / name
        base = skill / "base" / name
        versions = profiles["universal"]
        for r in versions.files:
            clone(versions.source_paths[r.path], base / r.path, r.mode | 0o200)
        meta = {"name": name, "targets": {}}
        for target, snapshot in profiles.items():
            delta = plan[name][target]
            overlay = skill / "overlays" / target
            overlay_files = set(delta["overlay"])
            meta["targets"][target] = {
                "remove": delta["removed"],
                "version": delta["version"],
            }
            for r in snapshot.files:
                if r.path in overlay_files:
                    clone(
                        snapshot.source_paths[r.path], overlay / r.path, r.mode | 0o200
                    )
        atomic_write_json(skill / "profiles.json", meta)


def publish_batch(state, manager, names, *, kind, apply):
    full = kind == "library-profile"
    result = upgrade_libraries(
        manager,
        names,
        apply=apply,
        expected_origin=kind,
        action="library-profile-publish" if full else "library-publish",
    )
    if result["transaction"]:
        print(result["transaction"])
        return
    host_key = "host" if full else "target"
    rows = {
        (r["skill"], r["target"]): {
            "skill": r["skill"],
            host_key: r["target"],
            "version": r["version"],
        }
        for r in result["deployments"]
    }
    for plan in result["skills"]:
        for change in plan["changes"]:
            key = (plan["skill"], change["target"])
            if key not in rows:
                rows[key] = {
                    "skill": key[0],
                    host_key: key[1],
                    "action": change["action"],
                }
    print(json.dumps(list(rows.values()), ensure_ascii=False, indent=2))


def deploy(state, manager, directory, inputs, plan):
    before = state.registry()
    after = copy.deepcopy(before)
    operations = []
    adapted = {}
    with tempfile.TemporaryDirectory(dir=state.home, prefix="library-build-") as temp:
        for name, profiles in inputs.items():
            skill = directory / name
            base = skill / "base" / name
            origin = {
                "type": "library-overlay",
                "path": str(directory / name),
                "canonical_target": "universal",
            }
            snapshots = {}
            old = before["skills"].get(name, {})
            manager._reject_owner_managed(name)
            for target, original in profiles.items():
                source = Path(temp) / target / name
                delta = plan[name][target]
                overlay_files = set(delta["overlay"])
                for r in original.files:
                    parent = (
                        skill / "overlays" / target if r.path in overlay_files else base
                    )
                    clone(parent / r.path, source / r.path, r.mode)
                snapshot = state.build_pending_manifest(
                    source, origin=origin, expected_name=name
                )
                if records(snapshot) != records(original):
                    raise ValueError(
                        f"Build diverged from local files: {name}/{target}"
                    )
                snapshot, result = _snapshot(manager, source, name, target, origin)
                result = apply_invocation(
                    result,
                    "codex" if target == "universal" else target,
                    old.get("invocation", {}).get(target),
                )
                snapshots[target] = snapshot
                state.persist_manifest(snapshot)
                adapted[target, name] = result
                desired = _desired_tree_hash(result)
                destination = state.target_specs()[target].root / name
                expected = state.build_pending_manifest(destination, expected_name=name)
                if records(expected) != records(original):
                    raise ValueError(f"Live source changed: {name}/{target}")
                previous = tree_hash(destination)
                if previous != desired:
                    operations.append(
                        {
                            "kind": "install",
                            "target": target,
                            "skill": name,
                            "destination": str(destination),
                            "desired_tree_hash": desired,
                            "previous_tree_hash": previous,
                        }
                    )
                after["deployments"].setdefault(target, {})[name] = {
                    "path": str(destination),
                    "tree_hash": desired,
                    "manifest": snapshot.content_id,
                    "deployed_at": utc_now(),
                    "adopted": False,
                }
            canonical = snapshots["universal"]
            after["skills"][name] = {
                "manifest": canonical.content_id,
                "origin": origin,
                "target_manifests": {
                    t: s.content_id
                    for t, s in snapshots.items()
                    if s.content_id != canonical.content_id
                },
                "enabled_targets": sorted(TARGETS),
                "version": canonical.version,
                "created_at": old.get("created_at", utc_now()),
                "updated_at": utc_now(),
            }
            if old.get("invocation"):
                after["skills"][name]["invocation"] = old["invocation"]
        return manager._apply_operations(
            "library-pilot", before, after, operations, adapted
        )


def publish_pilot(state, manager, args):
    library = state.home / "library"
    with state.exclusive_lock() if args.apply else nullcontext():
        names = _selected_names(state, args)
        if args.publish:
            publish_batch(state, manager, names, kind="library-overlay", apply=args.apply)
            return
        established = any(
            (library / name).exists() or (library / name).is_symlink() for name in names
        )
        if established:
            if args.apply:
                raise ValueError(
                    "A pilot source directory is already present; use --publish"
                )
            print(
                "Existing pilot sources detected. Showing the host inventory. "
                "Use --publish to preview a release from the library.",
                file=sys.stderr,
            )
        inputs, plan = capture(state, manager, names)
        if not args.apply:
            print(json.dumps(plan, ensure_ascii=False, indent=2))
            return
        with tempfile.TemporaryDirectory(
            dir=state.home, prefix="library-source-"
        ) as temp:
            staged = Path(temp)
            assemble(staged, inputs, plan)
            library.mkdir(mode=0o700, exist_ok=True)
            installed = []
            try:
                for name in names:
                    (staged / name).rename(library / name)
                    installed.append(name)
                tx = deploy(state, manager, library, inputs, plan)
            except Exception:
                # Preserve adopted sources when a transaction is still pending recovery.
                state.require_no_unfinished_transactions()
                registry = state.registry()["skills"]
                for name in reversed(installed):
                    root = library / name
                    if registry.get(name, {}).get("origin", {}).get("path") != str(
                        root
                    ):
                        root.rename(staged / name)
                raise
    print(tx)


def run_publisher(script, state_home):
    """Keep the two historical script interfaces bound to the running implementation."""
    full = script == "publish-profiles.py"
    if not full and script != "publish.py":
        raise ValueError(f"Unknown publisher: {script}")
    parser = argparse.ArgumentParser(
        prog=script,
        description=(
            "Publish established skill profiles."
            if full
            else "Capture or publish library overlay skills."
        ),
    )
    if full:
        parser.add_argument(
            "skills",
            nargs="+",
            help="Profile names, or 'all' for all full-library profiles",
        )
    else:
        parser.add_argument(
            "skills",
            nargs="*",
            help="Skill names to capture (defaults to registered library-overlay profiles)",
        )
        parser.add_argument(
            "--publish",
            action="store_true",
            help="Publish the established source profiles",
        )
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.apply and os.environ.get("SKILLS_PAPA_ALLOW_HARDLINKS") == "1":
        parser.error("Keep hardlinks disabled for library publication")
    state = State(state_home)
    manager = Manager(state)
    try:
        if full:
            registry = state.registry()["skills"]
            names = (
                sorted(
                    name
                    for name, row in registry.items()
                    if row["origin"].get("type") == "library-profile"
                )
                if args.skills == ["all"]
                else sorted(set(args.skills))
            )
            publish_batch(
                state, manager, names, kind="library-profile", apply=args.apply
            )
        else:
            publish_pilot(state, manager, args)
    except (SkillsPapaError, ValueError, OSError) as exc:
        parser.exit(2, f"{script}: {exc}\n")

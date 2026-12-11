from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from .errors import SkillsPapaError, ValidationError
from .fetch import resolve_source
from .library import upgrade_library
from .manager import LIBRARY_ORIGINS, Manager
from .models import (
    DEFAULT_ENABLED_TARGETS,
    DISTRIBUTION_TARGETS,
    PROJECT_HOSTS,
    SUPPORTED_TARGETS,
    VERSION,
)
from .state import State
from .vercel import (
    default_vercel_lock_path,
    read_vercel_lock,
    vercel_package_from_config,
)


class UsageError(SkillsPapaError):
    """Invalid command-line arguments."""


class _JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise UsageError(message)


def default_state_home() -> Path:
    configured = os.environ.get("SKILLS_PAPA_HOME")
    return Path(configured) if configured else Path.home() / ".local/share/skills-papa"


def _target_override(value: str) -> tuple[str, str]:
    if "=" not in value:
        raise argparse.ArgumentTypeError("target override must be NAME=PATH")
    name, path = value.split("=", 1)
    if not name or not path:
        raise argparse.ArgumentTypeError("target override must be NAME=PATH")
    return name, path


def build_parser(*, json_errors: bool = False) -> argparse.ArgumentParser:
    parser_type = _JsonArgumentParser if json_errors else argparse.ArgumentParser
    parser = parser_type(
        prog="skills-papa",
        description="Safely manage Agent Skills across multiple coding agents.",
    )
    parser.add_argument("--host", choices=PROJECT_HOSTS, help="select an enrolled project host")
    parser.add_argument("--root", type=Path, help="select an enrolled project skill root")
    parser.add_argument("--project", type=Path, help="select the exact project registry")
    parser.add_argument("--home", type=Path, help="state directory")
    parser.add_argument(
        "--json", action="store_true", help="emit machine-readable JSON"
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    native_links = subparsers.add_parser("binding", help="manage registered native skill links")
    from .bindings import configure

    configure(native_links)
    from .project_links import configure as configure_project_links
    configure_project_links(subparsers.add_parser("project-link", help="manage references to project-owned skill links"))
    configure_project_links(subparsers.add_parser("native-link", help="register native links and pin their physical sources"))
    subparsers.add_parser("scopes", help="list the user and enrolled project registries")
    adopt = subparsers.add_parser("adopt", help="register an existing native directory and keep its files intact")
    adopt.add_argument("skill")
    adopt.add_argument("--target", choices=SUPPORTED_TARGETS, required=True)
    adopt.add_argument("--expect-path", help="require this tree fingerprint")
    adopt.add_argument("--expect-revision", type=int)
    adopt.add_argument("--apply", action="store_true")
    init_parser = subparsers.add_parser(
        "init", help="initialize an isolated Skills Papa state"
    )
    init_parser.add_argument("--reader", action="append", choices=PROJECT_HOSTS, default=[])
    inspect = subparsers.add_parser("inspect-local", help="inspect an exact local skill package")
    inspect.add_argument("source", type=Path)
    deploy = subparsers.add_parser("deploy-local", help="deploy an exact local package to a single target")
    deploy.add_argument("source", type=Path)
    deploy.add_argument("--target", choices=DISTRIBUTION_TARGETS, required=True)
    deploy.add_argument("--reader", action="append", choices=PROJECT_HOSTS, default=[])
    deploy.add_argument("--expect-path")
    deploy.add_argument("--expect-source")
    deploy.add_argument("--expect-destination")
    deploy.add_argument("--expect-revision", type=int)
    deploy.add_argument("--apply", action="store_true")
    init_parser.add_argument(
        "--target", action="append", default=[], type=_target_override
    )
    init_parser.add_argument(
        "--apply", action="store_true", help="write the state directory"
    )

    add_parser = subparsers.add_parser(
        "add",
        aliases=["import"],
        help="register one skill from a local or remote source",
    )
    add_parser.add_argument("source")
    add_parser.add_argument(
        "--skill", help="select a skill when the source contains several"
    )
    add_parser.add_argument(
        "--subdir", help="subdirectory within a local path or git repository"
    )
    add_parser.add_argument(
        "--fetcher",
        choices=["vercel", "native", "skills-cli"],
        default="vercel",
        help="source resolver (skills-cli is a compatibility alias for vercel)",
    )
    add_parser.add_argument(
        "--target",
        action="append",
        choices=SUPPORTED_TARGETS,
    )
    add_parser.add_argument(
        "--replace", action="store_true", help="replace an existing source"
    )
    add_parser.add_argument(
        "--sync", action="store_true", help="deploy after registering"
    )
    add_parser.add_argument(
        "--on-conflict", choices=["error", "backup"], default="error"
    )
    add_parser.add_argument("--apply", action="store_true")

    invocation = subparsers.add_parser(
        "invocation", help="preview or apply host-specific auto/manual invocation for managed deployments"
    )
    invocation.add_argument("policy", type=Path, help="JSON target-to-skill mode map")
    invocation.add_argument("--expect-revision", type=int, help="require this registry revision")
    invocation.add_argument("--apply", action="store_true")

    update_parser = subparsers.add_parser(
        "update", help="compatibility alias for an atomic skill upgrade"
    )
    update_parser.add_argument("skill")
    update_parser.add_argument(
        "--sync", action=argparse.BooleanOptionalAction, default=True
    )
    update_parser.add_argument(
        "--on-conflict", choices=["error", "backup"], default="error"
    )
    update_parser.add_argument("--apply", action="store_true")

    upgrade_parser = subparsers.add_parser(
        "upgrade",
        help="check or atomically upgrade a registered skill from its source",
    )
    upgrade_parser.add_argument("skill", nargs="?")
    upgrade_parser.add_argument(
        "--all",
        dest="all_skills",
        action="store_true",
        help="check every registered skill (check-only in this release)",
    )
    upgrade_parser.add_argument(
        "--source",
        help="override the registered source for this upgrade and future checks",
    )
    upgrade_parser.add_argument(
        "--subdir", help="subdirectory within the replacement source"
    )
    upgrade_parser.add_argument("--fetcher", choices=["vercel", "native", "skills-cli"])
    upgrade_parser.add_argument(
        "--on-conflict", choices=["error", "backup"], default="error"
    )
    upgrade_parser.add_argument("--apply", action="store_true")

    sync_parser = subparsers.add_parser(
        "sync", help="render and deploy registered skills"
    )
    sync_parser.add_argument("skills", nargs="*")
    sync_parser.add_argument(
        "--target",
        action="append",
        choices=SUPPORTED_TARGETS,
    )
    sync_parser.add_argument(
        "--on-conflict", choices=["error", "backup"], default="error"
    )
    sync_parser.add_argument("--apply", action="store_true")

    for command, help_text in (
        ("enable", "enable and deploy a skill for one target"),
        ("disable", "disable and safely remove one target deployment"),
    ):
        item = subparsers.add_parser(command, help=help_text)
        item.add_argument("skill")
        item.add_argument(
            "--target",
            required=True,
            choices=SUPPORTED_TARGETS,
        )
        item.add_argument("--expect-revision", type=int, help="require this registry revision")
        item.add_argument("--expect-path", help="require this previewed path fingerprint")
        item.add_argument("--expect-destination", help="require this previewed absolute destination")
        if command == "enable":
            item.add_argument(
                "--on-conflict", choices=["error", "backup"], default="error"
            )
        item.add_argument("--apply", action="store_true")

    remove_parser = subparsers.add_parser(
        "remove", help="unregister a skill and its managed deployments"
    )
    remove_parser.add_argument("skill")
    remove_parser.add_argument("--apply", action="store_true")

    exclude_parser = subparsers.add_parser(
        "exclude", help="leave a skill under an external owner's lifecycle"
    )
    exclude_parser.add_argument("skill")
    exclude_parser.add_argument("--owner", required=True)
    exclude_parser.add_argument("--reason", default="")
    exclude_parser.add_argument("--apply", action="store_true")

    include_parser = subparsers.add_parser(
        "include", help="allow Skills Papa to manage a previously excluded skill"
    )
    include_parser.add_argument("skill")
    include_parser.add_argument("--apply", action="store_true")

    rollback_parser = subparsers.add_parser(
        "rollback", help="restore a completed deployment transaction"
    )
    rollback_parser.add_argument("transaction")
    rollback_parser.add_argument("--apply", action="store_true")

    recover_parser = subparsers.add_parser(
        "recover", help="recover an interrupted deployment transaction"
    )
    recover_parser.add_argument("transaction")
    recover_parser.add_argument("--apply", action="store_true")

    subparsers.add_parser(
        "status", aliases=["list"], help="show registered skills and deployment drift"
    )
    subparsers.add_parser(
        "doctor", help="verify objects, manifests, adapters, and deployments"
    )
    subparsers.add_parser(
        "audit", help="inspect existing target roots without changing them"
    )

    migrate_parser = subparsers.add_parser(
        "migrate",
        help="adopt existing target skills while preserving target-specific variants",
    )
    migrate_parser.add_argument("--replace", action="store_true")
    migrate_parser.add_argument("--apply", action="store_true")

    lock_parser = subparsers.add_parser(
        "import-lock",
        help="link registered skills to sources from a Vercel skills lock file",
    )
    lock_parser.add_argument("path", nargs="?", type=Path)
    lock_parser.add_argument("--scope", choices=["global", "project"], default="global")
    lock_parser.add_argument(
        "--replace-origin",
        action="store_true",
        help="replace a non-migration authoritative source",
    )
    lock_parser.add_argument(
        "--skip-invalid",
        action="store_true",
        help="apply valid lock entries even when other entries are invalid",
    )
    lock_parser.add_argument("--apply", action="store_true")

    export_parser = subparsers.add_parser(
        "export", help="export an editable source or target variant"
    )
    export_parser.add_argument("skill")
    export_parser.add_argument("destination", type=Path)
    export_parser.add_argument(
        "--target", choices=SUPPORTED_TARGETS
    )
    export_parser.add_argument("--apply", action="store_true")
    return parser


def _changes_human(result: dict[str, Any]) -> None:
    changes = result.get("changes")
    if isinstance(changes, list):
        if not changes:
            print("No changes.")
        for change in changes:
            if not isinstance(change, dict):
                continue
            target = f"{change.get('target')}:" if change.get("target") else ""
            detail = f" — {change['detail']}" if change.get("detail") else ""
            path = f" ({change['path']})" if change.get("path") else ""
            print(
                f"- {change.get('action')}: {target}{change.get('skill')}{path}{detail}"
            )


def print_result(result: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        return
    operation = result.get("operation", "result")
    apply = result.get("apply")
    suffix = " [APPLIED]" if apply is True else " [DRY RUN]" if apply is False else ""
    print(f"Skills Papa: {operation}{suffix}")
    if operation in {"status", "doctor"} and "binding_count" in result:
        print(f"Cindy bindings: {result['binding_count']}, invalid: {result['invalid_binding_count']}")
        if operation == "status":
            for record in result["bindings"]:
                status = ("invalid" if not record["valid"] else "enabled" if record["enabled"] else "disabled")
                print(f"- {record.get('name') or record.get('id', '?')}: {status} ({record.get('entry', '')})")
        for error in result["binding_errors"]:
            print(error)
    if operation == "status":
        print(f"State: {result.get('state_home')}")
        print(f"Registered skills: {result.get('count', 0)}")
        for skill in result.get("skills", []):
            states = ", ".join(
                f"{target}={item.get('status')}"
                for target, item in sorted(skill.get("deployments", {}).items())
                if target in skill.get("enabled_targets", [])
                or item.get("status") != "not-deployed"
            )
            version = f" v{skill['version']}" if skill.get("version") else ""
            print(f"- {skill.get('name')}{version}: {states or 'not deployed'}")
    elif operation == "doctor":
        print("OK" if result.get("ok") else "Problems found")
        print(f"Checked skills: {result.get('checked_skills', 0)}")
    elif operation in {"inspect-local", "deploy-local"}:
        print(f"{result['skill']}  {result.get('version') or ''}".rstrip())
        print(f"Source  {result['source']}")
        print(f"Source fingerprint  {result['source_fingerprint']}")
        if operation == "deploy-local":
            print(f"{result['status']}  {result['target']}  {result['destination']}")
            print(f"Path fingerprint  {result['path_fingerprint']}")
            print(f"Registry revision  {result['registry_revision']}")
            if result.get("link_authority"):
                print(f"Link authority  {result['link_authority']}")
            for row in result.get("policy_translation", {}).get("readers", []):
                print(f"Invocation  {row['target']}  {row['source_mode']} -> {row['target_mode']}  ({row['status']})")
            _changes_human(result)
    elif operation == "scopes":
        for scope in result["scopes"]:
            readers = ", ".join(scope.get("readers", []))
            print("  ".join(filter(None, [scope["type"], scope.get("path"), scope.get("host"), scope.get("root"),
                                          f"readers {readers}" if readers else ""])))
    elif operation == "audit":
        print(f"Skills found: {result.get('skill_count', 0)}")
        print(f"Divergent skills: {result.get('divergent_count', 0)}")
        print(f"Shared inode groups: {result.get('shared_inode_group_count', 0)}")
        print(f"Legacy in-place backups: {result.get('legacy_backup_count', 0)}")
        print(f"Parse errors: {len(result.get('errors', []))}")
        print(f"Owner-managed exclusions: {result.get('owner_managed_count', 0)}")
    elif operation == "migrate":
        print(f"Skills ready to adopt: {len(result.get('skills', {}))}")
        for entry in result.get("native_adoption_candidates", []):
            print(f"Native directory: use adopt {entry['skill']} --target {entry['target']}")
        print(f"Invalid occurrences skipped: {result.get('invalid_count', 0)}")
        print(
            f"Owner-managed occurrences skipped: {result.get('owner_managed_count', 0)}"
        )
        print(f"Library-managed occurrences skipped: {result.get('library_managed_count', 0)}")
        _changes_human(result)
    elif operation == "upgrade-check":
        counts = result.get("counts", {})
        print(f"Checked skills: {counts.get('checked', 0)}")
        print(f"Updates available: {counts.get('update_available', 0)}")
        print(f"Unavailable sources: {counts.get('unavailable', 0)}")
        for item in result.get("skills", []):
            version = ""
            if item.get("previous_version") != item.get("version"):
                version = (
                    f" ({item.get('previous_version') or '?'} -> "
                    f"{item.get('version') or '?'})"
                )
            detail = f" — {item['error']}" if item.get("error") else ""
            print(f"- {item.get('skill')}: {item.get('status')}{version}{detail}")
    elif operation == "import-lock":
        counts = result.get("counts", {})
        print(f"Lock: {result.get('lock_path')}")
        invalid = result.get("invalid_count", 0)
        print(f"Skills in lock: {counts.get('lock_skills', 0) + invalid}")
        label = "Origins linked" if apply else "Origins to link"
        print(f"{label}: {counts.get('linked', 0)}")
        print(f"Already current: {counts.get('current', 0)}")
        print(f"Not registered: {counts.get('not_registered', 0)}")
        print(f"Invalid entries: {invalid}")
        print(f"Conflicts: {counts.get('conflicts', 0)}")
        for conflict in result.get("conflicts", []):
            print(f"- {conflict['skill']}: current origin is {conflict['origin_type']}")
        _changes_human(result)
    else:
        _changes_human(result)
        sync = result.get("sync", {})
        if sync.get("changes"):
            _changes_human(sync)
        for warning in sync.get("warnings", []):
            print(f"warning: {warning}", file=sys.stderr)
        if result.get("state_home"):
            print(f"State: {result['state_home']}")
    if result.get("transaction"):
        print(f"Transaction: {result['transaction']}")
    for warning in result.get("warnings", []):
        print(f"warning: {warning}", file=sys.stderr)
    for error in result.get("errors", []):
        print(f"error: {error}", file=sys.stderr)


def _default_targets(state: State) -> list[str]:
    value = state.config().get("default_targets", list(DEFAULT_ENABLED_TARGETS))
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValidationError("config.default_targets must be a string list")
    return value


def _registered_upgrade_source(origin: dict[str, Any]) -> tuple[str, str, str | None]:
    origin_type = origin.get("type")
    if origin_type == "local":
        source = origin.get("path") or origin.get("source")
        fetcher = "native"
        subdir = None
    elif origin_type == "git":
        source = origin.get("source") or origin.get("url")
        fetcher = "native"
        subdir = origin.get("subdir")
    elif origin_type in {"skills-cli", "vercel-skills"}:
        source = origin.get("source")
        fetcher = "vercel"
        subdir = None
    else:
        raise ValidationError(
            f"skill origin cannot be upgraded automatically: {origin_type}; "
            "pass --source to establish an upgrade source"
        )
    if not isinstance(source, str) or not source:
        raise ValidationError(
            "skill origin has no usable source; pass --source to replace it"
        )
    return source, fetcher, subdir if isinstance(subdir, str) else None


def _upgrade_one(
    state: State,
    manager: Manager,
    name: str,
    *,
    source_override: str | None,
    subdir_override: str | None,
    fetcher_override: str | None,
    on_conflict: str,
    apply: bool,
) -> dict[str, Any]:
    entry = state.registry()["skills"].get(name)
    if entry is None:
        raise ValidationError(f"skill is not registered: {name}")
    origin = entry.get("origin", {})
    if not isinstance(origin, dict):
        raise ValidationError("skill origin has invalid shape")
    if origin.get("type") in {"adopted-local", "local-package"}:
        from .adoption import read_source

        if any(v is not None for v in (source_override, subdir_override, fetcher_override)):
            raise ValidationError("edit the registered native source to upgrade this skill")
        pending = read_source(state, name, origin["host"], origin)
        upgrade = manager.apply_upgrade if apply else manager.plan_upgrade
        return upgrade(pending, on_conflict=on_conflict)
    if origin.get("type") in LIBRARY_ORIGINS:
        if source_override is not None or subdir_override is not None or fetcher_override is not None:
            raise ValidationError("library profiles must be upgraded in the library, preserving host overlays")
        return upgrade_library(manager, name, apply=apply)
    if source_override is None:
        source, fetcher, registered_subdir = _registered_upgrade_source(origin)
        subdir = subdir_override or registered_subdir
    else:
        source = source_override
        fetcher = fetcher_override or "vercel"
        subdir = subdir_override
    if fetcher_override is not None:
        fetcher = fetcher_override
    with resolve_source(
        source,
        skill=name,
        subdir=subdir,
        fetcher=fetcher,
        config=state.config(),
    ) as resolved:
        pending = state.build_pending_manifest(
            resolved.path, origin=resolved.origin, expected_name=name
        )
        if apply:
            return manager.apply_upgrade(pending, on_conflict=on_conflict)
        return manager.plan_upgrade(pending, on_conflict=on_conflict)


def _check_all_upgrades(state: State, manager: Manager) -> dict[str, Any]:
    skills: list[dict[str, Any]] = []
    for name in sorted(state.registry()["skills"]):
        try:
            plan = _upgrade_one(
                state,
                manager,
                name,
                source_override=None,
                subdir_override=None,
                fetcher_override=None,
                on_conflict="error",
                apply=False,
            )
            skills.append(
                {
                    "skill": name,
                    "status": plan["status"],
                    "previous_version": plan.get("previous_version"),
                    "version": plan.get("version"),
                    "previous_manifest": plan.get("previous_manifest"),
                    "manifest": plan.get("manifest"),
                    "changes": plan.get("changes", []),
                    "warnings": plan.get("warnings", []),
                }
            )
        except (SkillsPapaError, OSError) as exc:
            skills.append(
                {
                    "skill": name,
                    "status": "unavailable",
                    "error": str(exc),
                }
            )
    return {
        "operation": "upgrade-check",
        "apply": False,
        "skills": skills,
        "counts": {
            "checked": len(skills),
            "update_available": sum(
                item["status"] == "update-available" for item in skills
            ),
            "redeploy_required": sum(
                item["status"] == "redeploy-required" for item in skills
            ),
            "current": sum(item["status"] == "current" for item in skills),
            "unavailable": sum(item["status"] == "unavailable" for item in skills),
        },
    }


def run(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from .scopes import direct_project, enroll, list_scopes, select

    main_state = State(args.home or default_state_home())
    project = args.project.expanduser().resolve() if args.project is not None else None
    command = args.command
    direct = direct_project(main_state)
    if direct and (project is not None or command in {"init", "scopes"}):
        raise ValidationError("select projects through the main --home for enrollment and scope listing")
    root = args.root.expanduser().resolve() if args.root else None
    if project is None and (args.host or root):
        raise ValidationError("--host and --root require --project")
    if command == "init":
        if len(dict(args.target)) != len(args.target):
            raise ValidationError("repeat project init separately for each physical root")
        return enroll(main_state, project, dict(args.target), args.apply, args.host, root, args.reader), 0
    if command == "scopes":
        if project is not None:
            raise ValidationError("scopes lists all projects; omit --project")
        return {"operation": "scopes", "scopes": list_scopes(main_state)}, 0
    if command in {"inspect-local", "deploy-local"}:
        from .local_package import run as run_local

        return run_local(main_state, project, root, args), 0
    state = main_state
    if project is not None:
        target = getattr(args, "target", None)
        implicit_host = target if isinstance(target, str) else target[0] if target and len(target) == 1 else None
        state = select(main_state, project, args.host or implicit_host, root)
        if command not in {"binding", "project-link", "native-link"} and target is not None:
            from .scopes import resolve_target
            args.target = ([resolve_target(state, name) for name in target] if isinstance(target, list)
                           else resolve_target(state, target))
    state.require_initialized()
    manager = Manager(state)
    if command in {"project-link", "native-link"}:
        from .project_links import run as run_project_link
        return run_project_link(state, args), 0
    if command == "binding":
        from .bindings import run as run_binding

        result = run_binding(state, args)
        return result if isinstance(result, tuple) else (result, 0)
    if command == "adopt":
        from .adoption import adopt

        return adopt(manager, args.skill, args.target, apply=args.apply,
                     expected_tree=args.expect_path, expected_revision=args.expect_revision), 0
    if command == "invocation":
        try:
            with args.policy.open(encoding="utf-8") as source:
                policy = json.load(source)
        except (OSError, ValueError) as exc:
            raise ValidationError(f"invalid invocation policy file: {exc}") from exc
        return manager.invocation(policy, apply=args.apply, expect_revision=args.expect_revision), 0
    if command in {"add", "import"}:
        targets = args.target or _default_targets(state)
        with resolve_source(
            args.source,
            skill=args.skill,
            subdir=args.subdir,
            fetcher=args.fetcher,
            config=state.config(),
        ) as resolved:
            pending = state.build_pending_manifest(
                resolved.path, origin=resolved.origin
            )
            register = manager.apply_register if args.apply else manager.plan_register
            result = register(
                pending, targets, replace=args.replace, sync=args.sync, on_conflict=args.on_conflict
            )
            result["apply"] = args.apply
            result["sync_after_register"] = args.sync
            return result, 0
    if command == "update":
        if args.apply and not args.sync:
            raise ValidationError(
                "update --no-sync cannot apply atomically; omit --no-sync or use "
                "'add --replace' for a source-only replacement"
            )
        result = _upgrade_one(
            state,
            manager,
            args.skill,
            source_override=None,
            subdir_override=None,
            fetcher_override=None,
            on_conflict=args.on_conflict,
            apply=args.apply,
        )
        result["requested_command"] = "update"
        return result, 0
    if command == "upgrade":
        if bool(args.skill) == bool(args.all_skills):
            raise ValidationError("pass exactly one SKILL or --all")
        if args.all_skills:
            if args.apply:
                raise ValidationError(
                    "bulk upgrade is check-only in this release; inspect the report "
                    "and apply individual skills"
                )
            if args.source or args.subdir or args.fetcher:
                raise ValidationError(
                    "--source, --subdir, and --fetcher require a single SKILL"
                )
            return _check_all_upgrades(state, manager), 0
        return _upgrade_one(
            state,
            manager,
            args.skill,
            source_override=args.source,
            subdir_override=args.subdir,
            fetcher_override=args.fetcher,
            on_conflict=args.on_conflict,
            apply=args.apply,
        ), 0
    if command == "sync":
        names = args.skills or None
        if args.apply:
            result = manager.apply_sync(
                names, args.target, on_conflict=args.on_conflict
            )
        else:
            result = manager.plan_sync(names, args.target, on_conflict=args.on_conflict)
            result["apply"] = False
        return result, 0
    if command in {"enable", "disable"}:
        return manager.set_enabled(
            args.skill,
            args.target,
            command == "enable",
            apply=args.apply,
            on_conflict=getattr(args, "on_conflict", "error"),
            expect_revision=args.expect_revision,
            expect_path=args.expect_path,
            expect_destination=args.expect_destination,
        ), 0
    if command == "remove":
        return manager.remove(args.skill, apply=args.apply), 0
    if command == "exclude":
        return manager.set_owner_managed(
            args.skill,
            owner=args.owner,
            reason=args.reason,
            apply=args.apply,
        ), 0
    if command == "include":
        return manager.set_owner_managed(
            args.skill,
            owner=None,
            apply=args.apply,
        ), 0
    if command == "rollback":
        return manager.rollback(args.transaction, apply=args.apply), 0
    if command == "recover":
        return manager.recover(args.transaction, apply=args.apply), 0
    if command in {"status", "list"}:
        result = manager.status()
        result["operation"] = "status"
        return result, 0
    if command == "doctor":
        result = manager.doctor()
        result["operation"] = "doctor"
        return result, 0 if result["ok"] else 1
    if command == "audit":
        result = manager.audit()
        result["operation"] = "audit"
        return result, 0
    if command == "migrate":
        return manager.migrate(apply=args.apply, replace=args.replace), 0
    if command == "import-lock":
        path = args.path or default_vercel_lock_path(args.scope)
        lock = read_vercel_lock(path, scope=args.scope)
        if args.apply and lock["invalid"] and not args.skip_invalid:
            raise ValidationError(
                "Vercel lock contains invalid entries; inspect the dry run and pass "
                "--skip-invalid to import only valid entries"
            )
        package = vercel_package_from_config(state.config())
        for origin in lock["origins"].values():
            origin["package"] = package
        if args.apply:
            result = manager.apply_import_origins(
                lock["origins"], replace_origin=args.replace_origin
            )
        else:
            result = manager.plan_import_origins(
                lock["origins"], replace_origin=args.replace_origin
            )
        result["lock_path"] = lock["path"]
        result["lock_scope"] = lock["scope"]
        result["lock_version"] = lock["version"]
        result["invalid"] = lock["invalid"]
        result["invalid_count"] = len(lock["invalid"])
        result["skip_invalid"] = bool(args.skip_invalid)
        if lock["invalid"]:
            result.setdefault("warnings", []).extend(
                f"{item['skill']}: {item['error']}" for item in lock["invalid"]
            )
        return result, 0
    if command == "export":
        return manager.export(
            args.skill, args.destination, target=args.target, apply=args.apply
        ), 0
    raise ValidationError(f"unsupported command: {command}")


def main(argv: list[str] | None = None) -> None:
    arguments = sys.argv[1:] if argv is None else argv
    option_end = arguments.index("--") if "--" in arguments else len(arguments)
    json_errors = "--json" in arguments[:option_end]
    parser = build_parser(json_errors=json_errors)
    try:
        args = parser.parse_args(arguments)
        json_errors = args.json
        result, exit_code = run(args)
        print_result(result, as_json=args.json)
    except (SkillsPapaError, OSError) as exc:
        if json_errors:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": {"type": type(exc).__name__, "message": str(exc)},
                    },
                    ensure_ascii=False,
                )
            )
        else:
            print(f"skills-papa: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    raise SystemExit(exit_code)

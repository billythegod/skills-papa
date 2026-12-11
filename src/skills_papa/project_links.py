"""Record the native discovery link without changing project or vendor files."""
from __future__ import annotations

import json
import os
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path

from .errors import ConflictError, StateError, ValidationError
from .frontmatter import parse_skill_markdown
from .util import (
    atomic_write_json,
    sha256_bytes,
    transaction_id,
    tree_hash,
    utc_now,
    validate_skill_name,
)


def configure(parser):
    parser.add_argument("verb", choices=("list", "adopt", "refresh", "rollback"))
    parser.add_argument("identifier", nargs="?")
    parser.add_argument("--target")
    parser.add_argument("--source-owner", metavar="OWNER",
                        help="identifier of the external owner managing a physical project entry")
    parser.add_argument("--path", type=Path)
    parser.add_argument("--source", type=Path, help="pin the physical source of an external directory link")
    parser.add_argument("--expect-revision", type=int)
    parser.add_argument("--expect-fingerprint")
    parser.add_argument("--apply", action="store_true")


def _catalog(state):
    file = state.home / "project-links.json"
    if file.is_symlink() or (file.exists() and not file.is_file()):
        raise StateError("Unexpected project link catalog type")
    if not file.exists():
        return {"version": 1, "revision": 0, "links": {}, "transactions": {}}
    try:
        data = json.loads(file.read_bytes())
    except (ValueError, OSError) as exc:
        raise StateError("Cannot read project link catalog") from exc
    if (not isinstance(data, dict) or data.get("version") != 1 or type(data.get("revision")) is not int
            or not all(isinstance(data.get(k), dict) for k in ("links", "transactions"))):
        raise StateError("Invalid project link catalog")
    if not isinstance(data.get("heads", {}), dict):
        raise StateError("Invalid project link history")
    # Normalize pre-owner records in memory. A read-only request never writes migrations.
    records = list(data["links"].values())
    for item in data["transactions"].values():
        if not isinstance(item, dict) or not {"status", "name", "before", "after"} <= item.keys():
            raise StateError("Invalid project link transaction")
        records.extend(record for record in (item["before"], item["after"]) if record is not None)
    for record in records:
        if not isinstance(record, dict) or not {"name", "path", "source", "rawLink"} <= record.keys():
            raise StateError("Invalid project link record")
        record.setdefault("kind", "link")
        record.setdefault("manifestName", record["name"])
    return data


class _UserReferences:
    """One native user root shares its parent's registry and transaction lock."""
    def __init__(self, state, target):
        self.state = state
        self.target = target
        self.home = state.home / "native-link-catalogs" / target
        if self.home != self.home.resolve():
            raise ConflictError("User native link catalog path contains a symlink")

    def config(self):
        spec = self.state.target_specs().get(self.target)
        if spec is None:
            raise ValidationError(f"Target is not enrolled: {self.target}")
        root = spec.root.expanduser().resolve()
        return {"scope": {"type": "project", "host": self.target, "root": str(root),
                          "path": str(root.parent), "readers": [self.target]}}

    def registry(self):
        return self.state.registry()

    def exclusive_lock(self):
        return self.state.exclusive_lock()


def native_state(state, target):
    if state.config().get("scope", {}).get("type") == "project":
        _scope(state, target)
        return state
    if not target or target not in state.target_specs():
        raise ValidationError("User native-link requires one enrolled --target")
    return _UserReferences(state, target)


def _scope(state, target=None):
    scope = state.config().get("scope", {})
    if scope.get("type") != "project":
        raise ValidationError("Project links require an enrolled project root")
    if target is not None and target not in {scope["host"], *scope.get("readers", [])}:
        raise ValidationError("Target is outside this project scope")
    return scope


def _observe(scope, name, path, source_owner=None, approved=None):
    root = Path(scope["root"])
    project = Path(scope["path"])
    link = root / validate_skill_name(name)
    if path is not None:
        requested = Path(os.path.abspath(path.expanduser()))
        if requested not in {link, link / "SKILL.md"}:
            raise ValidationError("Expected the exact native entry in this project root")
    if root != root.resolve() or not root.is_relative_to(project):
        raise ValidationError("Project discovery root moved")
    if source_owner is None:
        if not link.is_symlink():
            raise ValidationError("Expected a project-local discovery directory link")
        raw_link = os.readlink(link)
        source = link.resolve(strict=True)
        if approved is not None and str(source) != approved:
            raise ConflictError("Discovery link no longer points to its pinned source")
        kind = "external-link" if approved is not None else "link"
    else:
        if link.is_symlink() or not link.is_dir():
            raise ValidationError("An owner-managed entry requires its original physical directory")
        validate_skill_name(source_owner)
        raw_link, source, kind = None, link, "owner-managed"
    if not source.is_dir() or (approved is None and (not source.is_relative_to(project) or source == project)):
        raise ValidationError("Project link does not reference a source inside this project")
    if {".git", "node_modules", ".system"}.intersection(source.parts if approved else source.relative_to(project).parts):
        raise ValidationError("Protected or generated project source")
    manifest = source / "SKILL.md"
    if manifest.is_symlink() or not manifest.is_file():
        raise ValidationError("Source needs a regular SKILL.md")
    data = manifest.read_bytes()
    front, _ = parse_skill_markdown(data)
    if source_owner is None and front["name"] != name:
        raise ValidationError("Project link name and manifest name differ")
    metadata = front.get("metadata")
    version = metadata.get("version") if isinstance(metadata, dict) else None
    policy = {k: front[k] for k in ("disable-model-invocation", "user-invocable", "disable-slash-command")
              if k in front}
    return {"name": name, "manifestName": front["name"], "kind": kind,
            **({"sourceOwner": source_owner} if source_owner else {}),
            **({"approvedSource": approved} if approved else {}),
            "path": str(link), "source": str(source), "rawLink": raw_link,
            "manifest": sha256_bytes(data), "treeHash": tree_hash(source),
            "version": str(version or front.get("version") or ""), "policy": policy, "owner": scope["host"]}


def reference(state, target, name):
    file = state.home / "project-links.json"
    user_file = state.home / "native-link-catalogs" / target / "project-links.json"
    if not any(path.exists() or path.is_symlink() for path in (file, user_file)):
        return None
    selected = native_state(state, target)
    for key, record in _catalog(selected)["links"].items():
        if name in (key, record["manifestName"]):
            return record
    return None


def assert_unbound(state, target, name):
    if reference(state, target, name):
        raise ConflictError(f"Existing project link or native reference owns the native entry: {name}")


def inventory(state):
    links, errors = [], []
    empty = {"project_links": links, "project_link_count": 0, "project_link_invalid_count": 0,
             "project_link_errors": errors, "revision": 0}
    users = state.home / "native-link-catalogs"
    if users.exists() and not isinstance(state, _UserReferences) and state.config().get("scope", {}).get("type") != "project":
        rows, problems = [], []
        for target in state.target_specs():
            report = inventory(_UserReferences(state, target))
            rows.extend(report["project_links"])
            problems.extend(report["project_link_errors"])
        return {**empty, "native_links": rows, "native_link_count": len(rows),
                "native_link_invalid_count": len(problems), "native_link_errors": problems}
    file = state.home / "project-links.json"
    if (not file.exists() and not file.is_symlink()) or state.config().get("scope", {}).get("type") != "project":
        return empty
    try:
        catalog = _catalog(state)
    except StateError as exc:
        return {**empty, "project_link_invalid_count": 1, "project_link_errors": [str(exc)]}
    if catalog["links"]:
        scope = _scope(state)
        for name, record in sorted(catalog["links"].items()):
            try:
                live = _observe(scope, name, None, record.get("sourceOwner"), record.get("approvedSource"))
                valid = (live["path"], live["source"], live["rawLink"]) == (
                    record["path"], record["source"], record["rawLink"])
                changed = live != record
            except (OSError, RuntimeError, ConflictError, StateError, ValidationError):
                valid, changed = False, True
            if not valid:
                errors.append(f"Project skill link missing or redirected: {name}")
            links.append({**record, "valid": valid, "changed": changed,
                          "readers": sorted({scope["host"], *scope.get("readers", [])})})
    return {"project_links": links, "project_link_count": len(links), "project_link_invalid_count": len(errors),
            "project_link_errors": errors, "revision": catalog["revision"]}


def _head(db, name, record):
    if name in db.get("heads", {}):
        return db["heads"][name]
    # Earlier catalogs contain no parent IDs. Recover only an unambiguous active head.
    matches = [tx for tx, item in db["transactions"].items()
               if item["name"] == name and item["status"] == "completed"
               and not item.get("undoes") and item["after"] == record]
    if len(matches) > 1:
        raise ConflictError("Legacy project link history has an ambiguous head; inspect its receipts")
    return matches[0] if matches else None


def _assert_available(state, scope, name, *, already_linked=False):
    target = scope["host"]
    registry = state.registry()
    entry = registry["skills"].get(name, {})
    origin = entry.get("origin", {})
    if (origin.get("type") in {"adopted-local", "local-package"} and origin.get("host") == target
            or name in registry["deployments"].get(target, {}) or target in entry.get("enabled_targets", ())
            or target in entry.get("target_manifests", {}) or target in entry.get("host_sources", {})):
        raise ConflictError("A managed physical deployment or registered variant already owns this native path")
    if not already_linked:
        from .bindings import assert_unbound
        assert_unbound(getattr(state, "state", state), target, name)


def run(state, args, *, locked=False):
    if args.command == "native-link":
        state = native_state(state, args.target)
    scope = _scope(state, args.target)
    if args.verb == "list":
        return {"operation": "project-link-list", **inventory(state)}
    with state.exclusive_lock() if args.apply and not locked else nullcontext():
        db = _catalog(state)
        revision = db["revision"]
        if args.expect_revision not in (None, revision):
            raise ConflictError("Project link catalog changed after preview")
        undoes = None
        if args.verb == "rollback":
            receipt = db["transactions"].get(args.identifier)
            if not receipt or receipt.get("status") != "completed" or receipt.get("undoes"):
                raise ConflictError("Project link transaction cannot be rolled back")
            name = receipt["name"]
            old = db["links"].get(name)
            if _head(db, name, old) != args.identifier or old != receipt["after"]:
                raise ConflictError("A newer transaction changed the project link record")
            new, undoes = receipt["before"], args.identifier
            if new is not None:
                _assert_available(state, scope, name, already_linked=old is not None)
                live = _observe(scope, name, args.path, new.get("sourceOwner"), new.get("approvedSource"))
                if (live["source"], live["rawLink"]) != (new["source"], new["rawLink"]):
                    raise ConflictError("The recorded source link moved before rollback")
        else:
            name = validate_skill_name(args.identifier)
            old = db["links"].get(name)
            _assert_available(state, scope, name, already_linked=old is not None)
            owner = args.source_owner or (old or {}).get("sourceOwner")
            if old and owner != old.get("sourceOwner"):
                raise ConflictError("The existing entry has a different source owner")
            approved = str(args.source.expanduser().resolve(strict=True)) if args.source else (old or {}).get("approvedSource")
            if args.command == "native-link" and approved is None and args.verb == "adopt":
                raise ValidationError("native-link adopt requires --source with the exact physical source")
            if (approved and owner) or (old and approved != old.get("approvedSource")):
                raise ConflictError("The registered source authority cannot be replaced")
            new = _observe(scope, name, args.path, owner, approved)
            if new["manifestName"] != name:
                _assert_available(state, scope, new["manifestName"], already_linked=old is not None)
            if any(record["manifestName"] == new["manifestName"] for key, record in db["links"].items() if key != name):
                raise ConflictError("Another project entry already advertises this manifest name")
            if args.verb == "refresh" and old is None:
                raise ValidationError("Project link is not registered")
            if old is not None and new != old and (
                args.verb != "refresh" or (new["source"], new["rawLink"]) != (old["source"], old["rawLink"])
            ):
                raise ConflictError("The recorded source link changed; inspect before refreshing")
        fingerprint = sha256_bytes(json.dumps([str(state.home), name, args.verb, revision, old, new],
                                               sort_keys=True).encode())
        if args.expect_fingerprint not in (None, fingerprint):
            raise ConflictError("Project link plan differs from preview")
        changes = [] if old == new else [{"action": args.verb, "skill": name, "target": scope["host"],
                                           "path": (new or old)["path"]}]
        tx = None
        if changes and args.apply:
            if undoes and new is not None:
                checked = _observe(scope, name, args.path, new.get("sourceOwner"), new.get("approvedSource"))
                if (checked["source"], checked["rawLink"]) != (new["source"], new["rawLink"]):
                    raise ConflictError("The recorded source link moved during rollback")
            if args.verb != "rollback" and _observe(scope, name, args.path, new.get("sourceOwner"), new.get("approvedSource")) != new:
                raise ConflictError("Source changed during adoption")
            tx = transaction_id("project-link-" + args.verb)
            if new is None:
                db["links"].pop(name)
            else:
                db["links"][name] = deepcopy(new)
            head = _head(db, name, old)
            if undoes:
                receipt["status"] = "rolled-back"
                if "parent" in receipt:
                    head = receipt["parent"]
                else:
                    db.get("heads", {}).pop(name, None)
                    head = _head(db, name, new)
            db.setdefault("heads", {})[name] = head if undoes else tx
            db["transactions"][tx] = {"status": "completed", "name": name, "before": old, "after": new,
                                      "time": utc_now(), "undoes": undoes, "parent": head}
            db["revision"] += 1
            db.setdefault("entry_revisions", {})[name] = db["revision"]
            atomic_write_json(state.home / "project-links.json", db)
        return {"operation": "project-link-" + args.verb, "apply": args.apply, "revision": revision,
                "fingerprint": fingerprint, "link": new if new is not None else old, "changes": changes,
                "transaction": tx}

"""Track native Cindy sources and toggle their Cindy-only activation by real path."""
from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from pathlib import Path

from .errors import ConflictError, SkillsPapaError, StateError, ValidationError
from .frontmatter import parse_skill_markdown
from .util import atomic_write_json, transaction_id, utc_now, validate_skill_name


def configure(parser):
    parser.add_argument("verb", choices=["list", "adopt", "enable", "disable", "rollback", "recover", "import-engines"])
    parser.add_argument("identifier", nargs="?")
    parser.add_argument("--target", choices=["cindy"], required=True)
    parser.add_argument("--path", type=Path, help="Exact existing native skill directory")
    parser.add_argument("--source-root", type=Path, help="Explicitly approved user-authored skill directory")
    parser.add_argument("--source-owner", default="local")
    parser.add_argument("--expect-revision", type=int)
    parser.add_argument("--expect-fingerprint")
    parser.add_argument("--apply", action="store_true")


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _json(path, default):
    if path.is_symlink() or path.exists() and not path.is_file():
        raise StateError(f"Expected a regular file: {path}")
    if not path.exists():
        return deepcopy(default)
    try:
        value = json.loads(path.read_bytes())
    except (ValueError, UnicodeError) as e:
        raise StateError(f"Invalid JSON in {path.name}") from e
    if not isinstance(value, dict):
        raise StateError(f"Expected an object in {path.name}")
    return value


def _prefs_path():
    return Path.home() / "Library/Application Support/Cindy/skillhub/activation-preferences.json"


@contextmanager
def _preferences_lock(pref):
    """Use Cindy's exclusive-create advisory lock. The app owns stale-lock recovery."""
    if not pref.parent.is_dir() or pref.parent.resolve() != pref.parent:
        raise StateError("Cindy's native SkillHub settings directory is unavailable")
    lock = pref.with_name(pref.name + ".lock")
    key = str(uuid.uuid4())
    end = time.monotonic() + 3
    while True:
        try:
            if any(Path(str(lock) + k).exists() for k in (".reclaim", ".reclaim.d")):
                raise FileExistsError
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            break
        except FileExistsError:
            if time.monotonic() >= end:
                raise ConflictError("Cindy is changing skill activation settings") from None
            time.sleep(0.05)
    with os.fdopen(fd, "w") as owner:
        ident = os.fstat(owner.fileno()).st_ino
        try:
            json.dump({"pid": os.getpid(), "startedAt": int(time.time()*1000), "nonce": key}, owner)
            owner.flush()
            if any(Path(str(lock) + k).exists() for k in (".reclaim", ".reclaim.d")):
                raise ConflictError("Cindy is recovering its settings lock")
            yield
        finally:
            if lock.exists() and not lock.is_symlink() and lock.stat().st_ino == ident:
                lock.unlink()


def _catalog(state):
    db = _json(state.home / "bindings.json", {"version": 1, "revision": 0, "bindings": {}})
    if db.get("version") != 1 or type(db.get("revision")) is not int or not isinstance(db.get("bindings"), dict):
        raise StateError("Invalid bindings catalog")
    return db


def assert_unbound(state, target, name):
    """Never replace a native discovery path that has its own activation binding."""
    from .project_links import assert_unbound as assert_no_project_link
    assert_no_project_link(state, target, name)
    if target != "cindy":
        return
    spec = state.config().get("targets", {}).get(target)
    if spec is None:
        return
    entry = str(Path(spec["root"]).expanduser().resolve() / name)
    if any(row["target"] == target and row["entry"] == entry for row in _catalog(state)["bindings"].values()):
        raise ConflictError(f"A Cindy binding owns this discovery entry: {name}")
    for file in (state.home / "binding-transactions").glob("*.json"):
        journal = _json(file, {})
        if journal.get("status") == "applying" and journal.get("entry") == entry:
            raise ConflictError(f"Recover the unfinished Cindy binding: {file.stem}")


def _native(pref, key):
    disabled = pref.get("disabledPaths", [])
    aliases = pref.get("discoveryPaths", {})
    revisions = pref.get("revisions", {})
    if (not isinstance(disabled, list) or not all(isinstance(s, str) for s in disabled)
            or not isinstance(aliases, dict) or not isinstance(revisions, dict)
            or key in aliases and (not isinstance(aliases[key], list) or not all(isinstance(a, str) for a in aliases[key]))
            or key in revisions and not isinstance(revisions[key], str)):
        raise StateError("Invalid Cindy activation preferences")
    return {"disabled": key in disabled, "aliases": aliases.get(key), "revision": revisions.get(key)}


def _set_native(pref, key, image):
    result = deepcopy(pref)
    disabled = [value for value in result.get("disabledPaths", []) if value != key]
    if image["disabled"]:
        disabled.append(key)
    if disabled:
        result["disabledPaths"] = disabled
    else:
        result.pop("disabledPaths", None)
    for field, item in (("discoveryPaths", "aliases"), ("revisions", "revision")):
        values = result.setdefault(field, {})
        if image[item] is None:
            values.pop(key, None)
        else:
            values[key] = image[item]
    return result


def _source(state, name, path, approved=None, *, config=None, registry=None):
    validate_skill_name(name)
    path = Path(os.path.abspath(path.expanduser()))
    if path.name != name or not path.is_dir() or path.parent.is_symlink() or path.parent.resolve() != path.parent:
        raise ValidationError("Expected a direct entry under the enrolled native skills directory")
    config = state.config() if config is None else config
    scope = config.get("scope", {})
    if "cindy" not in config.get("targets", {}):
        raise ValidationError("Cindy is not enrolled in this scope")
    roots = {Path(config["targets"]["cindy"]["root"]).expanduser().resolve()}
    if scope.get("type") != "project":
        roots.update(Path.home() / sub for sub in (".claude/skills", ".codex/skills"))
    if path.parent not in roots:
        raise ValidationError("Binding path does not belong to the selected Cindy scope")
    real = path.resolve(strict=True)
    if scope.get("type") == "project" and not real.is_relative_to(Path(scope["path"])):
        raise ValidationError("Project skill source is outside this project")
    if scope.get("type") != "project" and real != path:
        registered = registry if registry is not None else state.registry()
        owned = set()
        for target, deployments in registered["deployments"].items():
            root = config["targets"].get(target, {}).get("root")
            if not root or name not in deployments:
                continue
            directory = Path(root).expanduser() / name
            if (deployments[name].get("path") == str(directory) and directory == directory.resolve()
                    and directory.is_dir()):
                owned.add(directory)
        if name == "skills-papa":
            owned.add(state.home / "runtime/shared-skill/skills-papa")
        if approved is not None:
            allowed = Path(approved).expanduser()
            home = Path.home().resolve()
            if (allowed != real or not real.is_relative_to(home) or real.name != name
                    or any(part.startswith(".") for part in real.relative_to(home).parts)
                    or real.is_relative_to(home / "Library") or real.stat().st_uid != os.getuid()):
                raise ValidationError("Approved user source must be the exact owned authoring directory")
            owned.add(real)
        if real not in owned:
            raise ValidationError("Unregistered external user skill source; specify the verified --source-root")
    protected = {"shared-system-skills", "managed-agent-skills", "managed-teammate-skills", ".system",
                 "plugins", "skill-snapshots", "console-cindy"}
    if protected.intersection(real.parts):
        raise ValidationError("This skill is maintained by its client or plugin")
    manifest = real / "SKILL.md"
    if manifest.is_symlink() or not manifest.is_file() or manifest.stat().st_uid != os.getuid():
        raise ValidationError("Expected an owned skill manifest")
    data = manifest.read_bytes()
    front, _ = parse_skill_markdown(data)
    if front["name"] != name:
        raise ValidationError("Skill name differs from its manifest")
    return str(path), str(real), _digest([os.readlink(path) if path.is_symlink() else None,
                                          str(real), hashlib.sha256(data).hexdigest()])


def _public(state, record, pref, *, config=None, registry=None):
    info = dict(record)
    try:
        if "sourceEngine" in record:
            from .binding_import import require_registered

            require_registered(state, record, config, registry)
        _, source, identity = _source(state, record["name"], Path(record["entry"]), record.get("approvedSource"),
                                      config=config, registry=registry)
        valid = source == record["source"]
        if not valid:
            info["invalid_reason"] = "Discovery entry now points to a different source"
    except (OSError, SkillsPapaError, RuntimeError) as exc:
        valid, identity = False, None
        info["invalid_reason"] = str(exc)
    image = _native(pref, record["source"])
    info.update(valid=valid, registered=True, enabled=not image["disabled"], identity=identity)
    return info


def inventory(state, registry=None, *, db=None, pref=None):
    """Read one scope's activation bindings without counting them as deployments."""
    catalog_file = state.home / "bindings.json"
    journals = state.home / "binding-transactions"
    if db is None and not catalog_file.exists() and not catalog_file.is_symlink() and not journals.exists():
        return {}
    rows, errors, unfinished = [], [], []
    count = None
    try:
        db = _catalog(state) if db is None else db
        count = len(db["bindings"])
        if journals.is_symlink():
            raise StateError("Unexpected link at binding transaction directory")
        unfinished = sorted(p.stem for p in journals.glob("*.json") if _json(p, {}).get("status") == "applying")
        errors.extend(f"unfinished binding transaction: {tx}" for tx in unfinished)
        pref = _json(_prefs_path(), {}) if pref is None else pref
        config = state.config()
        registry = state.registry() if registry is None else registry
        for identifier, row in db["bindings"].items():
            if not isinstance(row, dict) or not all(isinstance(row.get(k), str) for k in ("name", "entry", "source")):
                rows.append({"id": identifier, "valid": False, "invalid_reason": "Invalid catalog record"})
            else:
                rows.append(_public(state, row, pref, config=config, registry=registry))
            if not rows[-1]["valid"]:
                errors.append(f"Cindy binding {identifier}: {rows[-1]['invalid_reason']}")
    except (OSError, SkillsPapaError) as exc:
        errors.append(f"Cindy bindings: {exc}")
    return {"bindings": rows, "binding_count": count, "invalid_binding_count": sum(not r["valid"] for r in rows),
            "binding_errors": errors, "unfinished_bindings": unfinished}


def _finish(state, db, pref, tx, receipt):
    """Finish a journaled write, accepting only its original or committed preimage."""
    before, after = tx["before"], tx["after"]
    record = after or before
    if "sourceEngine" in record:
        from .binding_import import require_registered

        require_registered(state, record)
    path, src, evidence = _source(state, record["name"], Path(record["entry"]), record.get("approvedSource"))
    if path != record["entry"] or src != record["source"] or evidence != tx["identity"]:
        raise ConflictError("The bound source changed since the plan")
    ident = tx["binding_id"]
    current = db["bindings"].get(ident)
    oldrev = tx["catalog_revision"]
    if (db["revision"], current) not in ((oldrev, before), (oldrev + 1, after)):
        raise ConflictError("The bindings catalog changed after this transaction was prepared")
    if tx["native_change"]:
        now = _native(pref, src)
        if now not in (tx["native_before"], tx["native_after"]):
            raise ConflictError("Cindy activation changed independently")
        if now != tx["native_after"]:
            file = _prefs_path()
            mode = file.stat().st_mode & 0o777 if file.is_file() else 0o600
            atomic_write_json(file, _set_native(pref, src, tx["native_after"]))
            file.chmod(mode)
    if db["revision"] == oldrev:
        if after is None:
            db["bindings"].pop(ident, None)
        else:
            db["bindings"][ident] = after
        db["revision"] += 1
        atomic_write_json(state.home / "bindings.json", db)
    if tx.get("undoes"):
        old_file = receipt.parent / (tx["undoes"] + ".json")
        old = _json(old_file, {})
        if old.get("status") != "rolled-back" or old.get("rollback_id") != tx["id"]:
            old.update(status="rolled-back", rollback_id=tx["id"])
            atomic_write_json(old_file, old)
    tx["status"] = "completed"
    atomic_write_json(receipt, tx)


def run(state, args):
    state.require_initialized()
    cfg = state.config()
    if args.target != "cindy" or args.target not in cfg.get("targets", {}):
        raise ValidationError("Cindy is not enrolled in this scope")
    journals = state.home / "binding-transactions"
    if journals.is_symlink():
        raise StateError("Unexpected link at binding transaction directory")
    from . import binding_import

    if args.verb == "import-engines" or (args.verb in {"recover", "rollback"}
                                         and binding_import.receipt(state, args.identifier)):
        return binding_import.run(state, args)
    change = args.apply and args.verb != "list"
    # Every scope uses the same native source-level lock for activation changes.
    native_lock = change and args.verb not in {"adopt"}
    with (state.exclusive_lock() if change else nullcontext()), (
        _preferences_lock(_prefs_path()) if native_lock else nullcontext()
    ):
        db = _catalog(state)
        pref = _json(_prefs_path(), {})
        verb = args.verb
        result = {"operation": "binding-" + verb, "apply": bool(change), "revision": db["revision"],
                  "changes": [], "transaction": None}
        if verb == "list":
            report = inventory(state, db=db, pref=pref)
            return {**result, **report, "unfinished": report["unfinished_bindings"]}
        if not args.identifier or Path(args.identifier).name != args.identifier or args.identifier.startswith("."):
            raise ValidationError("Supply a binding name, ID or transaction ID")
        pending = [p for p in journals.glob("*.json") if _json(p, {}).get("status") == "applying"]
        if verb == "recover":
            receipt = journals / (args.identifier + ".json")
            if pending != [receipt]:
                raise ConflictError("Expected one matching unfinished binding transaction")
            tx = _json(receipt, {})
            if change:
                _finish(state, db, pref, tx, receipt)
            return {**result, "transaction": tx["id"]}
        if pending:
            raise ConflictError(f"Recover the unfinished binding transaction: {pending[0].stem}")
        old_tx = None
        if verb == "adopt":
            if not args.path:
                raise ValidationError("Adoption requires --path")
            name = args.identifier
            approved = getattr(args, "source_root", None)
            entry, source, _ = _source(state, name, args.path, approved)
            reg = state.registry()
            target_entry = Path(cfg["targets"]["cindy"]["root"]).expanduser().resolve() / name
            if Path(entry) == target_entry:
                from .project_links import assert_unbound as assert_no_project_link
                assert_no_project_link(state, args.target, name)
            if Path(entry) == target_entry and (
                name in reg["deployments"].get("cindy", {})
                or "cindy" in reg["skills"].get(name, {}).get("host_sources", {})
            ):
                raise ConflictError("A managed deployment already owns this Cindy binding location")
            ident = _digest([args.target, str(state.home), entry])[:24]
            previous = db["bindings"].get(ident)
            record = {"id": ident, "name": name, "target": "cindy", "kind": "cindy-activation",
                      "entry": entry, "source": source, "owner": args.source_owner}
            if approved:
                record["approvedSource"] = source
            if previous and any(previous[k] != record[k] for k in record):
                raise ConflictError("The existing binding has a different source or owner")
            if previous:
                record = previous
        elif verb == "rollback":
            old_tx = _json(journals / (args.identifier + ".json"), {})
            if old_tx.get("status") != "completed" or old_tx.get("id") != args.identifier:
                raise ConflictError("This binding transaction is unavailable for rollback")
            ident = old_tx["binding_id"]
            previous = db["bindings"].get(ident)
            if previous != old_tx["after"]:
                raise ConflictError("A newer change affects this binding")
            record = old_tx["before"]
        else:
            ident = args.identifier
            previous = db["bindings"].get(ident)
            if previous is None:
                raise ValidationError("No matching binding in this scope")
            record = previous
        ref = record or previous
        binding_import.require_registered(state, ref)
        entry, source, identity = _source(state, ref["name"], Path(ref["entry"]), ref.get("approvedSource"))
        if source != ref["source"]:
            raise ConflictError("The binding now resolves to a different source")
        native = _native(pref, source)
        fingerprint = _digest([str(state.home), verb, args.identifier, identity, previous, native, db["revision"]])
        if args.expect_revision is not None and args.expect_revision != db["revision"]:
            raise ConflictError("The bindings catalog changed after preview")
        if args.expect_fingerprint is not None and args.expect_fingerprint != fingerprint:
            raise ConflictError("Binding preview no longer matches the source or native settings")
        next_image = native
        if verb == "rollback" and old_tx["native_change"]:
            if native != old_tx["native_after"]:
                raise ConflictError("Cindy activation changed after the original transaction")
            next_image = old_tx["native_before"]
        elif verb in {"disable", "enable"} and native["disabled"] != (verb == "disable"):
            next_image = ({"disabled": True, "aliases": sorted({entry, *(native["aliases"] or [])}),
                           "revision": str(uuid.uuid4())} if verb == "disable"
                          else {"disabled": False, "aliases": None, "revision": None})
        native_change = native != next_image
        operation = old_tx is not None or native_change or record != previous
        result.update(fingerprint=fingerprint, binding=_public(state, ref, pref))
        if not operation:
            return result
        result["changes"] = [{"action": verb, "skill": ref["name"], "target": "cindy", "path": entry}]
        if change:
            txid = transaction_id("binding-" + verb)
            if record is not None and verb != "rollback":
                record = {**record, "lastTransaction": txid}
            tx = {"id": txid, "status": "applying", "action": verb, "name": ref["name"],
                  "binding_id": ident, "entry": entry, "source": source, "identity": identity,
                  "before": previous, "after": record, "native_change": native_change,
                  "native_before": native, "native_after": next_image, "catalog_revision": db["revision"],
                  "created_at": utc_now(), "undoes": old_tx["id"] if old_tx else None}
            receipt = journals / (txid + ".json")
            atomic_write_json(receipt, tx)
            _finish(state, db, pref, tx, receipt)
            result.update(transaction=txid, revision=db["revision"])
            if record:
                result["binding"] = _public(state, record, _json(_prefs_path(), {}))
        return result

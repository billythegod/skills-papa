"""Import registered physical Claude and Codex deployments as Cindy activation references."""
from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path

from . import bindings
from .errors import ConflictError, SkillsPapaError, StateError, ValidationError
from .util import (
    atomic_write_json,
    transaction_id,
    tree_hash,
    utc_now,
    validate_skill_name,
)

KIND = "cindy-engine-import"
ENGINE_ROOTS = {"claude": ".claude/skills", "codex": ".codex/skills"}


def _deployment(config, registry, engine, name, path):
    validate_skill_name(name)
    expected_root = Path.home() / ENGINE_ROOTS[engine]
    spec = config["targets"].get(engine, {})
    if not spec.get("root") or Path(spec["root"]).expanduser() != expected_root:
        raise ValidationError("engine root differs from its native user discovery path")
    if name in spec.get("protected_names", []) or name in config.get("owner_managed_skills", {}):
        raise ValidationError("protected or externally managed engine entry")
    skill = registry["skills"].get(name, {})
    deploy = registry["deployments"].get(engine, {}).get(name, {})
    if engine not in skill.get("enabled_targets", []) or deploy.get("path") != str(path):
        raise ValidationError("engine deployment is no longer registered and enabled")
    manifest = skill.get("target_manifests", {}).get(engine, skill.get("manifest"))
    if not manifest or manifest != deploy.get("manifest"):
        raise ValidationError("engine deployment manifest differs from the registered source")
    if path != expected_root / name or path != path.resolve() or not path.is_dir():
        raise ValidationError("expected a physical skill directory directly under the engine root")
    return deploy


def require_registered(state, record, config=None, registry=None):
    engine = record.get("sourceEngine")
    if engine is None:
        return
    if engine not in ENGINE_ROOTS or record.get("source") != record.get("entry"):
        raise ValidationError("invalid Cindy engine binding")
    _deployment(config if config is not None else state.config(),
                registry if registry is not None else state.registry(),
                engine, record["name"], Path(record["entry"]))


def _scan(state, db):
    config, registry = state.config(), state.registry()
    added, existing, skipped, proofs = {}, [], [], []
    registered = 0
    for engine, suffix in ENGINE_ROOTS.items():
        for name, deployment in sorted(registry["deployments"].get(engine, {}).items()):
            registered += 1
            path = Path.home() / suffix / name
            try:
                _deployment(config, registry, engine, name, path)
                entry, source, evidence = bindings._source(state, name, path, config=config, registry=registry)
                digest = tree_hash(path)
                if digest != deployment.get("tree_hash"):
                    raise ValidationError("engine deployment tree differs from its registered digest")
            except (OSError, SkillsPapaError, RuntimeError) as exc:
                skipped.append({"engine": engine, "skill": name, "path": str(path), "reason": str(exc)})
                continue
            ident = bindings._digest(["cindy", str(state.home), entry])[:24]
            previous = db["bindings"].get(ident)
            if previous is not None:
                if previous.get("entry") != entry or previous.get("source") != source:
                    raise ConflictError(f"an existing Cindy binding at this location refers to another source: {entry}")
                existing.append(ident)
            else:
                added[ident] = {"id": ident, "name": name, "target": "cindy", "kind": "cindy-activation",
                                "entry": entry, "source": source, "owner": "skills-papa", "sourceEngine": engine}
            proofs.append((ident, deployment["manifest"], digest, evidence))
    counts = {"registered": registered, "eligible": len(proofs), "existing": len(existing),
              "added": len(added), "skipped": len(skipped)}
    fingerprint = bindings._digest([str(state.home), db["revision"], registry["revision"], proofs, skipped, added])
    return added, skipped, fingerprint, counts


def receipt(state, identifier):
    if not identifier or Path(identifier).name != identifier or identifier.startswith("."):
        return {}
    value = bindings._json(state.home / "binding-transactions" / (identifier + ".json"), {})
    if value.get("kind") != KIND:
        return {}
    if value.get("id") != identifier or value.get("scope") != str(state.home):
        raise StateError("engine import receipt does not belong to the selected catalog")
    return value


def _finish(state, db, tx, *, apply, recheck=False):
    folder = state.home / "binding-transactions"
    if tx.get("scope") != str(state.home) or tx.get("kind") != KIND:
        raise StateError("batch receipt belongs to a different binding catalog")
    revision = tx["catalog_revision"]
    forward = tx["action"] == "import-engines"
    rows = tx["rows"]
    before = {ident: None if forward else row for ident, row in rows.items()}
    after = {ident: row if forward else None for ident, row in rows.items()}
    observed = {ident: db["bindings"].get(ident) for ident in rows}
    needs_commit = (db["revision"], observed) == (revision, before)
    if not needs_commit and (db["revision"], observed) != (revision + 1, after):
        raise ConflictError("binding catalog changed independently before batch recovery")
    if needs_commit and recheck and forward:
        _, _, fingerprint, _ = _scan(state, db)
        if tx["fingerprint"] != fingerprint:
            if apply:
                tx.update(status="aborted", reason="engine sources changed before catalog commit")
                atomic_write_json(folder / (tx["id"] + ".json"), tx)
            return "source-changed"
    if not apply:
        return "ready"
    if needs_commit:
        for ident, row in after.items():
            if row is None:
                db["bindings"].pop(ident)
            else:
                db["bindings"][ident] = row
        db["revision"] += 1
        atomic_write_json(state.home / "bindings.json", db)
    if not forward:
        source = receipt(state, tx["undoes"])
        if source.get("status") != "rolled-back" or source.get("rollback_id") != tx["id"]:
            if source.get("status") != "completed":
                raise ConflictError("original import is unavailable for rollback")
            source.update(status="rolled-back", rollback_id=tx["id"])
            atomic_write_json(folder / (source["id"] + ".json"), source)
    tx["status"] = "completed"
    atomic_write_json(folder / (tx["id"] + ".json"), tx)
    return "completed"


def run(state, args):
    verb = args.verb
    apply = args.apply
    with state.exclusive_lock() if apply else nullcontext():
        cfg = state.config()
        if cfg.get("scope", {}).get("type") == "project" or "cindy" not in cfg.get("targets", {}):
            raise ValidationError("engine import requires Cindy's enrolled user scope")
        folder = state.home / "binding-transactions"
        if folder.is_symlink():
            raise StateError("unexpected binding journal directory")
        db = bindings._catalog(state)
        pending = [p.stem for p in folder.glob("*.json") if bindings._json(p, {}).get("status") == "applying"]
        if args.expect_revision is not None and args.expect_revision != db["revision"]:
            raise ConflictError("the bindings catalog changed after preview")
        result = {"operation": "binding-" + verb, "apply": apply, "revision": db["revision"],
                  "transaction": None, "changes": [], "retained": []}
        if verb == "recover":
            tx = receipt(state, args.identifier)
            if pending != [args.identifier] or tx.get("id") != args.identifier:
                raise ConflictError("expected one matching unfinished engine import or rollback")
            status = _finish(state, db, tx, apply=apply, recheck=True)
            return {**result, "transaction": tx["id"], "status": status, "revision": db["revision"]}
        if pending:
            raise ConflictError(f"recover the unfinished binding transaction: {pending[0]}")
        if verb == "import-engines":
            if args.identifier or args.path or getattr(args, "source_root", None):
                raise ValidationError("engine import selects registered engine deployments without an operand")
            rows, skipped, fingerprint, counts = _scan(state, db)
            result.update(counts=counts, skipped=skipped)
        elif verb == "rollback":
            original = receipt(state, args.identifier)
            if original.get("status") != "completed" or original.get("action") != "import-engines":
                raise ConflictError("this engine import is unavailable for rollback")
            rows = {}
            for ident, row in original["rows"].items():
                if db["bindings"].get(ident) == row:
                    rows[ident] = row
                else:
                    result["retained"].append({"id": ident, "skill": row["name"], "path": row["entry"]})
            fingerprint = bindings._digest([str(state.home), db["revision"], args.identifier, rows, result["retained"]])
        else:
            raise ValidationError("unsupported engine import operation")
        if args.expect_fingerprint is not None and fingerprint != args.expect_fingerprint:
            raise ConflictError("Cindy engine import preview is stale")
        action = "bind-engine" if verb == "import-engines" else "unbind-engine"
        changes = [{"action": action, "skill": r["name"], "target": "cindy",
                    "engine": r["sourceEngine"], "path": r["entry"]} for r in rows.values()]
        result.update(changes=changes, fingerprint=fingerprint)
        if not apply or (not rows and verb == "import-engines"):
            return result
        txid = transaction_id("binding-" + verb)
        if verb == "import-engines":
            rows = {ident: {**row, "lastTransaction": txid} for ident, row in rows.items()}
        tx = {"kind": KIND, "scope": str(state.home), "id": txid, "action": verb, "status": "applying",
              "catalog_revision": db["revision"], "fingerprint": fingerprint, "rows": rows,
              "undoes": args.identifier if verb == "rollback" else None, "created_at": utc_now()}
        atomic_write_json(folder / (txid + ".json"), tx)
        _finish(state, db, tx, apply=True)
        return {**result, "transaction": txid, "revision": db["revision"]}

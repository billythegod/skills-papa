"""Bind each project skill root to its own registry and transaction history."""
from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path

from .errors import ConflictError, StateError, ValidationError
from .manager import Manager
from .models import ENGINE_TARGETS, PROJECT_ENGINE_ROOTS, PROJECT_HOSTS, SCOPED_TARGETS
from .state import State
from .util import atomic_write_json, sha256_bytes


def project_state(main, project, host, root):
    project_id = sha256_bytes(str(project).encode())
    root_id = sha256_bytes(f"{host}\0{root}".encode())
    directory = main.home / "projects" / project_id / root_id
    if directory != directory.resolve():
        raise ConflictError(f"symlinked project state: {directory}")
    return State(directory)


def scope_record(state):
    config = state.config()
    scope = config.get("scope", {"type": "user", "path": None})
    if scope.get("type") == "project":
        host = scope.get("host")
        readers = scope.get("readers", [host])
        if (not isinstance(readers, list) or host not in readers
                or not all(isinstance(h, str) and h in PROJECT_HOSTS for h in readers)):
            raise StateError(f"invalid project readers: {state.home}")
        scope = {**scope, "readers": sorted(set(readers))}
    return {**scope, "state_home": str(state.home),
            "targets": {name: str(spec.root) for name, spec in state.target_specs().items()}}


def _verify(main, state):
    record = scope_record(state)
    if (record.get("type") != "project" or record.get("host") not in PROJECT_HOSTS
            or any(not isinstance(record.get(k), str) for k in ("path", "root"))):
        raise StateError(f"invalid project binding: {state.home}")
    host = record["host"]
    root, project = Path(record["root"]), Path(record["path"])
    expected = project_state(main, project, host, root)
    if (root != root.resolve() or project != project.resolve() or root == project
            or not root.is_relative_to(project) or record["targets"] != {host: str(root)}
            or state.home != expected.home):
        raise ConflictError(f"project target moved outside its enrolled binding: {host}")
    return record


def direct_project(state):
    if not state.initialized or state.config().get("scope", {}).get("type") != "project":
        return False
    if len(state.home.parents) < 3 or state.home.parents[1].name != "projects":
        raise StateError("project state is outside the enrolled catalog")
    _verify(State(state.home.parents[2]), state)
    return True


def list_scopes(main):
    scopes = [scope_record(main)]
    for file in sorted((main.home / "projects").glob("*/*/config.json")):
        if file.parent != file.parent.resolve():
            raise StateError(f"symlinked project state: {file.parent}")
        scopes.append(_verify(main, State(file.parent)))
    return scopes


def select(main, project, host, root):
    main.require_initialized()
    catalog = main.home / "projects" / sha256_bytes(str(project).encode())
    matches = []
    for file in sorted(catalog.glob("*/config.json")):
        state = State(file.parent)
        scope = state.config().get("scope", {})
        if (host is None or host in scope.get("readers", [scope.get("host")])) and (root is None or scope.get("root") == str(root)):
            matches.append(state)
    if len(matches) != 1:
        if not matches:
            raise ValidationError("no enrolled root matches the selected project scope")
        raise ValidationError("ambiguous project scope; select --host and --root")
    record = _verify(main, matches[0])
    if record["path"] != str(project):
        raise StateError("project state identity mismatch")
    return matches[0]


def resolve_target(state, requested):
    scope = state.config().get("scope", {})
    owner = scope.get("host")
    if scope.get("type") == "project" and requested in scope.get("readers", [owner]):
        return owner
    return requested


def _overlap(first, second):
    return first.is_relative_to(second) or second.is_relative_to(first)


def enroll(main, project, targets, apply, host, selected_root, readers=()):
    lock = main.exclusive_lock() if apply and main.initialized else nullcontext()
    with lock:
        if project is None:
            if readers:
                raise ValidationError("--reader is only supported for project enrollment")
            state, binding = main, None
        else:
            main.require_initialized()
            if not project.is_dir() or len(targets) != 1:
                raise ValidationError("project init requires an existing project and one --target NAME=PATH")
            name, value = next(iter(targets.items()))
            root = Path(value).expanduser()
            if not root.is_absolute():
                raise ValidationError("project init requires an absolute target root")
            root = root.resolve()
            if (name not in PROJECT_HOSTS or root == project or not root.is_relative_to(project)
                    or host not in (None, name) or selected_root not in (None, root)):
                raise ValidationError("project target must match the selection and lie inside the project")
            native_roots = PROJECT_ENGINE_ROOTS.get(name)
            if native_roots and root not in {(project / rel).resolve() for rel in native_roots}:
                raise ValidationError(f"{name} requires its native skill directory inside the project")
            state = project_state(main, project, name, root)
            binding = {"type": "project", "path": str(project), "host": name, "root": str(root)}
            if state.initialized:
                _verify(main, state)

        existing = list_scopes(main) if main.initialized else []
        proposed = Manager(state).init(apply=False, target_overrides=targets, project=binding)
        if binding and readers:
            scope = proposed["config"]["scope"]
            if any(reader not in PROJECT_HOSTS for reader in readers):
                raise ValidationError("unknown project reader")
            scope["readers"] = sorted({name, *scope.get("readers", []), *readers})
        for target, spec in proposed["config"]["targets"].items():
            root = Path(spec["root"]).expanduser().resolve()
            if (binding or target in (*SCOPED_TARGETS, *ENGINE_TARGETS)) and _overlap(root, main.home):
                raise ConflictError(f"target overlaps Skills Papa state directory: {target}")
            for other in existing:
                if other["state_home"] != str(state.home) and any(
                    _overlap(root, Path(path).expanduser().resolve()) for path in other["targets"].values()
                ):
                    raise ConflictError(f"target overlaps another scope: {target}")
        if apply:
            # The main lock serializes user configuration and project enrollment.
            if not state.initialized:
                state.initialize(proposed["config"])
            elif proposed["config"] != state.config():
                with state.exclusive_lock() if project is not None else nullcontext():
                    atomic_write_json(state.config_path, proposed["config"])
            proposed["apply"] = True
        return proposed

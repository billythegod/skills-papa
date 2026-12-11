from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from .errors import SkillsPapaError, ValidationError
from .frontmatter import parse_skill_markdown
from .util import validate_skill_name
from .vercel import (
    append_vercel_subdir,
    read_vercel_lock,
    validate_source_reference,
    validate_vercel_package,
    vercel_package_from_config,
)


@dataclass
class ResolvedSkill:
    path: Path
    origin: dict[str, Any]


_IGNORED_SOURCE_DIRS = {".git", ".venv", "node_modules", "__pycache__", "dist", "build"}
_MAX_DISCOVERY_DEPTH = 7


def discover_skills(root: Path) -> dict[str, Path]:
    root = root.resolve()
    candidates: dict[str, Path] = {}
    for current, directories, files in os.walk(root):
        directory = Path(current)
        if len(directory.relative_to(root).parts) >= _MAX_DISCOVERY_DEPTH:
            directories.clear()
        else:
            directories[:] = sorted(set(directories) - _IGNORED_SOURCE_DIRS)
        if "SKILL.md" not in files:
            continue
        skill_file = directory / "SKILL.md"
        if skill_file.is_symlink() or not skill_file.is_file():
            continue
        try:
            frontmatter, _ = parse_skill_markdown(skill_file.read_bytes())
        except ValidationError:
            continue
        name = str(frontmatter["name"])
        previous = candidates.get(name)
        if previous is not None and previous != skill_file.parent:
            raise ValidationError(
                f"source contains duplicate skill name {name!r}: {previous} and {skill_file.parent}"
            )
        candidates[name] = skill_file.parent
    return candidates


def _select_skill(root: Path, skill: str | None) -> Path:
    candidates = discover_skills(root)
    if not candidates:
        raise ValidationError(f"no valid SKILL.md found under {root}")
    if skill is not None:
        if skill not in candidates:
            available = ", ".join(sorted(candidates))
            raise ValidationError(f"skill {skill!r} not found; available: {available}")
        return candidates[skill]
    if len(candidates) != 1:
        available = ", ".join(sorted(candidates))
        raise ValidationError(
            f"source contains multiple skills; pass --skill. Available: {available}"
        )
    return next(iter(candidates.values()))


def _github_source(source: str) -> tuple[str, str | None, str | None]:
    base, separator, fragment = source.partition("#")
    ref = _native_ref(fragment) if separator else None
    if base.startswith(("git@", "ssh://", "git://")):
        return base, ref, None
    parsed = urlparse(base)
    if parsed.scheme in {"http", "https"}:
        if parsed.netloc.lower() == "github.com":
            parts = [part for part in parsed.path.split("/") if part]
            if len(parts) >= 2:
                clone_url = (
                    f"https://github.com/{parts[0]}/{parts[1].removesuffix('.git')}.git"
                )
                if len(parts) >= 4 and parts[2] == "tree":
                    revision = _native_ref(parts[3])
                    if ref and ref != revision:
                        raise ValidationError("Git source has conflicting refs")
                    subdir = "/".join(parts[4:]) or None
                    return clone_url, revision, subdir
                return clone_url, ref, None
        return base, ref, None
    parts = base.split("/")
    if len(parts) == 2 and all(parts):
        return (
            f"https://github.com/{parts[0]}/{parts[1].removesuffix('.git')}.git",
            ref,
            None,
        )
    raise ValidationError(f"not a local path or supported git source: {source}")


def _native_ref(value: str) -> str:
    ref = unquote(value)
    if not ref or not ref.isprintable():
        raise ValidationError("Git source ref is invalid")
    return ref


def _source_subdir(root: Path, subdir: str, *, label: str) -> Path:
    selected = (root / subdir).resolve()
    if not selected.is_relative_to(root.resolve()):
        raise ValidationError(f"subdir escapes {label}: {subdir}")
    return selected


def _run(
    command: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 300,
) -> str:
    try:
        completed = subprocess.run(
            command,
            cwd=cwd,
            env=env,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise SkillsPapaError(
            f"command timed out after {timeout}s: {' '.join(command[:3])}"
        ) from exc
    except OSError as exc:
        raise SkillsPapaError(f"cannot run {command[0]}: {exc}") from exc
    if completed.returncode != 0:
        output = completed.stdout.strip()
        raise SkillsPapaError(
            f"command failed (exit {completed.returncode}, {' '.join(command[:3])}): "
            f"{output[-2000:]}"
        )
    return completed.stdout


@contextmanager
def resolve_source(
    source: str,
    *,
    skill: str | None = None,
    subdir: str | None = None,
    fetcher: str = "vercel",
    vercel_package: str | None = None,
    config: dict[str, Any] | None = None,
) -> Iterator[ResolvedSkill]:
    if not source:
        raise ValidationError("source is empty")
    if skill is not None:
        validate_skill_name(skill)
    try:
        local = Path(source).expanduser()
    except RuntimeError as exc:
        raise ValidationError(f"cannot expand local source path: {exc}") from exc
    if local.exists():
        if not local.is_dir():
            raise ValidationError(f"local source is not a directory: {local}")
        root = local.resolve()
        if subdir:
            root = _source_subdir(root, subdir, label="the local source")
        selected = _select_skill(root, skill)
        yield ResolvedSkill(
            selected,
            {"type": "local", "path": str(selected), "source": str(local.resolve())},
        )
        return
    if source in {".", ".."} or source.startswith(("./", "../", "/", "~")):
        raise ValidationError(f"local source directory does not exist: {local}")
    validate_source_reference(source)

    environment = dict(os.environ)
    environment["GIT_TERMINAL_PROMPT"] = "0"
    environment["GH_PROMPT_DISABLED"] = "1"

    with tempfile.TemporaryDirectory(prefix="skills-papa-fetch-") as temporary:
        temporary_root = Path(temporary).resolve()
        if fetcher in {"vercel", "skills-cli"}:
            package = (
                vercel_package_from_config(config or {})
                if vercel_package is None
                else validate_vercel_package(vercel_package)
            )
            if shutil.which("npx") is None:
                raise SkillsPapaError(
                    "the Vercel skills provider requires npx; install Node.js or use "
                    "--fetcher native for a Git-compatible source"
                )
            source_argument = append_vercel_subdir(source, subdir)
            command = [
                "npx",
                "--yes",
                package,
                "add",
                source_argument,
                "--agent",
                "universal",
                "--copy",
                "--yes",
                "--full-depth",
            ]
            if skill:
                command.extend(["--skill", skill])
            environment["DISABLE_TELEMETRY"] = "1"
            environment["DO_NOT_TRACK"] = "1"
            _run(command, cwd=temporary_root, env=environment)
            installed = temporary_root / ".agents/skills"
            selected = _select_skill(installed, skill)
            lock_path = temporary_root / "skills-lock.json"
            origin: dict[str, Any]
            if lock_path.is_file():
                lock = read_vercel_lock(lock_path, scope="project")
                origin = lock["origins"].get(selected.name, {})
                for entry in lock["invalid"]:
                    if entry["skill"] == selected.name:
                        raise ValidationError(
                            f"invalid Vercel origin for {selected.name}: {entry['error']}"
                        )
            else:
                origin = {}
            if not origin:
                origin = {
                    "type": "vercel-skills",
                    "source": source_argument,
                    "source_id": source,
                    "source_type": "unknown",
                    "skill": selected.name,
                    "fetcher": "vercel-labs/skills",
                }
            origin["package"] = package
            yield ResolvedSkill(
                selected,
                origin,
            )
            return
        if fetcher != "native":
            raise ValidationError(f"unsupported fetcher: {fetcher}")
        clone_url, revision, url_subdir = _github_source(source)
        clone_root = temporary_root / "repo"
        command = ["git", "clone", "--depth", "1"]
        if revision:
            command.extend(["--branch", revision])
        command.extend(["--", clone_url, str(clone_root)])
        _run(command, env=environment)
        commit = _run(
            ["git", "rev-parse", "HEAD"], cwd=clone_root, env=environment
        ).strip()
        selected_root = clone_root
        effective_subdir = subdir or url_subdir
        if effective_subdir:
            selected_root = _source_subdir(
                clone_root, effective_subdir, label="cloned repository"
            )
        selected = _select_skill(selected_root, skill)
        yield ResolvedSkill(
            selected,
            {
                "type": "git",
                "url": clone_url,
                "source": source,
                "revision": commit,
                "requested_revision": revision,
                "subdir": selected.relative_to(clone_root).as_posix(),
                "skill": skill,
            },
        )

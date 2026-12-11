from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from urllib.parse import urlsplit

from .errors import ValidationError
from .util import validate_skill_name

DEFAULT_VERCEL_PACKAGE = "skills@1.5.23"
MAX_LOCK_BYTES = 10 * 1024 * 1024
_PACKAGE_PATTERN = re.compile(
    r"skills(?:@(?:latest|\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?))?\Z"
)


def vercel_package_from_config(config: dict[str, Any]) -> str:
    providers = config.get("providers", {})
    if not isinstance(providers, dict):
        raise ValidationError("config.providers must be a mapping")
    provider = providers.get("vercel_skills", {})
    if not isinstance(provider, dict):
        raise ValidationError("config.providers.vercel_skills must be a mapping")
    if provider.get("telemetry", False) is not False:
        raise ValidationError(
            "config.providers.vercel_skills.telemetry must remain false"
        )
    return validate_vercel_package(provider.get("package", DEFAULT_VERCEL_PACKAGE))


def validate_vercel_package(package: object) -> str:
    if not isinstance(package, str) or not _PACKAGE_PATTERN.fullmatch(package):
        raise ValidationError(
            "config.providers.vercel_skills.package must be 'skills', "
            "'skills@latest', or a pinned skills@X.Y.Z version"
        )
    return package


def default_vercel_lock_path(scope: str, *, cwd: Path | None = None) -> Path:
    if scope == "project":
        return (cwd or Path.cwd()) / "skills-lock.json"
    if scope != "global":
        raise ValidationError("Vercel lock scope must be 'global' or 'project'")
    xdg_state = os.environ.get("XDG_STATE_HOME")
    if xdg_state:
        return Path(xdg_state).expanduser() / "skills/.skill-lock.json"
    return Path.home() / ".agents/.skill-lock.json"


def _text_field(
    entry: dict[str, Any], key: str, *, required: bool = False
) -> str | None:
    value = entry.get(key)
    if value is None and not required:
        return None
    if isinstance(value, str) and not value.strip() and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"Vercel lock entry has invalid {key}")
    value = value.strip()
    if len(value) > 4096 or not value.isprintable():
        raise ValidationError(f"Vercel lock entry has unsafe {key}")
    if key in {"source", "sourceUrl"}:
        validate_source_reference(value, label=f"Vercel lock entry {key}")
    return value


def validate_source_reference(source: str, *, label: str = "remote source") -> None:
    if not source or source.startswith("-") or not source.isprintable():
        raise ValidationError(f"{label} has an invalid value")
    try:
        parsed = urlsplit(source)
    except ValueError as exc:
        raise ValidationError(f"{label} has a malformed URL") from exc
    if parsed.scheme not in {"http", "https"}:
        return
    if parsed.username is not None or parsed.password is not None:
        raise ValidationError(
            f"{label} contains URL credentials; use a configured credential helper"
        )
    try:
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError as exc:
        raise ValidationError(f"{label} has a malformed URL") from exc
    if not hostname:
        raise ValidationError(f"{label} has a malformed URL")


def _is_bare_shorthand(source: str) -> bool:
    return (
        ":" not in source and not source.startswith(".") and not source.startswith("/")
    )


def _skill_folder(skill_path: str, *, label: str = "Vercel lock skillPath") -> str:
    normalized = skill_path.replace("\\", "/")
    path = PurePosixPath(normalized)
    if (
        not skill_path.isprintable()
        or PureWindowsPath(skill_path).drive
        or path.is_absolute()
        or ".." in path.parts
    ):
        raise ValidationError(f"{label} must stay within its source")
    parts = list(path.parts)
    if parts and parts[-1].lower() == "skill.md":
        parts.pop()
    return "/".join(parts)


def _format_source(source: str, ref: str | None) -> str:
    if ref and "#" in source:
        if source.partition("#")[2] != ref:
            raise ValidationError("Vercel source has conflicting refs")
        return source
    return f"{source}#{ref}" if ref else source


def _with_vercel_folder(source: str, folder: str) -> str | None:
    if "#" in folder:
        return None
    base, _, ref = source.partition("#")
    if _is_bare_shorthand(base) and "/" in base and "@" not in base:
        parts = base.rstrip("/").split("/")
        if len(parts) >= 2:
            parts[1] = parts[1].removesuffix(".git")
            if all(parts[:2]):
                return _format_source(f"{'/'.join(parts)}/{folder}", ref)
    parsed = urlsplit(base)
    if parsed.scheme not in {"http", "https"} or parsed.query:
        return None
    if parsed.netloc == "github.com":
        if re.fullmatch(r"/[^/]+/[^/]+/tree/[^/]+(?:/.*)?", parsed.path):
            return f"{base.rstrip('/')}/{folder}"
        if not re.fullmatch(r"/[^/]+/[^/]+/?", parsed.path):
            return None
        marker = "tree"
    elif parsed.netloc == "gitlab.com":
        if re.fullmatch(r"/.+?/-/tree/[^/]+(?:/.*)?", parsed.path):
            return f"{base.rstrip('/')}/{folder}"
        if parsed.path.strip("/").count("/") < 1 or "/-/" in parsed.path:
            return None
        marker = "-/tree"
    else:
        return None
    if not ref or not re.fullmatch(r"[A-Za-z0-9._-]+", ref):
        return None
    return f"{base.rstrip('/').removesuffix('.git')}/{marker}/{ref}/{folder}"


def _entry_source(entry: dict[str, Any], lock_dir: Path) -> str:
    source_type = _text_field(entry, "sourceType", required=True)
    source = _text_field(entry, "source", required=True)
    source_url = _text_field(entry, "sourceUrl")
    ref = _text_field(entry, "ref")
    skill_path = _text_field(entry, "skillPath")
    assert source_type is not None and source is not None

    if source_type == "local":
        folder = _skill_folder(skill_path) if skill_path else ""
        try:
            root = (lock_dir / Path(source_url or source).expanduser()).resolve()
            selected_path = (root / folder).resolve()
        except (OSError, RuntimeError) as exc:
            raise ValidationError(
                "Vercel lock entry has an invalid local source path"
            ) from exc
        if not selected_path.is_relative_to(root):
            raise ValidationError("Vercel lock skillPath must stay within its source")
        return str(selected_path)

    def usable_source() -> str:
        if source_url:
            return source_url
        if source_type in {"git", "gitlab"} and _is_bare_shorthand(source):
            raise ValidationError(
                "Vercel lock entry lost its original Git host; sourceUrl is required"
            )
        return source

    if not skill_path:
        selected = (
            (source_url or source) if source_type == "github" else usable_source()
        )
        return _format_source(selected, ref)

    selected = source if source_type == "github" else usable_source()
    folder = _skill_folder(skill_path)
    selected = _format_source(selected, ref)
    return (_with_vercel_folder(selected, folder) or selected) if folder else selected


def origin_from_vercel_entry(
    name: str, entry: dict[str, Any], *, lock_dir: Path
) -> dict[str, Any]:
    validate_skill_name(name)
    source_type = _text_field(entry, "sourceType", required=True)
    source_id = _text_field(entry, "source", required=True)
    assert source_type is not None and source_id is not None
    origin: dict[str, Any] = {
        "type": "vercel-skills",
        "fetcher": "vercel-labs/skills",
        "source": _entry_source(entry, lock_dir),
        "source_id": source_id,
        "source_type": source_type,
        "skill": name,
    }
    for source_key, origin_key in (
        ("sourceUrl", "source_url"),
        ("ref", "ref"),
        ("skillPath", "skill_path"),
        ("skillFolderHash", "upstream_hash"),
        ("computedHash", "upstream_hash"),
        ("wellKnownDigest", "well_known_digest"),
    ):
        value = _text_field(entry, source_key)
        if value is not None:
            origin[origin_key] = value
    return origin


def read_vercel_lock(path: Path, *, scope: str) -> dict[str, Any]:
    if scope not in {"global", "project"}:
        raise ValidationError("Vercel lock scope must be 'global' or 'project'")
    try:
        path = path.expanduser()
        file_stat = path.stat()
        lock_dir = path.parent.resolve()
        resolved_path = path.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValidationError(f"cannot read Vercel lock file {path}: {exc}") from exc
    if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_size > MAX_LOCK_BYTES:
        raise ValidationError(
            f"Vercel lock must be a regular JSON file no larger than {MAX_LOCK_BYTES} bytes"
        )
    try:
        with path.open("rb") as file:
            raw = file.read(MAX_LOCK_BYTES + 1)
        if len(raw) > MAX_LOCK_BYTES:
            raise ValidationError(f"Vercel lock exceeds {MAX_LOCK_BYTES} bytes")
        value = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise ValidationError(f"invalid Vercel lock file {path}: {exc}") from exc
    if not isinstance(value, dict) or type(value.get("version")) is not int:
        raise ValidationError("Vercel lock must contain an integer version")
    raw_skills = value.get("skills")
    if not isinstance(raw_skills, dict):
        raise ValidationError("Vercel lock must contain a skills mapping")

    origins: dict[str, dict[str, Any]] = {}
    invalid: list[dict[str, str]] = []
    for raw_name, raw_entry in sorted(
        raw_skills.items(), key=lambda item: str(item[0])
    ):
        name = str(raw_name)
        try:
            if not isinstance(raw_entry, dict):
                raise ValidationError("lock entry must be a mapping")
            origins[name] = origin_from_vercel_entry(name, raw_entry, lock_dir=lock_dir)
        except ValidationError as exc:
            invalid.append({"skill": name, "error": str(exc)})
    return {
        "path": str(resolved_path),
        "scope": scope,
        "version": value["version"],
        "origins": origins,
        "invalid": invalid,
    }


def append_vercel_subdir(source: str, subdir: str | None) -> str:
    if not subdir:
        return source
    folder = _skill_folder(subdir, label="--subdir")
    if not folder:
        return source
    updated = _with_vercel_folder(source, folder)
    if updated is None:
        raise ValidationError(
            "--subdir with the Vercel provider requires owner/repo or a GitHub/GitLab "
            "URL with a ref; use --fetcher native for other Git sources"
        )
    return updated

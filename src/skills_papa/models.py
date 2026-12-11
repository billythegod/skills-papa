from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import StateError
from .util import content_id, validate_relative_path, validate_sha256

VERSION = "0.3.4+local.20261130.6"
SCHEMA_VERSION = 1

# These hosts have independent roots and can consume a published universal profile.
SCOPED_TARGETS = ("workbuddy", "cindy")
AUTHOR_FRONTMATTER_TARGETS = ("kiro", "antigravity", *SCOPED_TARGETS)
NATIVE_TARGETS = ("qoder", *AUTHOR_FRONTMATTER_TARGETS)
ENGINE_TARGETS = ("pi", "zcode", "cindy-codex", "cindy-pi", "eworkcode")
PROJECT_HOSTS = ("codex", "claude", "opencode", *NATIVE_TARGETS, *ENGINE_TARGETS)
ENGINE_FORMATS = {"cindy-codex": "codex", "cindy-pi": "pi", "eworkcode": "zcode"}
PROJECT_ENGINE_ROOTS = {
    "pi": (".pi/skills", ".agents/skills"),
    "cindy-pi": (".pi/skills", ".agents/skills"),
    "zcode": (".zcode/skills", ".agents/skills"),
    "eworkcode": (".zcode/skills", ".agents/skills"),
    "cindy-codex": (".codex/skills", ".agents/skills"),
}
SUPPORTED_TARGETS = ("codex", "claude", "opencode", "universal", *NATIVE_TARGETS, *ENGINE_TARGETS)
DISTRIBUTION_TARGETS = tuple(target for target in SUPPORTED_TARGETS if target != "universal")
DEFAULT_ENABLED_TARGETS = ("codex", "claude", "opencode")


@dataclass(frozen=True)
class FileRecord:
    path: str
    sha256: str
    size: int
    mode: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "sha256": self.sha256,
            "size": self.size,
            "mode": self.mode,
        }

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> FileRecord:
        if not isinstance(value, dict):
            raise StateError("invalid manifest file record")
        path, digest = value.get("path"), value.get("sha256")
        size, mode = value.get("size"), value.get("mode")
        if not isinstance(path, str) or validate_relative_path(path) != path:
            raise StateError(f"invalid manifest file path: {path!r}")
        validate_sha256(digest)
        if type(size) is not int or size < 0 or type(mode) is not int or not 0 <= mode <= 0o777:
            raise StateError(f"invalid manifest file size or mode: {path}")
        return cls(path, digest, size, mode)


def manifest_content_id(files, directories):
    records = [(item.path, item.sha256, item.mode) for item in files]
    # NUL cannot occur in a file path. It separates directory records from file records.
    records.extend(("\0dir/" + path, "", mode) for path, mode in directories.items())
    return content_id(records)


@dataclass
class PendingManifest:
    name: str
    description: str
    version: str | None
    content_id: str
    files: list[FileRecord]
    source_paths: dict[str, Path]
    origin: dict[str, Any]
    warnings: list[str] = field(default_factory=list)
    directories: dict[str, int] = field(default_factory=dict)

    def as_manifest_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "name": self.name,
            "description": self.description,
            "version": self.version,
            "content_id": self.content_id,
            **({"directories": self.directories} if self.directories else {}),
            "files": [record.as_dict() for record in self.files],
        }


@dataclass
class AdapterResult:
    files: dict[str, bytes]
    modes: dict[str, int]
    warnings: list[str] = field(default_factory=list)
    preserve_modes: bool = False
    directories: dict[str, int] = field(default_factory=dict)


@dataclass
class TargetSpec:
    name: str
    root: Path
    protected_names: set[str] = field(default_factory=set)


@dataclass
class Change:
    action: str
    target: str | None
    skill: str
    path: str | None = None
    detail: str | None = None

    def as_dict(self) -> dict[str, Any]:
        value: dict[str, Any] = {
            "action": self.action,
            "skill": self.skill,
        }
        if self.target is not None:
            value["target"] = self.target
        if self.path is not None:
            value["path"] = self.path
        if self.detail is not None:
            value["detail"] = self.detail
        return value

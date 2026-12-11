"""Independent, reversible invocation overrides for managed host deployments."""
from __future__ import annotations

import re
from dataclasses import replace

import yaml

from .errors import ValidationError
from .frontmatter import (
    _target_invocation_policy,
    parse_codex_sidecar,
    parse_skill_markdown,
    render_skill_markdown,
)
from .models import ENGINE_FORMATS
from .util import sha256_bytes, validate_relative_path

SIDECAR = "agents/openai.yaml"
SKILL = "SKILL.md"
CHECKSUM = "MANIFEST.sha256"
_CHECKSUM_LINE = re.compile(r"([a-f0-9]{64})( [ *])(.+)")


def _sidecar(files):
    return parse_codex_sidecar(files[SIDECAR]) if SIDECAR in files else {}


def _qoder_flag(frontmatter, keys, default):
    for key in keys:
        value = frontmatter.get(key)
        if value is not None:
            # Qoder accepts YAML true and a case-insensitive string "true".
            return value is True or (isinstance(value, str) and value.strip().lower() == "true")
    return default


def _qoder_user_invocable(frontmatter):
    return _qoder_flag(frontmatter, ("user-invocable", "user_invocable", "userInvocable"), True)


def invocation_mode(result, target):
    target = ENGINE_FORMATS.get(target, target)
    if target == "qoder":
        frontmatter, _ = parse_skill_markdown(result.files[SKILL])
        disabled = _qoder_flag(frontmatter, ("disable-model-invocation", "disable_model_invocation"), False)
        if disabled and not _qoder_user_invocable(frontmatter):
            return "disabled"
    elif target == "workbuddy":
        frontmatter, _ = parse_skill_markdown(result.files[SKILL])
        disabled = frontmatter.get("disable-model-invocation") is True
        if frontmatter.get("disable") is True or (disabled and frontmatter.get("user-invocable") is False):
            return "disabled"
    elif target in {"antigravity", "pi"}:
        frontmatter, _ = parse_skill_markdown(result.files[SKILL])
        flag = frontmatter.get("disable-model-invocation", False)
        if type(flag) is not bool:
            return "unknown"
        disabled = flag
    elif target == "codex":
        disabled = _sidecar(result.files).get("policy", {}).get("allow_implicit_invocation") is False
    elif target in {"claude", "opencode"}:
        frontmatter, _ = parse_skill_markdown(result.files[SKILL])
        flag = None
        if target == "opencode":
            metadata = frontmatter.get("metadata", {})
            if not isinstance(metadata, dict):
                raise ValidationError("OpenCode skill metadata must be a mapping")
            flag = metadata.get("opencode/autoinvoke")
        disabled = str(flag).lower() == "false" if flag is not None else frontmatter.get("disable-model-invocation") is True
        if target == "claude" and disabled and frontmatter.get("user-invocable") is False:
            return "disabled"
    else:
        raise ValidationError(f"unsupported invocation target: {target}")
    return "manual" if disabled else "auto"


def apply_invocation(result, target, mode):
    target = ENGINE_FORMATS.get(target, target)
    if mode is None:
        return result
    if mode not in ("auto", "manual"):
        raise ValidationError(f"invalid stored invocation mode: {mode}")
    if mode == invocation_mode(result, target):
        return result
    files = result.files.copy()
    modes = result.modes.copy()
    allow = mode == "auto"
    if target == "codex":
        path = SIDECAR
        data = _sidecar(files)
        data.setdefault("policy", {})["allow_implicit_invocation"] = allow
        output = yaml.safe_dump(data, allow_unicode=True, sort_keys=False).encode()
    elif target in {"claude", "opencode", "qoder", "antigravity", "workbuddy", "pi"}:
        path = SKILL
        frontmatter, body = parse_skill_markdown(files[path])
        if target == "workbuddy":
            if frontmatter.get("disable") is True:
                raise ValidationError("WorkBuddy skill is disabled by its author")
            if not allow and frontmatter.get("user-invocable") is False:
                raise ValidationError("WorkBuddy manual invocation requires user-invocable: true")
        if target == "claude" and not allow and frontmatter.get("user-invocable") is False:
            raise ValidationError("Claude manual invocation requires user-invocable: true")
        if target == "qoder" and not allow and not _qoder_user_invocable(frontmatter):
            raise ValidationError("Qoder manual invocation requires user-invocable: true")
        frontmatter["disable-model-invocation"] = not allow
        if target == "opencode":
            metadata = frontmatter.setdefault("metadata", {})
            if not isinstance(metadata, dict):
                raise ValidationError("OpenCode skill metadata must be a mapping")
            metadata["opencode/autoinvoke"] = "true" if allow else "false"
        if target == "workbuddy" or result.preserve_modes:
            output = render_skill_markdown(frontmatter, "") + body.encode("utf-8")
        else:
            output = render_skill_markdown(frontmatter, body)
    else:
        raise ValidationError(f"unsupported invocation target: {target}")
    files[path] = output
    modes.setdefault(path, 0o644)
    if CHECKSUM in files:
        files[CHECKSUM] = refresh_checksums(files, lambda name: path == name)
    directories = result.directories
    if result.preserve_modes and path == SIDECAR and "agents" not in directories:
        directories = {**directories, "agents": 0o755}
    return replace(result, files=files, modes=modes, directories=directories)


EXACT_POLICY_TARGETS = {"codex", "claude", "opencode", "qoder", "antigravity", "workbuddy", "pi"}


def _exact_mode(result, target):
    current = invocation_mode(result, target)
    if target == "antigravity" and current == "manual":
        fields, _ = parse_skill_markdown(result.files[SKILL])
        return "disabled" if fields.get("disable-slash-command") is True else current
    return current


def _disable_exact(result, target):
    front, body = parse_skill_markdown(result.files[SKILL])
    front["disable-model-invocation"] = True
    key = "disable-slash-command" if target == "antigravity" else "user-invocable"
    front[key] = target == "antigravity"
    files = {**result.files, SKILL: render_skill_markdown(front, "") + body.encode("utf-8")}
    if CHECKSUM in files:
        files[CHECKSUM] = refresh_checksums(files, lambda path: path == SKILL)
    return replace(result, files=files)


def translate_exact(result, targets, *, owner=None, override=None, in_place=False):
    """Keep the source intact apart from native files needed to express an author restriction."""
    original = result
    front, _ = parse_skill_markdown(original.files[SKILL])
    metadata = front.get("metadata", {})
    opencode_manual = isinstance(metadata, dict) and str(metadata.get("opencode/autoinvoke")).lower() == "false"
    implicit = _sidecar(original.files).get("policy", {}).get("allow_implicit_invocation")
    manual = _qoder_flag(front, ("disable-model-invocation", "disable_model_invocation"), False)
    disabled = front.get("disable") is True or manual and not _qoder_user_invocable(front)
    if front.get("disable-slash-command") is True and manual:
        disabled = True
    reports = []
    for target in targets:
        # Cindy lists sources from its Codex, Claude and Pi engines. Their native
        # declarations govern execution when the shared directory identifies them.
        if target == "cindy" and any(h in {"codex", "claude", "pi", "cindy-codex", "cindy-pi"} for h in targets):
            continue
        engine = ENGINE_FORMATS.get(target, target)
        native = engine in EXACT_POLICY_TARGETS
        preference = _target_invocation_policy(front, engine)
        restricted = disabled or manual or opencode_manual or implicit is False or preference is False
        if not restricted:
            continue
        mode = "disabled" if disabled else "manual"
        requested = override if owner == target and override else ("auto" if preference is True and not disabled else mode)
        before = result
        effective = _exact_mode(result, target) if native else "unsupported"
        if in_place:
            status = "in-place"
        elif not native or (requested == "disabled" and effective != "disabled"
                            and target not in {"claude", "qoder", "workbuddy", "antigravity"}):
            raise ValidationError(f"{target} cannot enforce the source's {mode} invocation restriction in this package; choose a target with an equivalent native setting")
        else:
            if effective != requested:
                result = _disable_exact(result, target) if requested == "disabled" else apply_invocation(result, target, requested)
            effective = _exact_mode(result, target)
            status = ("override" if target == owner and override else
                      "translated" if result.files != before.files else "native")
        changed = sorted(path for path, data in result.files.items() if data != before.files.get(path))
        reports.append({"source_mode": mode, "target": target, "target_mode": effective,
                        "status": status, "changed_files": changed})
    return result, reports


def refresh_checksums(files, select, *, verify_original=False, omit_codex_sidecar=False):
    try:
        raw = files[CHECKSUM].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError("package checksum must be UTF-8") from exc
    lines = []
    seen = set()
    for line in raw.splitlines(keepends=True):
        content = line.rstrip("\r\n")
        if not content.strip() or content.lstrip().startswith("#"):
            lines.append(line)
            continue
        match = _CHECKSUM_LINE.fullmatch(content)
        if match is None:
            raise ValidationError("invalid package checksum entry")
        path = validate_relative_path(match[3])
        if path == CHECKSUM or path in seen:
            raise ValidationError(f"invalid or repeated package checksum path: {path}")
        seen.add(path)
        value = files.get(path)
        if value is None:
            if omit_codex_sidecar and path == SIDECAR:
                continue
            raise ValidationError(f"package checksum points to missing file: {path}")
        if select(path):
            digest = sha256_bytes(value)
            if verify_original and digest != match[1]:
                raise ValidationError(f"package checksum mismatch: {path}")
            line = digest + line[len(digest):]
        lines.append(line)
    return "".join(lines).encode()

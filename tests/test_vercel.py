from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import make_skill

from skills_papa import fetch
from skills_papa.errors import SkillsPapaError, ValidationError
from skills_papa.fetch import resolve_source
from skills_papa.vercel import (
    DEFAULT_VERCEL_PACKAGE,
    append_vercel_subdir,
    default_vercel_lock_path,
    read_vercel_lock,
    vercel_package_from_config,
)


def write_lock(path: Path, skills: dict, *, version: int = 1) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"version": version, "skills": skills}), encoding="utf-8"
    )


def test_vercel_provider_downloads_only_to_temporary_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[list[str], Path, dict[str, str]]] = []
    monkeypatch.setattr(fetch.shutil, "which", lambda command: "/usr/bin/npx")

    def fake_run(command, *, cwd=None, env=None, timeout=300):
        assert cwd is not None and env is not None
        calls.append((command, cwd, env))
        make_skill(cwd / ".agents/skills")
        write_lock(
            cwd / "skills-lock.json",
            {
                "sample-skill": {
                    "source": "owner/repository",
                    "sourceUrl": "https://github.com/owner/repository.git",
                    "sourceType": "github",
                    "ref": "main",
                    "skillPath": "skills/sample-skill/SKILL.md",
                    "computedHash": "a" * 64,
                }
            },
        )
        return "installed"

    monkeypatch.setattr(fetch, "_run", fake_run)
    with resolve_source(
        "owner/repository",
        skill="sample-skill",
        fetcher="vercel",
        vercel_package=DEFAULT_VERCEL_PACKAGE,
    ) as resolved:
        assert resolved.path.name == "sample-skill"
        assert resolved.origin == {
            "type": "vercel-skills",
            "fetcher": "vercel-labs/skills",
            "source": "owner/repository/skills/sample-skill#main",
            "source_id": "owner/repository",
            "source_type": "github",
            "skill": "sample-skill",
            "source_url": "https://github.com/owner/repository.git",
            "ref": "main",
            "skill_path": "skills/sample-skill/SKILL.md",
            "upstream_hash": "a" * 64,
            "package": DEFAULT_VERCEL_PACKAGE,
        }
    command, temporary_root, environment = calls[0]
    assert command[:4] == ["npx", "--yes", DEFAULT_VERCEL_PACKAGE, "add"]
    assert command[4] == "owner/repository"
    assert command[-2:] == ["--skill", "sample-skill"]
    assert {"--agent", "--copy", "--yes", "--full-depth"} <= set(command)
    assert environment["DISABLE_TELEMETRY"] == "1"
    assert environment["DO_NOT_TRACK"] == "1"
    assert environment["GIT_TERMINAL_PROMPT"] == "0"
    assert environment["GH_PROMPT_DISABLED"] == "1"
    assert not temporary_root.exists()


def test_read_vercel_lock_normalizes_sources_and_skips_invalid_entries(
    tmp_path: Path,
) -> None:
    lock_path = tmp_path / "project/skills-lock.json"
    write_lock(
        lock_path,
        {
            "sample-skill": {
                "source": "owner/repository",
                "sourceType": "github",
                "ref": "v2",
                "skillPath": "skills/sample-skill/SKILL.md",
                "computedHash": "b" * 64,
            },
            "local-skill": {
                "source": "../local-skill",
                "sourceType": "local",
                "computedHash": "c" * 64,
            },
            "Bad Skill": {
                "source": "owner/repository",
                "sourceType": "github",
                "computedHash": "d" * 64,
            },
            "lost-host": {
                "source": "owner/repository",
                "sourceType": "git",
                "computedHash": "e" * 64,
            },
            "absolute-path": {
                "source": "owner/repository",
                "sourceType": "github",
                "skillPath": "/etc/SKILL.md",
            },
        },
    )
    lock = read_vercel_lock(lock_path, scope="project")
    assert lock["origins"]["sample-skill"]["source"] == (
        "owner/repository/skills/sample-skill#v2"
    )
    assert lock["origins"]["local-skill"]["source"] == str(
        (lock_path.parent / "../local-skill").resolve()
    )
    assert {item["skill"] for item in lock["invalid"]} == {
        "Bad Skill",
        "absolute-path",
        "lost-host",
    }


def test_vercel_lock_rejects_credential_bearing_source(tmp_path: Path) -> None:
    lock_path = tmp_path / "skills-lock.json"
    write_lock(
        lock_path,
        {
            "sample-skill": {
                "source": "https://token@example.com/repository.git",
                "sourceType": "git",
                "computedHash": "f" * 64,
            }
        },
    )
    lock = read_vercel_lock(lock_path, scope="project")
    assert lock["origins"] == {}
    assert "credentials" in lock["invalid"][0]["error"]


def test_vercel_defaults_are_pinned_and_xdg_aware(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert default_vercel_lock_path("global") == (
        tmp_path / "state/skills/.skill-lock.json"
    )
    assert default_vercel_lock_path("project", cwd=tmp_path) == (
        tmp_path / "skills-lock.json"
    )
    assert vercel_package_from_config({}) == DEFAULT_VERCEL_PACKAGE
    with pytest.raises(ValidationError, match="config.providers must be a mapping"):
        vercel_package_from_config({"providers": []})
    with pytest.raises(ValidationError, match="must be"):
        vercel_package_from_config(
            {"providers": {"vercel_skills": {"package": "evil-package"}}}
        )
    with pytest.raises(ValidationError, match="must remain false"):
        vercel_package_from_config(
            {"providers": {"vercel_skills": {"telemetry": True}}}
        )


def test_malformed_url_is_a_per_entry_lock_error(tmp_path: Path) -> None:
    lock_path = tmp_path / "skills-lock.json"
    write_lock(
        lock_path,
        {
            "valid-skill": {"source": "owner/repo", "sourceType": "github"},
            "malformed-skill": {
                "source": "https://[example.com/repository.git",
                "sourceType": "git",
            },
        },
    )
    lock = read_vercel_lock(lock_path, scope="project")
    assert set(lock["origins"]) == {"valid-skill"}
    assert lock["invalid"] == [
        {
            "skill": "malformed-skill",
            "error": "Vercel lock entry source has a malformed URL",
        }
    ]


def test_lock_version_is_an_integer(tmp_path: Path) -> None:
    lock_path = tmp_path / "skills-lock.json"
    lock_path.write_text('{"version":true,"skills":{}}', encoding="utf-8")
    with pytest.raises(ValidationError, match="integer version"):
        read_vercel_lock(lock_path, scope="project")


def test_vercel_subdir_uses_provider_tree_urls() -> None:
    assert append_vercel_subdir("owner/repository#main", "skills/demo") == (
        "owner/repository/skills/demo#main"
    )
    assert append_vercel_subdir(
        "https://github.com/owner/repository.git#main", "skills/demo"
    ) == ("https://github.com/owner/repository/tree/main/skills/demo")
    assert append_vercel_subdir(
        "https://gitlab.com/group/subgroup/repo/-/tree/main", "skills/demo"
    ) == ("https://gitlab.com/group/subgroup/repo/-/tree/main/skills/demo")
    with pytest.raises(ValidationError, match="URL with a ref"):
        append_vercel_subdir("https://gitlab.com/group/repo", "skills/demo")


def test_local_path_errors_do_not_launch_a_remote_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        fetch, "_run", lambda *args, **kwargs: pytest.fail("unexpected subprocess")
    )
    missing = tmp_path / "missing"
    with (
        pytest.raises(ValidationError, match="local source directory does not exist"),
        resolve_source(str(missing)),
    ):
        pytest.fail("unexpected resolved path")
    build = tmp_path / "build"
    build.mkdir()
    make_skill(tmp_path / "other")
    with (
        pytest.raises(ValidationError, match="subdir escapes the local source"),
        resolve_source(str(build), subdir="../other"),
    ):
        pytest.fail("unexpected resolved path")


def test_native_git_records_ref_and_commit_without_using_provider_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git = shutil.which("git")
    if not git:
        pytest.skip("Git is required for native source resolution")
    repository = tmp_path / "repository"
    repository.mkdir()
    source = make_skill(repository / "skills")

    def git_run(*args: str) -> str:
        return subprocess.run(
            [git, "-C", str(repository), *args],
            text=True,
            check=True,
            capture_output=True,
        ).stdout.strip()

    git_run("init", "-q")
    git_run("add", "skills")
    git_run(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.com",
        "commit",
        "--no-gpg-sign",
        "-qm",
        "Fixture skill",
    )
    git_run("tag", "v1")
    commit = git_run("rev-parse", "HEAD")
    (source / "scripts/run.sh").write_text("#!/bin/sh\necho newer\n", encoding="utf-8")
    git_run(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.com",
        "commit",
        "--no-gpg-sign",
        "-qam",
        "Newer default branch content",
    )
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{repository.as_uri()}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/owner/repository.git")

    with resolve_source(
        "owner/repository#v1",
        skill="sample-skill",
        subdir="skills",
        fetcher="native",
        config={"providers": []},
    ) as resolved:
        assert resolved.origin["requested_revision"] == "v1"
        assert resolved.origin["revision"] == commit
        assert resolved.origin["source"] == "owner/repository#v1"
        assert resolved.origin["subdir"] == "skills/sample-skill"
        selected = resolved.path
        assert (selected / "scripts/run.sh").read_text(encoding="utf-8") == (
            "#!/bin/sh\necho ok\n"
        )
    assert not selected.exists()


def test_remote_source_rejects_embedded_credentials_before_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        fetch, "_run", lambda *args, **kwargs: pytest.fail("unexpected subprocess")
    )
    for provider in ("native", "vercel"):
        with (
            pytest.raises(ValidationError, match="URL credentials") as error,
            resolve_source(
                "https://sample-token@example.com/repository.git", fetcher=provider
            ),
        ):
            pytest.fail("unexpected resolved path")
        assert "sample-token" not in str(error.value)


def test_broken_provider_lock_is_not_replaced_with_unverified_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(fetch.shutil, "which", lambda command: "/usr/bin/npx")

    def fake_run(command, *, cwd=None, env=None, timeout=300):
        make_skill(cwd / ".agents/skills")
        write_lock(
            cwd / "skills-lock.json",
            {"sample-skill": {"source": "owner/repository", "sourceType": "git"}},
        )
        return "installed"

    monkeypatch.setattr(fetch, "_run", fake_run)
    with (
        pytest.raises(
            ValidationError,
            match="invalid Vercel origin for sample-skill.*original Git host",
        ),
        resolve_source("owner/repository", skill="sample-skill"),
    ):
        pytest.fail("unexpected resolved path")


def test_subprocess_uses_no_stdin_and_reports_launch_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing_binary(command, **kwargs):
        assert kwargs["stdin"] == fetch.subprocess.DEVNULL
        raise FileNotFoundError("test tool unavailable")

    monkeypatch.setattr(fetch.subprocess, "run", missing_binary)
    with pytest.raises(
        SkillsPapaError, match="cannot run test-command: test tool unavailable"
    ):
        fetch._run(["test-command"])

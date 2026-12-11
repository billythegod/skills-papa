from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from conftest import make_skill


def invoke(
    project_root: Path, *arguments: object, as_json: bool = True
) -> subprocess.CompletedProcess[str]:
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(project_root / "src")
    flags = ["--json"] if as_json else []
    return subprocess.run(
        [sys.executable, "-B", "-m", "skills_papa", *flags, *map(str, arguments)],
        cwd=project_root,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
    )


def test_cli_reports_usage_and_filesystem_errors_in_requested_format(
    tmp_path: Path,
) -> None:
    project_root = Path(__file__).parents[1]
    bad_args = ("add", "owner/repo", "--target", "unknown")
    usage = invoke(project_root, *bad_args)
    assert usage.returncode == 2
    assert json.loads(usage.stdout)["error"]["type"] == "UsageError"
    assert "invalid choice" in json.loads(usage.stdout)["error"]["message"]
    assert usage.stderr == ""

    human = invoke(project_root, *bad_args, as_json=False)
    assert human.returncode == 2
    assert human.stdout == ""
    assert "usage: skills-papa add" in human.stderr
    assert "invalid choice" in human.stderr

    blocked = tmp_path / "not-directory"
    blocked.write_text("keep this", encoding="utf-8")
    failed = invoke(project_root, "--home", blocked / "state", "init", "--apply")
    assert failed.returncode == 2
    assert json.loads(failed.stdout)["error"]["type"] == "NotADirectoryError"
    assert failed.stderr == ""
    assert blocked.read_text(encoding="utf-8") == "keep this"


def test_cli_end_to_end(tmp_path: Path) -> None:
    project_root = Path(__file__).parents[1]
    state = tmp_path / "state"
    codex = tmp_path / "codex"
    claude = tmp_path / "claude"
    opencode = tmp_path / "opencode"
    universal = tmp_path / "universal"
    skill = make_skill(tmp_path / "input")
    init = invoke(
        project_root,
        "--home",
        state,
        "init",
        "--target",
        f"codex={codex}",
        "--target",
        f"claude={claude}",
        "--target",
        f"opencode={opencode}",
        "--target",
        f"universal={universal}",
        "--target",
        f"qoder={tmp_path / 'qoder'}",
        "--apply",
    )
    assert init.returncode == 0, init.stderr
    added = invoke(
        project_root,
        "--home",
        state,
        "add",
        skill,
        "--target",
        "codex",
        "--apply",
        "--sync",
    )
    assert added.returncode == 0, added.stderr
    payload = json.loads(added.stdout)
    assert payload["sync"]["transaction"].startswith("sync-")
    assert (codex / "sample-skill/SKILL.md").is_file()
    doctor = invoke(project_root, "--home", state, "doctor")
    assert doctor.returncode == 0, doctor.stderr
    assert json.loads(doctor.stdout)["ok"] is True


def test_add_sync_previews_conflicts_and_has_one_rollback_boundary(managed, tmp_path: Path) -> None:
    state, _, targets = managed
    project_root = Path(__file__).parents[1]
    source = make_skill(tmp_path / "input")
    existing = make_skill(targets["codex"], body="Unmanaged original.\n")
    original = (existing / "SKILL.md").read_bytes()
    before = state.registry_path.read_bytes()
    arguments = ("--home", state.home, "add", source, "--target", "codex", "--sync")

    for flags in ((), ("--apply",)):
        failed = invoke(project_root, *arguments, *flags)
        assert failed.returncode == 2
        assert "unmanaged destination differs" in json.loads(failed.stdout)["error"]["message"]
        assert state.registry_path.read_bytes() == before
        assert (existing / "SKILL.md").read_bytes() == original
        assert not list(state.transactions_dir.glob("*.json"))
        assert not list(state.manifests_dir.rglob("*.json"))

    preview = invoke(project_root, *arguments, "--on-conflict", "backup")
    assert preview.returncode == 0
    planned = json.loads(preview.stdout)
    assert planned["sync"]["changes"][0]["action"] == "replace-unmanaged"
    assert state.registry_path.read_bytes() == before
    applied = invoke(project_root, *arguments, "--on-conflict", "backup", "--apply")
    assert applied.returncode == 0
    result = json.loads(applied.stdout)
    assert result["sync"]["changes"] == planned["sync"]["changes"]
    assert result["transaction"] == result["sync"]["transaction"]
    assert len(list(state.transactions_dir.glob("*.json"))) == 1
    assert (existing / "SKILL.md").read_bytes() != original

    rolled_back = invoke(project_root, "--home", state.home, "rollback", result["transaction"], "--apply")
    assert rolled_back.returncode == 0
    assert "sample-skill" not in state.registry()["skills"]
    assert (existing / "SKILL.md").read_bytes() == original


def test_add_replace_cannot_drop_enabled_targets(managed, tmp_path: Path) -> None:
    state, manager, targets = managed
    project_root = Path(__file__).parents[1]
    source = make_skill(tmp_path / "input")
    pending = state.build_pending_manifest(source)
    manager.apply_register(pending, ["claude", "codex"], sync=True)
    before = state.registry_path.read_bytes()
    claude_file = targets["claude"] / "sample-skill" / "SKILL.md"
    deployed = claude_file.read_bytes()
    (source / "SKILL.md").write_text((source / "SKILL.md").read_text() + "New source.\n")
    arguments = ("--home", state.home, "add", source, "--replace", "--target", "codex")
    for flags in ((), ("--apply",), ("--sync",), ("--sync", "--apply")):
        failed = invoke(project_root, *arguments, *flags)
        assert failed.returncode == 2
        assert "drop targets for sample-skill: claude" in json.loads(failed.stdout)["error"]["message"]
        assert state.registry_path.read_bytes() == before
        assert claude_file.read_bytes() == deployed

    manager.set_enabled("sample-skill", "claude", False, apply=True)
    applied = invoke(project_root, *arguments, "--sync", "--apply")
    assert applied.returncode == 0
    assert not claude_file.exists()
    assert "New source." in (targets["codex"] / "sample-skill" / "SKILL.md").read_text()


def test_cli_upgrade_source_override_and_all_check(tmp_path: Path) -> None:
    project_root = Path(__file__).parents[1]
    state = tmp_path / "state"
    codex = tmp_path / "codex"
    source = make_skill(
        tmp_path / "source",
        body="# One\n",
        extra_frontmatter="metadata:\n  version: 1.0.0\n",
    )
    initialized = invoke(
        project_root,
        "--home",
        state,
        "init",
        "--target",
        f"codex={codex}",
        "--apply",
    )
    assert initialized.returncode == 0, initialized.stderr
    added = invoke(
        project_root,
        "--home",
        state,
        "add",
        source,
        "--target",
        "codex",
        "--apply",
        "--sync",
    )
    assert added.returncode == 0, added.stderr

    replacement = make_skill(
        tmp_path / "replacement",
        body="# Two\n",
        extra_frontmatter="metadata:\n  version: 2.0.0\n",
    )
    dry = invoke(
        project_root,
        "--home",
        state,
        "upgrade",
        "sample-skill",
        "--source",
        replacement,
    )
    assert dry.returncode == 0, dry.stderr
    dry_payload = json.loads(dry.stdout)
    assert dry_payload["status"] == "update-available"
    assert dry_payload["previous_version"] == "1.0.0"
    assert dry_payload["version"] == "2.0.0"
    assert "# One" in (codex / "sample-skill/SKILL.md").read_text()

    applied = invoke(
        project_root,
        "--home",
        state,
        "upgrade",
        "sample-skill",
        "--source",
        replacement,
        "--apply",
    )
    assert applied.returncode == 0, applied.stderr
    assert json.loads(applied.stdout)["transaction"].startswith("upgrade-")
    assert "# Two" in (codex / "sample-skill/SKILL.md").read_text()

    all_check = invoke(project_root, "--home", state, "upgrade", "--all")
    assert all_check.returncode == 0, all_check.stderr
    payload = json.loads(all_check.stdout)
    assert payload["counts"] == {
        "checked": 1,
        "current": 1,
        "redeploy_required": 0,
        "unavailable": 0,
        "update_available": 0,
    }
    refused = invoke(project_root, "--home", state, "upgrade", "--all", "--apply")
    assert refused.returncode == 2
    assert "check-only" in json.loads(refused.stdout)["error"]["message"]

    replacement.rename(replacement.with_name("moved-skill"))
    unavailable = invoke(project_root, "--home", state, "upgrade", "--all")
    assert unavailable.returncode == 0, unavailable.stderr
    summary = json.loads(unavailable.stdout)
    assert summary["counts"]["unavailable"] == 1
    assert "local source directory does not exist" in summary["skills"][0]["error"]


def test_cli_export_preview_checks_the_same_skill_and_destination_as_apply(
    managed, tmp_path: Path
) -> None:
    state, manager, _ = managed
    project_root = Path(__file__).parents[1]
    source = make_skill(tmp_path / "source")
    manager.apply_register(state.build_pending_manifest(source), ["codex"])
    destination = tmp_path / "exported"
    source_args = ("--home", state.home, "export", "sample-skill", destination)

    unknown = invoke(
        project_root, "--home", state.home, "export", "unknown", destination
    )
    assert unknown.returncode == 2
    assert "not registered" in json.loads(unknown.stdout)["error"]["message"]
    preview = invoke(project_root, *source_args)
    assert preview.returncode == 0, preview.stderr
    assert not destination.exists()
    applied = invoke(project_root, *source_args, "--apply")
    assert applied.returncode == 0, applied.stderr
    assert (
        json.loads(preview.stdout)["manifest"] == json.loads(applied.stdout)["manifest"]
    )
    assert (destination / "SKILL.md").read_bytes() == (source / "SKILL.md").read_bytes()

    for flags in ((), ("--apply",)):
        conflict = invoke(project_root, *source_args, *flags)
        assert conflict.returncode == 2
        assert json.loads(conflict.stdout)["error"]["type"] == "ConflictError"


def test_cli_imports_vercel_lock_without_touching_deployment(tmp_path: Path) -> None:
    project_root = Path(__file__).parents[1]
    state = tmp_path / "state"
    codex = tmp_path / "codex"
    claude = tmp_path / "claude"
    opencode = tmp_path / "opencode"
    universal = tmp_path / "universal"
    make_skill(codex)
    initialized = invoke(
        project_root,
        "--home",
        state,
        "init",
        "--target",
        f"codex={codex}",
        "--target",
        f"claude={claude}",
        "--target",
        f"opencode={opencode}",
        "--target",
        f"universal={universal}",
        "--target",
        f"qoder={tmp_path / 'qoder'}",
        "--apply",
    )
    assert initialized.returncode == 0, initialized.stderr
    migrated = invoke(project_root, "--home", state, "migrate", "--apply")
    assert migrated.returncode == 0, migrated.stderr
    before = (codex / "sample-skill/SKILL.md").read_bytes()
    lock_path = tmp_path / "skills-lock.json"
    lock_path.write_text(
        json.dumps(
            {
                "version": 1,
                "skills": {
                    "sample-skill": {
                        "source": "owner/repository",
                        "sourceType": "github",
                        "skillPath": "skills/sample-skill/SKILL.md",
                        "computedHash": "a" * 64,
                    },
                    "not-installed": {
                        "source": "owner/repository",
                        "sourceType": "github",
                        "skillPath": "skills/not-installed/SKILL.md",
                        "computedHash": "b" * 64,
                    },
                    "Bad Skill": {
                        "source": "owner/repository",
                        "sourceType": "github",
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    dry = invoke(
        project_root,
        "--home",
        state,
        "import-lock",
        lock_path,
        "--scope",
        "project",
    )
    assert dry.returncode == 0, dry.stderr
    payload = json.loads(dry.stdout)
    assert payload["counts"]["linked"] == 1
    assert payload["counts"]["not_registered"] == 1
    assert payload["invalid_count"] == 1
    assert (codex / "sample-skill/SKILL.md").read_bytes() == before

    refused = invoke(
        project_root,
        "--home",
        state,
        "import-lock",
        lock_path,
        "--scope",
        "project",
        "--apply",
    )
    assert refused.returncode == 2
    assert "--skip-invalid" in json.loads(refused.stdout)["error"]["message"]

    applied = invoke(
        project_root,
        "--home",
        state,
        "import-lock",
        lock_path,
        "--scope",
        "project",
        "--skip-invalid",
        "--apply",
    )
    assert applied.returncode == 0, applied.stderr
    applied_payload = json.loads(applied.stdout)
    assert applied_payload["transaction"].startswith("import-lock-")
    registry = json.loads((state / "registry.json").read_text())
    origin = registry["skills"]["sample-skill"]["origin"]
    assert origin["type"] == "vercel-skills"
    assert origin["package"] == "skills@1.5.23"
    assert (codex / "sample-skill/SKILL.md").read_bytes() == before

    rolled_back = invoke(
        project_root,
        "--home",
        state,
        "rollback",
        applied_payload["transaction"],
        "--apply",
    )
    assert rolled_back.returncode == 0, rolled_back.stderr
    human = invoke(
        project_root,
        "--home",
        state,
        "import-lock",
        lock_path,
        "--scope",
        "project",
        "--skip-invalid",
        "--apply",
        as_json=False,
    )
    assert human.returncode == 0, human.stderr
    assert "Origins linked: 1" in human.stdout
    assert "Invalid entries: 1" in human.stdout
    assert "Transaction: import-lock-" in human.stdout
    assert "Bad Skill" in human.stderr

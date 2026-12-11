import json
from pathlib import Path

import pytest
from conftest import make_skill
from test_cli import invoke

from skills_papa.adoption import adopt
from skills_papa.errors import ValidationError
from skills_papa.frontmatter import parse_skill_markdown
from skills_papa.invocation import invocation_mode
from skills_papa.manager import Manager
from skills_papa.scopes import enroll, select
from skills_papa.state import State
from skills_papa.util import tree_hash


def test_workbuddy_project_invocation_preserves_native_layout_author_and_other_projects(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    main = State(tmp_path / "main")
    Manager(main).init(apply=True)
    projects = []
    for n in range(7):
        project = tmp_path / f"work-{n}"
        root = project / ".workbuddy/skills"
        package = make_skill(root, "wewrite", body=f"\n\nProject {n}.\n", extra_frontmatter="# original comment\n")
        package.chmod(0o750)
        (package / "empty").mkdir(mode=0o710)
        skill = package / "SKILL.md"
        skill.chmod(0o640)
        enroll(main, project, {"workbuddy": str(root)}, True, "workbuddy", root)
        state = select(main, project, "workbuddy", root)
        adoption = adopt(Manager(state), "wewrite", "workbuddy", apply=True)
        projects.append((project, root, state, skill.read_bytes(), Path(adoption["origin"]["path"])))
    project, root, state, original, source = projects[0]
    baseline = [tree_hash(r / "wewrite") for _, r, *_ in projects]
    skill_file = root / "wewrite/SKILL.md"
    config = tmp_path / "policy.json"

    def change(mode):
        config.write_text(json.dumps({"workbuddy": {"wewrite": mode}}))
        command = invoke(Path(__file__).parents[1], "--home", main.home, "--project", project,
                         "--host", "workbuddy", "--root", root, "invocation", config, "--apply")
        assert command.returncode == 0, command.stdout
        return json.loads(command.stdout)

    manual = change("manual")
    item = manual["changes"][0]
    assert (item["mode_source"], item["before_mode"], item["effective_mode"]) == ("author-frontmatter", "auto", "manual")
    frontmatter, body = parse_skill_markdown(skill_file.read_bytes())
    assert frontmatter["disable-model-invocation"] is True and body == parse_skill_markdown(original)[1]
    assert skill_file.stat().st_mode & 0o777 == 0o640
    assert (skill_file.parent / "empty").stat().st_mode & 0o777 == 0o710
    assert skill_file.parent.stat().st_mode & 0o777 == 0o750 and (source / "SKILL.md").read_bytes() == original
    assert Manager(state).doctor()["ok"] and not Manager(state).plan_sync()["changes"]
    Manager(state).rollback(manual["transaction"], apply=True)
    assert skill_file.read_bytes() == original
    change("manual")
    assert change("auto")["changes"][0]["effective_mode"] == "auto"
    change("manual")
    assert change("inherit")["changes"][0]["effective_mode"] == "auto"
    assert [tree_hash(r / "wewrite") for _, r, *_ in projects] == baseline
    assert all((r / "wewrite/SKILL.md").read_bytes() == data for _, r, _, data, _ in projects)

    for label, flags in (("author-off", "disable: true\n"),
                         ("no-manual", "user-invocable: false\ndisable-model-invocation: true\n")):
        package = make_skill(root, label, extra_frontmatter=flags)
        manager = Manager(state)
        adopt(manager, package.name, "workbuddy", apply=True)
        result = manager._adapt(label, state.registry()["skills"][label], "workbuddy")
        assert invocation_mode(result, "workbuddy") == "disabled"
        with pytest.raises(ValidationError):
            manager.invocation({"workbuddy": {label: "manual"}}, apply=True)
        if label == "author-off":
            with pytest.raises(ValidationError):
                manager.invocation({"workbuddy": {label: "auto"}}, apply=True)

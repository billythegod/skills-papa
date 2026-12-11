import json
from argparse import Namespace

import pytest
from conftest import make_skill

from skills_papa.errors import ValidationError
from skills_papa.publishers import _selected_names, publish_pilot

NAMES = ("sample-alpha", "sample-beta", "sample-gamma")


def test_initial_capture_can_retry_after_failed_transaction(
    managed, monkeypatch, capsys
):
    state, manager, targets = managed
    for host, root in targets.items():
        for name in NAMES:
            source = make_skill(root, name)
            if host == "claude":
                (source / "claude.txt").write_text("Host-specific notes.")
    preview = Namespace(publish=False, apply=False, skills=list(NAMES))
    apply = Namespace(publish=False, apply=True, skills=list(NAMES))
    publish_pilot(state, manager, preview)
    assert set(json.loads(capsys.readouterr().out)) == set(NAMES)
    before = state.registry()

    def fail(*args, **kwargs):
        raise OSError("Interrupted before first deployment")

    with monkeypatch.context() as mock:
        mock.setattr(manager, "_apply_operations", fail)
        with pytest.raises(OSError):
            publish_pilot(state, manager, apply)
    assert state.registry() == before
    assert all(not (state.home / "library" / name).exists() for name in NAMES)

    publish_pilot(state, manager, apply)
    assert manager.doctor()["ok"]
    for name in NAMES:
        assert (state.home / "library" / name / "overlays/claude/claude.txt").is_file()
    capsys.readouterr()
    publish_pilot(state, manager, preview)
    output = capsys.readouterr()
    assert set(json.loads(output.out)) == set(NAMES)
    assert "--publish" in output.err
    with pytest.raises(ValueError, match="use --publish"):
        publish_pilot(state, manager, apply)


def test_publish_discovers_registered_overlay_profiles(managed):
    state, _, _ = managed
    registry = state.registry()
    for name in ("sample-alpha", "sample-zeta"):
        registry["skills"][name] = {
            "origin": {"type": "library-overlay", "path": f"/library/{name}"},
        }
    state.save_registry(registry)
    assert _selected_names(state, Namespace(skills=[])) == ("sample-alpha", "sample-zeta")
    assert _selected_names(state, Namespace(skills=["custom", "custom"])) == ("custom",)
    with pytest.raises(ValidationError, match="invalid skill name"):
        _selected_names(state, Namespace(skills=["../escape"]))

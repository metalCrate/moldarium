"""Regression tests from the integration review of TASK-003."""

import pytest

from agent_sync import detection
from agent_sync.core import AgentSync
from agent_sync.errors import ValidationError
from agent_sync.scanner import FileState


@pytest.fixture
def project(tmp_path):
    with AgentSync.init(tmp_path) as sync:
        (tmp_path / "a.txt").write_text("one")
        sync.register_session("agent", session_id="s")
        sync.detect_changes()
        yield sync


def publish(sync, *paths):
    event = {"type": "implementation_changed", "summary": "edit", "changed_files": list(paths)}
    return sync.publish_event(event, session_id="s").event


def after_scan(monkeypatch, action):
    """Run *action* once, between a detection's scan and its transaction."""
    real, pending = detection.scan, [action]

    def scan(*args, **kwargs):
        result = real(*args, **kwargs)
        if pending:
            pending.pop()()
        return result

    monkeypatch.setattr(detection, "scan", scan)


@pytest.mark.parametrize("path", ["./a.txt", ".\\a.txt", "sub/.//../a.txt", "x//a.txt"])
def test_published_paths_are_normalized(project, path):
    if ".." in path:
        with pytest.raises(ValidationError):
            publish(project, path)
    else:
        assert publish(project, path).changed_files in (["a.txt"], ["x/a.txt"])


@pytest.mark.parametrize("path", ["", ".", "./"])
def test_paths_naming_no_file_are_rejected(project, path):
    with pytest.raises(ValidationError):
        publish(project, path)


def test_claim_made_during_detection_survives(project, monkeypatch):
    file = project.root / "a.txt"
    file.write_text("intermediate")

    def edit_and_publish():
        file.write_text("final")
        publish(project, "a.txt")

    after_scan(monkeypatch, edit_and_publish)
    project.detect_changes()
    # The final content was published, so it must not be reported.
    assert project.detect_changes().event is None


def test_quiet_detections_do_not_conflict(project, monkeypatch):
    calls = []
    real = detection.scan

    def scan(*args, **kwargs):
        calls.append(1)
        result = real(*args, **kwargs)
        if len(calls) == 1:
            with AgentSync.open(project.root) as other:
                other.detect_changes()
        return result

    monkeypatch.setattr(detection, "scan", scan)
    assert project.detect_changes().status == "unchanged"
    assert len(calls) == 2  # one scan each, no retry


def test_names_that_are_only_valid_on_posix(project, monkeypatch):
    # Undecodable bytes, a drive-like prefix and a backslash.
    names = ["bad\udcff.txt", "c:d.txt", "e\\f.txt"]
    real = detection.scan

    def scan(*args, **kwargs):
        result = real(*args, **kwargs)
        result.files.update({n: FileState("sha256:0", 1, 1) for n in names})
        return result

    monkeypatch.setattr(detection, "scan", scan)
    result = project.detect_changes()
    assert result.event.changed_files == ["bad\\udcff.txt", "c:d.txt", "e\\f.txt"]
    assert project.detect_changes().status == "unchanged"

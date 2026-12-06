"""Hook installer and the new CLI surface (TASK-005 acceptance 10 and 12).

The import check runs in a REAL subprocess without PYTHONPATH. To exercise
the success path without installing any package, a session-scoped venv
(under a path WITH SPACES, --without-pip) gets a .pth file pointing at src/;
its python is a real interpreter that imports agent_sync from any directory.
The failure path uses the authoring Python, which has no installed package.
"""

from __future__ import annotations

import json
import os
import shlex
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from agent_sync import cli as cli_module
from agent_sync import installer
from agent_sync.core import AgentSync
from agent_sync.paths import database_path

SRC = Path(__file__).resolve().parents[1] / "src"
ARGS = ["-P", "-m", "agent_sync", "hook"]


@pytest.fixture(scope="session")
def venv_python(tmp_path_factory):
    base = tmp_path_factory.mktemp("venv with spaces")
    env_dir = base / "the venv"
    proc = subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(env_dir)],
        capture_output=True, timeout=300,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    python = env_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    out = subprocess.run(
        [str(python), "-c", "import site; print(site.getsitepackages()[0])"],
        capture_output=True, text=True, timeout=60,
    )
    assert out.returncode == 0, out.stderr
    site_dir = Path(out.stdout.strip())
    # A .pth path entry, not an installed package: the venv python now
    # imports agent_sync without PYTHONPATH, from any directory.
    (site_dir / "agent_sync_dev.pth").write_text(str(SRC) + "\n", encoding="utf-8")
    return python


@pytest.fixture
def venv_cli(venv_python):
    def run(args, cwd, input=None, env=None):
        full = os.environ.copy()
        for var in ("PYTHONPATH", "AGENT_SYNC_SESSION", "AGENT_SYNC_DB"):
            full.pop(var, None)
        full["PYTHONIOENCODING"] = "utf-8"
        if env:
            full.update(env)
        return subprocess.run(
            [str(venv_python), "-m", "agent_sync", *args],
            cwd=str(cwd), input=input, capture_output=True, env=full, timeout=120,
        )

    return run


@pytest.fixture
def proj(tmp_path):
    root = tmp_path / "my project"
    with AgentSync.init(root):
        pass
    return root


def settings_of(root):
    return json.loads(
        (root / ".claude" / "settings.local.json").read_bytes().decode("utf-8-sig")
    )


def our_entries(settings, event):
    out = []
    for group in settings.get("hooks", {}).get(event, []):
        for hook in group.get("hooks", []):
            if hook.get("args") == ARGS:
                out.append((group, hook))
    return out


def rows(root, sql):
    conn = sqlite3.connect(str(database_path(root)))
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def skip_if_installed():
    if installer.check_importable():
        pytest.skip("agent_sync is importable without PYTHONPATH on this Python")


# ---------------------------------------------------------------------------
# The subprocess import check
# ---------------------------------------------------------------------------


class TestImportCheck:
    def test_check_fails_for_uninstalled_python(self):
        skip_if_installed()
        assert installer.check_importable() is False

    def test_cli_install_fails_and_suggests_pip(self, project_root, run_cli):
        skip_if_installed()
        proc = run_cli(["hooks", "install"], project_root)
        assert proc.returncode == 1
        text = proc.stderr.decode("utf-8", "replace")
        assert "pip install" in text
        assert "Traceback" not in text
        assert not (project_root / ".claude" / "settings.local.json").exists()

    def test_check_passes_for_installed_python(self, venv_python):
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        proc = subprocess.run(
            [str(venv_python), "-c",
             "from agent_sync import installer; print(installer.check_importable())"],
            capture_output=True, text=True, env=env, timeout=120,
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == "True"

    def test_check_is_not_satisfied_by_a_project_local_package(self, tmp_path):
        skip_if_installed()
        fake = tmp_path / "agent_sync"
        fake.mkdir()
        (fake / "__init__.py").write_text("", encoding="utf-8")
        env = os.environ.copy()
        env["PYTHONPATH"] = str(SRC)
        proc = subprocess.run(
            [sys.executable, "-P", "-c",
             "from agent_sync import installer; print(installer.check_importable())"],
            cwd=str(tmp_path), capture_output=True, text=True, env=env, timeout=120,
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == "False"


# ---------------------------------------------------------------------------
# Acceptance 10: install, repeat, uninstall — real CLI subprocesses
# ---------------------------------------------------------------------------


class TestInstall:
    def test_install_fresh(self, proj, venv_cli, venv_python):
        proc = venv_cli(["hooks", "install"], proj)
        assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
        settings = settings_of(proj)
        assert set(settings["hooks"]) == set(installer.EVENTS)
        command = str(Path(venv_python).resolve())
        assert " " in command  # the venv path really contains spaces
        for event in installer.EVENTS:
            entries = our_entries(settings, event)
            assert len(entries) == 1, event
            group, hook = entries[0]
            assert group.get("matcher") == installer.MATCHERS.get(event)
            assert hook["command"] == command
            assert hook["args"] == ARGS
            assert hook["timeout"] == installer.TIMEOUTS.get(event, 10)
        # One detection ran, so the first session does not pay for the scan.
        assert rows(proj, "SELECT COUNT(*) FROM baselines")[0][0] == 1
        # Atomic write: no temp files left behind.
        assert [p.name for p in (proj / ".claude").iterdir()] == ["settings.local.json"]

    def test_repeat_changes_nothing(self, proj, venv_cli):
        assert venv_cli(["hooks", "install"], proj).returncode == 0
        path = proj / ".claude" / "settings.local.json"
        before, mtime = path.read_bytes(), path.stat().st_mtime_ns
        assert venv_cli(["hooks", "install"], proj).returncode == 0
        assert path.read_bytes() == before
        assert path.stat().st_mtime_ns == mtime

    def test_foreign_hooks_and_settings_preserved(self, proj, venv_cli):
        foreign = {
            "permissions": {"allow": ["Bash(ls)"]},
            "hooks": {
                "SessionStart": [
                    {"matcher": "startup",
                     "hooks": [{"type": "command", "command": "foreign-start"}]}
                ],
                "PreToolUse": [
                    {"matcher": "Bash",
                     "hooks": [{"type": "command", "command": "foreign-pre"}]}
                ],
                "Stop": [{"hooks": [{"type": "command", "command": "foreign-stop"}]}],
            },
        }
        path = proj / ".claude" / "settings.local.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(foreign, indent=2), encoding="utf-8")
        assert venv_cli(["hooks", "install"], proj).returncode == 0
        settings = settings_of(proj)
        assert settings["permissions"] == foreign["permissions"]
        commands = [
            h["command"]
            for groups in settings["hooks"].values()
            for g in groups
            for h in g["hooks"]
        ]
        for name in ("foreign-start", "foreign-pre", "foreign-stop"):
            assert commands.count(name) == 1
        for event in installer.EVENTS:
            assert len(our_entries(settings, event)) == 1
        # Uninstall keeps every foreign entry.
        assert venv_cli(["hooks", "uninstall"], proj).returncode == 0
        settings = settings_of(proj)
        assert settings["permissions"] == foreign["permissions"]
        commands = [
            h["command"]
            for groups in settings["hooks"].values()
            for g in groups
            for h in g["hooks"]
        ]
        assert sorted(commands) == ["foreign-pre", "foreign-start", "foreign-stop"]
        assert not our_entries(settings, "SessionStart")

    def test_changed_python_path_replaces_old_entries(self, proj, venv_cli, venv_python):
        old = {"hooks": {}}
        for event in installer.EVENTS:
            group = {"hooks": [installer._entry("C:/old/python.exe", event)]}
            if event in installer.MATCHERS:
                group["matcher"] = installer.MATCHERS[event]
            old["hooks"][event] = [group]
        old["hooks"]["Stop"][0]["hooks"].insert(
            0, {"type": "command", "command": "foreign-stop"}
        )
        path = proj / ".claude" / "settings.local.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(old), encoding="utf-8")
        assert venv_cli(["hooks", "install"], proj).returncode == 0
        settings = settings_of(proj)
        command = str(Path(venv_python).resolve())
        for event in installer.EVENTS:
            entries = our_entries(settings, event)
            assert len(entries) == 1, event
            assert entries[0][1]["command"] == command
        stop_commands = [
            h["command"] for g in settings["hooks"]["Stop"] for h in g["hooks"]
        ]
        assert "foreign-stop" in stop_commands

    def test_bom_is_tolerated(self, proj, venv_cli):
        path = proj / ".claude" / "settings.local.json"
        path.parent.mkdir(parents=True)
        path.write_bytes(
            b"\xef\xbb\xbf" + json.dumps({"env": {"FOO": "bar"}}).encode("utf-8")
        )
        assert venv_cli(["hooks", "install"], proj).returncode == 0
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf")
        assert settings_of(proj)["env"] == {"FOO": "bar"}

    def test_invalid_file_is_left_untouched(self, proj, venv_cli):
        path = proj / ".claude" / "settings.local.json"
        path.parent.mkdir(parents=True)
        bad = b"{this is not valid JSON"
        path.write_bytes(bad)
        proc = venv_cli(["hooks", "install"], proj)
        assert proc.returncode == 1
        assert "JSON" in proc.stderr.decode("utf-8", "replace")
        assert path.read_bytes() == bad
        proc = venv_cli(["hooks", "uninstall"], proj)
        assert proc.returncode == 1
        assert path.read_bytes() == bad

    def test_uninstall_removes_empty_containers(self, proj, venv_cli):
        assert venv_cli(["hooks", "install"], proj).returncode == 0
        assert venv_cli(["hooks", "uninstall"], proj).returncode == 0
        assert settings_of(proj) == {}
        path = proj / ".claude" / "settings.local.json"
        before = path.read_bytes()
        assert venv_cli(["hooks", "uninstall"], proj).returncode == 0
        assert path.read_bytes() == before

    def test_uninstall_without_file(self, proj, venv_cli):
        proc = venv_cli(["hooks", "uninstall"], proj)
        assert proc.returncode == 0
        assert not (proj / ".claude" / "settings.local.json").exists()

    def test_install_outside_project_exit_3(self, tmp_path, venv_cli):
        bare = tmp_path / "bare"
        (bare / ".git").mkdir(parents=True)
        assert venv_cli(["hooks", "install"], bare).returncode == 3

    def test_installed_hook_command_runs_without_shell(self, proj, venv_cli):
        assert venv_cli(["hooks", "install"], proj).returncode == 0
        hook = our_entries(settings_of(proj), "SessionStart")[0][1]
        event = {"session_id": "installed", "cwd": str(proj),
                 "hook_event_name": "SessionStart", "source": "startup"}
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        proc = subprocess.run(
            [hook["command"], *hook["args"]],
            input=json.dumps(event).encode("utf-8"), cwd=str(proj),
            capture_output=True, env=env, timeout=120,
        )
        assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
        data = json.loads(proc.stdout.decode("utf-8"))
        assert "AgentSync: project revision 0" in data["hookSpecificOutput"]["additionalContext"]
        assert rows(proj, "SELECT COUNT(*) FROM sessions")[0][0] == 1

    def test_detection_failure_is_a_warning_not_a_failed_install(self, proj, venv_cli):
        (proj / ".git").mkdir()
        (proj / ".git" / "HEAD").write_text("garbage", encoding="utf-8")
        proc = venv_cli(["hooks", "install"], proj)
        assert proc.returncode == 0
        assert b"warning" in proc.stderr
        assert (proj / ".claude" / "settings.local.json").is_file()


# ---------------------------------------------------------------------------
# Merge/uninstall unit edges (in-process; the check is monkeypatched)
# ---------------------------------------------------------------------------


class TestMergeUnits:
    def test_merge_replaces_in_place_preserving_foreign_order(self):
        settings = {"hooks": {"Stop": [{"hooks": [
            {"type": "command", "command": "f1"},
            installer._entry("old-python", "Stop"),
            {"type": "command", "command": "f2"},
        ]}]}}
        merged = installer._merge(settings, "new-python")
        hooks = merged["hooks"]["Stop"][0]["hooks"]
        assert [h["command"] for h in hooks] == ["f1", "new-python", "f2"]
        assert settings["hooks"]["Stop"][0]["hooks"][1]["command"] == "old-python"

    def test_merge_rejects_wrong_shapes(self):
        with pytest.raises(Exception):
            installer._merge({"hooks": []}, "py")
        with pytest.raises(Exception):
            installer._merge({"hooks": {"Stop": {}}}, "py")

    def test_remove_ours_keeps_unknown_shapes(self):
        settings = {"hooks": {"Stop": ["not-a-dict", {"hooks": "not-a-list"}]}}
        assert installer._remove_ours(settings) == settings

    def test_install_in_process(self, proj, monkeypatch):
        monkeypatch.setattr(installer, "check_importable", lambda: True)
        result = installer.install(proj)
        assert result["detection"] == "baseline_created"
        assert result["detection_error"] is None
        settings = settings_of(proj)
        assert our_entries(settings, "SessionStart")[0][1]["command"] == str(
            Path(sys.executable).resolve()
        )


# ---------------------------------------------------------------------------
# Acceptance 12 and the new CLI: publish flags, guide, allow_abbrev=False
# ---------------------------------------------------------------------------


@pytest.fixture
def cli(project_root, run_cli):
    def call(*args, input=None, env=None):
        return run_cli(list(args), project_root, input=input, env=env)

    return call


class TestPublishFlags:
    def test_flags_publish_with_files_details_system(self, project_root, cli):
        cli("session", "start", "--agent", "a", "--id", "s1", "--json")
        (project_root / "sub").mkdir()
        (project_root / "a.txt").write_text("one", encoding="utf-8")
        (project_root / "sub" / "b.txt").write_text("two", encoding="utf-8")
        proc = cli(
            "publish", "--type", "implementation_changed", "--summary", "done",
            "--details", "the details", "--system", "uploader",
            "--file", "a.txt", "--file", str(project_root / "sub" / "b.txt"),
            "--session", "s1", "--json",
        )
        data = json.loads(proc.stdout.decode("utf-8"))
        assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
        event = data["event"]
        assert event["summary"] == "done"
        assert event["details"] == "the details"
        assert event["system"] == "uploader"
        assert event["changed_files"] == ["a.txt", "sub/b.txt"]
        assert event["author"]["session_id"] == "s1"

    def test_flags_settle_tracked_edits(self, project_root, cli):
        from agent_sync.detection import worktree_key

        cli("session", "start", "--agent", "a", "--id", "s1", "--json")
        (project_root / "a.txt").write_text("one", encoding="utf-8")
        with AgentSync.open(project_root) as sync:
            sync.track_edit(
                "s1", worktree=worktree_key(project_root), path="a.txt",
                display_path="a.txt", digest="sha256:whatever",
            )
        proc = cli("publish", "--type", "implementation_changed", "--summary", "done",
                   "--file", "a.txt", "--session", "s1", "--json")
        assert proc.returncode == 0
        assert rows(project_root, "SELECT COUNT(*) FROM edits")[0][0] == 0

    def test_flag_errors(self, project_root, cli, tmp_path):
        cli("session", "start", "--agent", "a", "--id", "s1", "--json")
        outside = tmp_path / "outside.txt"
        outside.write_text("x", encoding="utf-8")
        assert cli("publish", "--type", "finding_reported", "--summary", "s",
                   "--file", str(outside), "--session", "s1").returncode == 1
        assert cli("publish", "-", "--type", "finding_reported",
                   "--summary", "s", input=b"{}").returncode == 2
        assert cli("publish", "--type", "finding_reported").returncode == 2
        assert cli("publish", "--summary", "s").returncode == 2
        assert cli("publish").returncode == 2
        assert cli("publish", "--type", "knowledge_updated",
                   "--summary", "s").returncode == 1  # reserved (D19)

    def test_flags_as_user(self, project_root, cli):
        proc = cli("publish", "--type", "finding_reported", "--summary", "user note",
                   "--as-user", "--json")
        data = json.loads(proc.stdout.decode("utf-8"))
        assert data["event"]["author"]["kind"] == "user"


class TestGuideAndAbbrev:
    def test_guide_prints_and_every_command_parses(self, project_root, run_cli):
        proc = run_cli(["guide"], project_root)
        assert proc.returncode == 0
        text = proc.stdout.decode("utf-8")
        commands = [
            line.strip() for line in text.splitlines()
            if line.strip().startswith("agent-sync ")
        ]
        assert len(commands) >= 25
        parser = cli_module._build_parser()
        for command in commands:
            args = shlex.split(command)[1:]
            parser.parse_args(args)  # must not raise SystemExit

    def test_guide_works_without_project(self, tmp_path, run_cli):
        bare = tmp_path / "bare"
        (bare / ".git").mkdir(parents=True)
        assert run_cli(["guide"], bare).returncode == 0

    def test_abbreviations_are_rejected(self, project_root, cli):
        # --as must not stand in for the required --as-user (D10 guard).
        assert cli("knowledge", "accept", "x", "--expected-revision", "0",
                   "--as").returncode == 2
        assert cli("knowledge", "import", "x.json", "--as").returncode == 2
        assert cli("publish", "--as").returncode == 2
        assert cli("status", "--js").returncode == 2
        # The full flag still works (domain error, not usage error).
        assert cli("knowledge", "accept", "x", "--expected-revision", "0",
                   "--as-user").returncode == 1

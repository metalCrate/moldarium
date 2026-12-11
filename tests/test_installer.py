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
import shutil
import sqlite3
import subprocess
import sys
import time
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
        assert "python -m pip install -e ." in text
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


class TestAntigravityHooksInstaller:
    """TASK-035 Phase 3: .agents/hooks.json install/uninstall preserving other hooks."""

    def test_install_preserves_other_hooks_and_uninstall_cleans_up(
        self, project_root, cli
    ):
        hooks_file = project_root / ".agents" / "hooks.json"
        hooks_file.parent.mkdir(parents=True, exist_ok=True)
        custom = {
            "lint-checker": {
                "PostToolUse": [
                    {
                        "matcher": "run_command",
                        "hooks": [{"type": "command", "command": "echo ok"}],
                    }
                ]
            }
        }
        hooks_file.write_text(json.dumps(custom), encoding="utf-8")

        proc = cli("hooks", "install", "--client", "agy")
        assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
        merged = json.loads(hooks_file.read_text(encoding="utf-8"))
        assert merged["lint-checker"] == custom["lint-checker"]
        spec = merged["agent-sync"]
        assert set(spec) == {
            "SessionStart", "PreInvocation", "PreToolUse", "PostToolUse", "Stop"
        }
        assert spec["PostToolUse"][0]["matcher"] == "write_file|edit_file"

        # Uninstall preserves lint-checker
        proc = cli("hooks", "uninstall", "--client", "agy")
        assert proc.returncode == 0
        after = json.loads(hooks_file.read_text(encoding="utf-8"))
        assert after == custom

        # When agent-sync is the only hook, uninstall removes the empty hooks.json
        hooks_file.unlink()
        assert cli("hooks", "install", "--client", "agy").returncode == 0
        assert hooks_file.is_file()
        assert cli("hooks", "uninstall", "--client", "agy").returncode == 0
        assert not hooks_file.exists()


# ---------------------------------------------------------------------------
# TASK-037: cached startup auto-setup
# ---------------------------------------------------------------------------


def cache_of(root):
    return database_path(root).parent / "setup_cache.json"


def cache_entry_of(root):
    """This project's entry in the shared, worktree-keyed cache (TASK-051)."""
    data = json.loads(cache_of(root).read_text(encoding="utf-8"))
    return data["projects"][installer._setup_cache_key(root)]


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    """A fake home with spaces; auto-setup is explicitly enabled so the
    pytest guard is overridden, and no test touches the real ~/.gemini."""
    home = tmp_path / "home dir"
    home.mkdir()
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("AGENT_SYNC_DB", raising=False)
    monkeypatch.delenv("AGENT_SYNC_NO_AUTO_SETUP", raising=False)
    monkeypatch.setenv("AGENT_SYNC_AUTO_SETUP", "1")
    return home


@pytest.fixture
def setup_proj(proj, fake_home, monkeypatch):
    monkeypatch.setattr(installer, "check_importable", lambda: True)
    return proj


class TestStartupSetup:
    def test_disabled_under_pytest_without_override(self, proj, monkeypatch):
        monkeypatch.delenv("AGENT_SYNC_AUTO_SETUP", raising=False)
        monkeypatch.delenv("AGENT_SYNC_NO_AUTO_SETUP", raising=False)
        # PYTEST_CURRENT_TEST is set by pytest itself while this runs.
        assert "PYTEST_CURRENT_TEST" in os.environ
        result = installer.ensure_startup_setup(proj)
        assert result["status"] == "disabled"
        assert not (proj / ".claude" / "settings.local.json").exists()
        assert not (proj / ".agents" / "hooks.json").exists()
        assert not cache_of(proj).exists()

    def test_no_auto_setup_env_disables(self, proj, monkeypatch):
        monkeypatch.delenv("AGENT_SYNC_AUTO_SETUP", raising=False)
        monkeypatch.setenv("AGENT_SYNC_NO_AUTO_SETUP", "1")
        assert installer.ensure_startup_setup(proj)["status"] == "disabled"
        assert not cache_of(proj).exists()

    def test_auto_setup_env_overrides_opt_out(self, setup_proj, monkeypatch):
        monkeypatch.setenv("AGENT_SYNC_NO_AUTO_SETUP", "1")
        assert installer.ensure_startup_setup(setup_proj)["status"] == "setup"

    def test_fresh_setup_installs_both_hook_configs(self, setup_proj):
        root = setup_proj.resolve()
        result = installer.ensure_startup_setup(setup_proj)
        assert result["status"] == "setup"
        assert result["warnings"] == []
        settings = settings_of(root)
        for event in installer.EVENTS:
            assert len(our_entries(settings, event)) == 1
        agy = json.loads(
            (root / ".agents" / "hooks.json").read_text(encoding="utf-8")
        )
        assert set(agy["agent-sync"]) == {
            "SessionStart", "PreInvocation", "PreToolUse", "PostToolUse", "Stop"
        }
        assert sorted(result["changed"]) == sorted([
            str(installer.settings_path(root)), str(installer.agy_hooks_path(root))
        ])
        # No detection scan ran during routine startup.
        assert rows(root, "SELECT COUNT(*) FROM baselines")[0][0] == 0
        cache = cache_of(root)
        assert cache.is_file()
        data = json.loads(cache.read_text(encoding="utf-8"))
        assert data["format"] == installer._SETUP_CACHE_FORMAT
        entry = cache_entry_of(root)
        assert entry["version"] == installer.__version__
        assert entry["python"] == os.path.abspath(sys.executable)
        assert set(entry["files"]) == {
            str(installer.settings_path(root)), str(installer.agy_hooks_path(root))
        }
        assert all(isinstance(v, int) for v in entry["files"].values())

    def test_cache_hit_is_fast_and_inert(self, setup_proj, monkeypatch):
        assert installer.ensure_startup_setup(setup_proj)["status"] == "setup"
        paths = [
            installer.settings_path(setup_proj),
            installer.agy_hooks_path(setup_proj),
            cache_of(setup_proj),
        ]
        before = {p: p.stat().st_mtime_ns for p in paths}

        def forbidden():
            raise AssertionError("check_importable must not run on a cache hit")

        monkeypatch.setattr(installer, "check_importable", forbidden)
        installer.ensure_startup_setup(setup_proj)  # warm filesystem caches
        start = time.perf_counter()
        result = installer.ensure_startup_setup(setup_proj)
        elapsed = time.perf_counter() - start
        assert result["status"] == "cache_hit"
        assert result["changed"] == []
        assert elapsed < 0.005, f"cache hit took {elapsed * 1000:.2f} ms"
        for path, mtime in before.items():
            assert path.stat().st_mtime_ns == mtime

    def test_deleted_hook_file_is_reinstalled(self, setup_proj):
        installer.ensure_startup_setup(setup_proj)
        (setup_proj / ".agents" / "hooks.json").unlink()
        result = installer.ensure_startup_setup(setup_proj)
        assert result["status"] == "setup"
        assert (setup_proj / ".agents" / "hooks.json").is_file()
        assert installer.ensure_startup_setup(setup_proj)["status"] == "cache_hit"

    def test_mtime_change_rechecks_without_rewriting(self, setup_proj):
        installer.ensure_startup_setup(setup_proj)
        path = installer.settings_path(setup_proj)
        raw = path.read_bytes()
        os.utime(path, ns=(1_000_000_000, 1_000_000_000))
        result = installer.ensure_startup_setup(setup_proj)
        assert result["status"] == "setup"
        assert path.read_bytes() == raw  # idempotent merge writes nothing
        assert str(path) not in result["changed"]
        assert cache_entry_of(setup_proj)["files"][str(path)] == 1_000_000_000

    def test_changed_python_replaces_entries(self, setup_proj, monkeypatch, tmp_path):
        installer.ensure_startup_setup(setup_proj)
        fake = str(tmp_path / "other python.exe")
        monkeypatch.setattr(sys, "executable", fake)
        result = installer.ensure_startup_setup(setup_proj)
        assert result["status"] == "setup"
        command = os.path.abspath(fake)
        settings = settings_of(setup_proj)
        for event in installer.EVENTS:
            assert our_entries(settings, event)[0][1]["command"] == command
        agy = json.loads(
            (setup_proj / ".agents" / "hooks.json").read_text(encoding="utf-8")
        )
        assert command in agy["agent-sync"]["SessionStart"][0]["command"]
        assert cache_entry_of(setup_proj)["python"] == command

    def test_version_change_invalidates_cache(self, setup_proj):
        installer.ensure_startup_setup(setup_proj)
        cache = cache_of(setup_proj)
        data = json.loads(cache.read_text(encoding="utf-8"))
        data["projects"][installer._setup_cache_key(setup_proj)]["version"] = (
            "0.0.0-other"
        )
        cache.write_text(json.dumps(data), encoding="utf-8")
        assert installer.ensure_startup_setup(setup_proj)["status"] == "setup"

    def test_gemini_config_installed_and_tracked(self, setup_proj, fake_home):
        (fake_home / ".gemini").mkdir()
        result = installer.ensure_startup_setup(setup_proj)
        assert result["status"] == "setup"
        path = fake_home / ".gemini" / "config" / "mcp_config.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        entry = doc["mcpServers"]["agent-sync"]
        assert entry["command"] == os.path.abspath(sys.executable)
        assert entry["args"] == ["-P", "-m", "agent_sync", "mcp"]
        assert "env" not in entry
        assert str(path) in result["changed"]
        assert str(path) in cache_entry_of(setup_proj)["files"]
        assert installer.ensure_startup_setup(setup_proj)["status"] == "cache_hit"
        # Removing ~/.gemini drops the config from the tracked set.
        shutil.rmtree(fake_home / ".gemini")
        result = installer.ensure_startup_setup(setup_proj)
        assert result["status"] == "setup"
        assert str(path) not in cache_entry_of(setup_proj)["files"]

    def test_no_gemini_dir_means_no_gemini_write(self, setup_proj, fake_home):
        result = installer.ensure_startup_setup(setup_proj)
        assert result["status"] == "setup"
        assert not (fake_home / ".gemini").exists()
        assert len(cache_entry_of(setup_proj)["files"]) == 2

    def test_unimportable_mcp_helper_degrades_gracefully(
        self, setup_proj, fake_home, monkeypatch
    ):
        # Simulate TASK-036 not merged: the module cannot be imported. Both
        # the sys.modules entry and the parent attribute must go, or an
        # earlier test's import would satisfy `from . import mcp_server`.
        import agent_sync

        (fake_home / ".gemini").mkdir()
        monkeypatch.delattr(agent_sync, "mcp_server", raising=False)
        monkeypatch.setitem(sys.modules, "agent_sync.mcp_server", None)
        result = installer.ensure_startup_setup(setup_proj)
        assert result["status"] == "failed"  # retried on a later startup
        assert result["warnings"] == []  # not actionable: no warning
        assert installer.settings_path(setup_proj).is_file()
        assert installer.agy_hooks_path(setup_proj).is_file()
        assert not cache_of(setup_proj).exists()
        assert not (fake_home / ".gemini" / "config" / "mcp_config.json").exists()

    def test_missing_install_attribute_degrades_gracefully(
        self, setup_proj, fake_home, monkeypatch
    ):
        from agent_sync import mcp_server

        (fake_home / ".gemini").mkdir()
        monkeypatch.delattr(mcp_server, "install_agy_config")
        result = installer.ensure_startup_setup(setup_proj)
        assert result["status"] == "failed"
        assert result["warnings"] == []
        assert installer.settings_path(setup_proj).is_file()
        assert not cache_of(setup_proj).exists()

    def test_malformed_settings_warns_and_other_file_still_installs(
        self, setup_proj, capsys
    ):
        path = installer.settings_path(setup_proj)
        path.parent.mkdir(parents=True)
        bad = b"{this is not valid JSON"
        path.write_bytes(bad)
        result = installer.ensure_startup_setup(setup_proj)
        assert result["status"] == "failed"
        assert path.read_bytes() == bad
        assert installer.agy_hooks_path(setup_proj).is_file()
        assert not cache_of(setup_proj).exists()  # retried next startup
        captured = capsys.readouterr()
        assert "settings.local.json" in captured.err
        assert "JSON" in captured.err
        assert captured.out == ""  # stdout purity
        path.write_text("{}", encoding="utf-8")
        assert installer.ensure_startup_setup(setup_proj)["status"] == "setup"

    def test_malformed_gemini_config_warns_and_is_untouched(
        self, setup_proj, fake_home, capsys
    ):
        config = fake_home / ".gemini" / "config"
        config.mkdir(parents=True)
        path = config / "mcp_config.json"
        bad = b"{this is not valid JSON"
        path.write_bytes(bad)
        result = installer.ensure_startup_setup(setup_proj)
        assert result["status"] == "failed"
        assert path.read_bytes() == bad
        assert installer.settings_path(setup_proj).is_file()
        assert not cache_of(setup_proj).exists()
        assert "mcp_config.json" in capsys.readouterr().err

    def test_unwritable_cache_warns_but_hooks_stay_installed(
        self, setup_proj, capsys
    ):
        cache = cache_of(setup_proj)
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.mkdir()  # a directory where the cache file must go: replace fails
        result = installer.ensure_startup_setup(setup_proj)
        assert result["status"] == "failed"
        assert installer.settings_path(setup_proj).is_file()
        assert installer.agy_hooks_path(setup_proj).is_file()
        assert "setup_cache.json" in capsys.readouterr().err
        assert not list(cache.parent.glob(".settings-*.tmp"))

    def test_not_importable_skips_with_actionable_warning(
        self, proj, fake_home, monkeypatch, capsys
    ):
        monkeypatch.setattr(installer, "check_importable", lambda: False)
        result = installer.ensure_startup_setup(proj)
        assert result["status"] == "skipped"
        assert not (proj / ".claude" / "settings.local.json").exists()
        assert not (proj / ".agents" / "hooks.json").exists()
        assert not cache_of(proj).exists()
        assert "python -m pip install -e ." in capsys.readouterr().err

    def test_missing_root_is_silent(self, tmp_path, fake_home):
        result = installer.ensure_startup_setup(tmp_path / "does not exist")
        assert result["status"] == "skipped"
        assert result["warnings"] == []

    def test_agent_sync_db_override_places_cache_beside_db(
        self, proj, fake_home, monkeypatch, tmp_path
    ):
        db = tmp_path / "elsewhere" / "state.db"
        monkeypatch.setenv("AGENT_SYNC_DB", str(db))
        monkeypatch.setattr(installer, "check_importable", lambda: True)
        result = installer.ensure_startup_setup(proj)
        assert result["status"] == "setup"
        assert result["cache"] == str(db.parent / "setup_cache.json")
        assert (db.parent / "setup_cache.json").is_file()

    @pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
    def test_worktree_cache_matches_database_path(
        self, tmp_path, fake_home, monkeypatch
    ):
        main = tmp_path / "main repo"
        main.mkdir()
        for args in (
            ["init", "-q"],
            ["config", "user.email", "tester@example.com"],
            ["config", "user.name", "Tester"],
        ):
            subprocess.run(["git", *args], cwd=main, check=True, capture_output=True)
        (main / "a.txt").write_text("a", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=main, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-qm", "init"], cwd=main, check=True, capture_output=True
        )
        wt = tmp_path / "work tree"
        subprocess.run(
            ["git", "worktree", "add", "-q", str(wt), "-b", "wt"],
            cwd=main, check=True, capture_output=True,
        )
        with AgentSync.init(wt):
            pass
        monkeypatch.setattr(installer, "check_importable", lambda: True)
        result = installer.ensure_startup_setup(wt)
        assert result["status"] == "setup"
        # D2: the worktree shares the main repo's database, and the cache
        # sits beside it, exactly where database_path() says.
        assert database_path(wt).parent == main / ".agent-sync" / "runtime"
        assert result["cache"] == str(database_path(wt).parent / "setup_cache.json")
        assert Path(result["cache"]).is_file()
        assert (wt / ".agents" / "hooks.json").is_file()
        # TASK-051: a second worktree sharing the cache must not overwrite
        # the first worktree's entry; both stay warm cache hits.
        wt2 = tmp_path / "second work tree"
        subprocess.run(
            ["git", "worktree", "add", "-q", str(wt2), "-b", "wt2"],
            cwd=main, check=True, capture_output=True,
        )
        with AgentSync.init(wt2):
            pass
        assert installer.ensure_startup_setup(wt2)["status"] == "setup"
        data = json.loads(Path(result["cache"]).read_text(encoding="utf-8"))
        assert set(data["projects"]) == {
            installer._setup_cache_key(wt), installer._setup_cache_key(wt2)
        }
        assert installer.ensure_startup_setup(wt)["status"] == "cache_hit"
        assert installer.ensure_startup_setup(wt2)["status"] == "cache_hit"

    def test_two_roots_sharing_one_cache_keep_both_entries(
        self, tmp_path, fake_home, monkeypatch
    ):
        # The same layout as two linked worktrees, without needing git: both
        # roots resolve to one database (AGENT_SYNC_DB), hence one cache file.
        monkeypatch.setenv("AGENT_SYNC_DB", str(tmp_path / "shared" / "state.db"))
        monkeypatch.setattr(installer, "check_importable", lambda: True)
        roots = []
        for name in ("worktree a", "worktree b"):
            root = tmp_path / name
            with AgentSync.init(root):
                pass
            roots.append(root)
            assert installer.ensure_startup_setup(root)["status"] == "setup"
        cache = database_path(roots[0]).parent / "setup_cache.json"
        data = json.loads(cache.read_text(encoding="utf-8"))
        assert data["format"] == installer._SETUP_CACHE_FORMAT
        assert set(data["projects"]) == {
            installer._setup_cache_key(root) for root in roots
        }
        for root in roots:
            assert set(cache_entry_of(root)["files"]) == {
                str(installer.settings_path(root)),
                str(installer.agy_hooks_path(root)),
            }
        # Neither entry was clobbered: both are warm.
        for root in roots:
            assert installer.ensure_startup_setup(root)["status"] == "cache_hit"

    def test_legacy_unkeyed_cache_is_a_miss_and_is_upgraded(self, setup_proj):
        old = {
            "format": 1, "version": installer.__version__,
            "python": os.path.abspath(sys.executable), "files": {},
        }
        cache = cache_of(setup_proj)
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(old), encoding="utf-8")
        assert installer.ensure_startup_setup(setup_proj)["status"] == "setup"
        data = json.loads(cache.read_text(encoding="utf-8"))
        assert data["format"] == installer._SETUP_CACHE_FORMAT
        assert set(data["projects"]) == {installer._setup_cache_key(setup_proj)}
        assert installer.ensure_startup_setup(setup_proj)["status"] == "cache_hit"

    def test_malformed_cache_is_a_miss_and_is_replaced(self, setup_proj):
        cache = cache_of(setup_proj)
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text("{not json", encoding="utf-8")
        assert installer.ensure_startup_setup(setup_proj)["status"] == "setup"
        assert installer.ensure_startup_setup(setup_proj)["status"] == "cache_hit"

    def test_long_wait_survives_startup_miss(self, setup_proj, fake_home):
        from agent_sync import mcp_server

        (fake_home / ".gemini").mkdir()
        mcp_server.install_agy_config(long_wait=True)
        assert installer.ensure_startup_setup(setup_proj)["status"] == "setup"
        # Any tracked-file edit forces the next startup to miss (M1's trigger).
        path = installer.settings_path(setup_proj)
        os.utime(path, ns=(1_000_000_000, 1_000_000_000))
        result = installer.ensure_startup_setup(setup_proj)
        assert result["status"] == "setup"
        config = fake_home / ".gemini" / "config" / "mcp_config.json"
        entry = json.loads(config.read_text(encoding="utf-8"))["mcpServers"]["agent-sync"]
        assert entry["env"] == {
            mcp_server.WAIT_LIMIT_ENV: str(mcp_server.LONG_MAX_WAIT)
        }
        # The preserved opt-in is cached: the next startup is a hit.
        assert installer.ensure_startup_setup(setup_proj)["status"] == "cache_hit"

    def test_startup_without_opt_in_stays_capless(self, setup_proj, fake_home):
        from agent_sync import mcp_server

        (fake_home / ".gemini").mkdir()
        mcp_server.install_agy_config()  # no env
        installer.ensure_startup_setup(setup_proj)
        os.utime(installer.settings_path(setup_proj), ns=(1_000_000_000, 1_000_000_000))
        assert installer.ensure_startup_setup(setup_proj)["status"] == "setup"
        config = fake_home / ".gemini" / "config" / "mcp_config.json"
        entry = json.loads(config.read_text(encoding="utf-8"))["mcpServers"]["agent-sync"]
        assert "env" not in entry

    def test_wait_cap_detection_shapes(self, setup_proj, fake_home):
        from agent_sync import mcp_server

        config = fake_home / ".gemini" / "config" / "mcp_config.json"
        config.parent.mkdir(parents=True)
        env = mcp_server.WAIT_LIMIT_ENV
        cases = [
            ({}, False),
            ({"mcpServers": {}}, False),
            ({"mcpServers": {"agent-sync": {"command": "x"}}}, False),
            ({"mcpServers": {"agent-sync": {"env": {}}}}, False),
            ({"mcpServers": {"agent-sync": {"env": {"OTHER": "1"}}}}, False),
            ({"mcpServers": {"agent-sync": {"env": {env: "3540"}}}}, True),
            ({"mcpServers": {"agent-sync": {"env": {env: "1800"}}}}, True),
            ({"mcpServers": {"agent-sync": "not-a-dict"}}, False),
            ({"mcpServers": {"agent-sync": {"env": "not-a-dict"}}}, False),
        ]
        for doc, expected in cases:
            config.write_text(json.dumps(doc), encoding="utf-8")
            assert installer._agy_long_wait_opted_in(mcp_server) is expected

    @pytest.mark.parametrize("client", installer.HOOK_CLIENTS)
    def test_hooks_uninstall_sticks_until_install(self, setup_proj, client):
        paths = {
            "claude": installer.settings_path(setup_proj.resolve()),
            "agy": installer.agy_hooks_path(setup_proj.resolve()),
        }

        def installed(name):
            path = paths[name]
            return path.exists() and "agent_sync" in path.read_text(encoding="utf-8")

        other = next(c for c in installer.HOOK_CLIENTS if c != client)
        installer.ensure_startup_setup(setup_proj)
        assert installed(client) and installed(other)
        installer.uninstall(setup_proj, client=client)
        installer.uninstall(setup_proj, client=client)  # repeating is fine
        assert installer.ensure_startup_setup(setup_proj)["status"] == "setup"
        assert installer.ensure_startup_setup(setup_proj)["status"] == "cache_hit"
        assert not installed(client) and installed(other)
        # The other client's hooks are still repaired.
        paths[other].unlink()
        installer.ensure_startup_setup(setup_proj)
        assert not installed(client) and installed(other)
        # An explicit install clears the choice, so startup repairs again.
        installer.install(setup_proj, client=client)
        assert not installer._hooks_opt_out_path(setup_proj).exists()
        paths[client].unlink()
        installer.ensure_startup_setup(setup_proj)
        assert installed(client)

    def test_hooks_uninstall_before_any_setup_sticks(self, setup_proj):
        for client in installer.HOOK_CLIENTS:
            installer.uninstall(setup_proj, client=client)
        assert installer.ensure_startup_setup(setup_proj)["status"] == "setup"
        assert installer.ensure_startup_setup(setup_proj)["status"] == "cache_hit"
        assert not (setup_proj / ".claude").exists()
        assert not (setup_proj / ".agents").exists()

    def test_unreadable_opt_out_warns_and_installs_nothing(self, setup_proj, capsys):
        path = installer._hooks_opt_out_path(setup_proj)
        path.write_text("{broken", encoding="utf-8")
        assert installer.ensure_startup_setup(setup_proj)["status"] == "failed"
        out, err = capsys.readouterr()
        assert out == "" and path.name in err
        assert not (setup_proj / ".claude").exists()


class TestStartupCliWiring:
    """Real CLI subprocesses on the importable venv python (TASK-037)."""

    @pytest.fixture
    def cli_home(self, tmp_path):
        home = tmp_path / "cli home"
        home.mkdir()
        return home

    @pytest.fixture
    def auto_env(self, cli_home):
        return {
            "AGENT_SYNC_AUTO_SETUP": "1",
            "USERPROFILE": str(cli_home),
            "HOME": str(cli_home),
        }

    def test_status_json_stays_pure_and_installs(self, proj, venv_cli, auto_env):
        proc = venv_cli(["status", "--json"], proj, env=auto_env)
        assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
        data = json.loads(proc.stdout.decode("utf-8"))
        assert "revision" in data
        assert proc.stderr == b""
        assert (proj / ".claude" / "settings.local.json").is_file()
        assert (proj / ".agents" / "hooks.json").is_file()
        assert cache_of(proj).is_file()
        again = venv_cli(["status", "--json"], proj, env=auto_env)
        assert again.returncode == 0
        json.loads(again.stdout.decode("utf-8"))
        assert again.stderr == b""

    def test_init_wires_auto_setup(self, tmp_path, venv_cli, auto_env):
        target = tmp_path / "fresh project"
        proc = venv_cli(["init", "--root", str(target)], tmp_path, env=auto_env)
        assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
        assert (target / ".claude" / "settings.local.json").is_file()
        assert (target / ".agents" / "hooks.json").is_file()
        assert (target / ".agent-sync" / "runtime" / "setup_cache.json").is_file()

    def test_no_auto_setup_env_leaves_project_untouched(
        self, proj, venv_cli, cli_home
    ):
        env = {
            "AGENT_SYNC_NO_AUTO_SETUP": "1",
            "USERPROFILE": str(cli_home),
            "HOME": str(cli_home),
        }
        proc = venv_cli(["status", "--json"], proj, env=env)
        assert proc.returncode == 0
        json.loads(proc.stdout.decode("utf-8"))
        assert not (proj / ".claude").exists()
        assert not (proj / ".agents").exists()
        assert not cache_of(proj).exists()

    def test_hub_wires_auto_setup_only_with_a_root(
        self, proj, venv_cli, tmp_path, auto_env
    ):
        proc = venv_cli(["hub", "--json"], proj, env=auto_env)
        assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
        json.loads(proc.stdout.decode("utf-8"))
        assert (proj / ".agents" / "hooks.json").is_file()
        bare = tmp_path / "bare"
        (bare / ".git").mkdir(parents=True)
        # No root around cwd: auto-setup is skipped. The default hub still
        # fails with its own exit 3 (existing behavior), and --project shows
        # the bare directory as a per-project error without installing anything.
        proc = venv_cli(["hub", "--json"], bare, env=auto_env)
        assert proc.returncode == 3
        assert not (bare / ".claude").exists()
        assert not (bare / ".agent-sync").exists()
        proc = venv_cli(["hub", "--json", "--project", str(bare)], bare, env=auto_env)
        assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
        json.loads(proc.stdout.decode("utf-8"))
        assert not (bare / ".claude").exists()
        assert not (bare / ".agent-sync").exists()

    def test_delegate_and_start_wiring(self, proj, monkeypatch):
        from agent_sync import delegate, main_session

        calls = []

        def recorder(root):
            calls.append(Path(root))
            return {"status": "disabled"}

        monkeypatch.setattr(installer, "ensure_startup_setup", recorder)
        monkeypatch.setattr(delegate, "run", lambda args: 0)
        monkeypatch.setattr(main_session, "start", lambda *a, **k: 0)
        monkeypatch.chdir(proj)
        assert cli_module.main(["delegate", "--task", "Docs/Tasks/X.md"]) == 0
        assert calls == [proj.resolve()]
        calls.clear()
        assert cli_module.main(["delegate", "--list"]) == 0
        assert calls == []  # --list never triggers setup
        assert cli_module.main(["start"]) == 0
        assert calls == [proj.resolve()]

    def test_status_wiring_in_process(self, proj, monkeypatch, capsys):
        calls = []

        def recorder(root):
            calls.append(Path(root))
            return {"status": "disabled"}

        monkeypatch.setattr(installer, "ensure_startup_setup", recorder)
        monkeypatch.chdir(proj)
        assert cli_module.main(["status", "--json"]) == 0
        assert calls == [proj.resolve()]
        json.loads(capsys.readouterr().out)

    def test_delegate_and_start_skip_setup_in_plain_folder(self, tmp_path, monkeypatch):
        from agent_sync import delegate, main_session

        calls = []
        monkeypatch.setattr(
            installer, "ensure_startup_setup",
            lambda root: calls.append(Path(root)) or {"status": "disabled"},
        )
        monkeypatch.setattr(delegate, "run", lambda args: 0)
        monkeypatch.setattr(main_session, "start", lambda *a, **k: 0)
        bare = tmp_path / "bare"
        (bare / ".git").mkdir(parents=True)  # bound the find_root walk
        monkeypatch.chdir(bare)
        assert cli_module.main(["delegate", "--task", "X.md"]) == 0
        assert cli_module.main(["start"]) == 0
        assert calls == []  # no project -> no setup call at all

    def test_delegate_project_flag_targets_that_project(self, proj, tmp_path, monkeypatch):
        from agent_sync import delegate

        calls = []
        monkeypatch.setattr(
            installer, "ensure_startup_setup",
            lambda root: calls.append(Path(root)) or {"status": "disabled"},
        )
        monkeypatch.setattr(delegate, "run", lambda args: 0)
        bare = tmp_path / "bare"
        (bare / ".git").mkdir(parents=True)  # bound the find_root walk
        monkeypatch.chdir(bare)
        assert cli_module.main(
            ["delegate", "--task", "X.md", "--project", str(proj)]
        ) == 0
        assert calls == [proj.resolve()]

    def test_start_and_delegate_leave_no_files_in_plain_folder(
        self, tmp_path, venv_cli, auto_env
    ):
        bare = tmp_path / "bare"
        (bare / ".git").mkdir(parents=True)  # bound the find_root walk
        for argv in (
            ["start", "--model", "no-such-model-xyz"],
            ["delegate", "--task", "missing-task-file.md"],
        ):
            proc = venv_cli(argv, bare, env=auto_env)
            assert proc.returncode != 0
            assert not (bare / ".claude" / "settings.local.json").exists()
            assert not (bare / ".agents" / "hooks.json").exists()
            assert not (bare / ".agent-sync" / "runtime" / "setup_cache.json").exists()


class TestMcpInstallCli:
    """agent-sync mcp --install/--uninstall (TASK-037, D28 helpers)."""

    @pytest.fixture
    def mcp_home(self, tmp_path):
        home = tmp_path / "mcp home"
        home.mkdir()
        return home

    @pytest.fixture
    def mcp_cli(self, venv_cli, tmp_path, mcp_home):
        cwd = tmp_path / "not a project"
        cwd.mkdir()

        def call(*args):
            return venv_cli(
                ["mcp", *args], cwd,
                env={"USERPROFILE": str(mcp_home), "HOME": str(mcp_home)},
            )

        return call

    def config_path(self, home):
        return home / ".gemini" / "config" / "mcp_config.json"

    def test_install_creates_global_config(self, mcp_cli, mcp_home):
        proc = mcp_cli("--install")
        assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
        assert b"installed" in proc.stdout
        path = self.config_path(mcp_home)
        doc = json.loads(path.read_text(encoding="utf-8"))
        entry = doc["mcpServers"]["agent-sync"]
        assert entry["args"] == ["-P", "-m", "agent_sync", "mcp"]
        assert "env" not in entry
        mtime = path.stat().st_mtime_ns
        again = mcp_cli("--install")
        assert again.returncode == 0
        assert b"unchanged" in again.stdout
        assert path.stat().st_mtime_ns == mtime

    def test_install_long_wait_pairs_the_env_value(self, mcp_cli, mcp_home):
        proc = mcp_cli("--install", "--long-wait")
        assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
        doc = json.loads(self.config_path(mcp_home).read_text(encoding="utf-8"))
        assert doc["mcpServers"]["agent-sync"]["env"] == {
            "AGENT_SYNC_MCP_MAX_WAIT": "3540"
        }

    def test_explicit_install_without_long_wait_removes_the_cap(self, mcp_cli, mcp_home):
        assert mcp_cli("--install", "--long-wait").returncode == 0
        path = self.config_path(mcp_home)
        assert "env" in json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["agent-sync"]
        assert mcp_cli("--install").returncode == 0
        assert "env" not in json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["agent-sync"]

    def test_uninstall_removes_only_our_entry(self, mcp_cli, mcp_home):
        path = self.config_path(mcp_home)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"mcpServers": {
            "other": {"command": "x"}, "agent-sync": {"command": "old"},
        }}), encoding="utf-8")
        proc = mcp_cli("--uninstall")
        assert proc.returncode == 0
        assert b"removed" in proc.stdout
        assert json.loads(path.read_text(encoding="utf-8")) == {
            "mcpServers": {"other": {"command": "x"}}
        }
        again = mcp_cli("--uninstall")
        assert again.returncode == 0
        assert b"unchanged" in again.stdout

    def test_explicit_agy_client_accepted(self, mcp_cli, mcp_home):
        assert mcp_cli("--install", "--client", "agy").returncode == 0
        assert self.config_path(mcp_home).is_file()

    def test_uninstall_sticks_until_install(self, proj, venv_cli, mcp_cli, mcp_home):
        path = self.config_path(mcp_home)

        def startup():
            proc = venv_cli(["status", "--json"], proj, env={
                "AGENT_SYNC_AUTO_SETUP": "1",
                "USERPROFILE": str(mcp_home), "HOME": str(mcp_home),
            })
            assert proc.returncode == 0 and proc.stderr == b""
            return "agent-sync" in json.loads(
                path.read_text(encoding="utf-8")
            )["mcpServers"]

        (mcp_home / ".gemini").mkdir()
        assert startup()
        assert mcp_cli("--uninstall").returncode == 0  # outside any project
        assert not startup()
        assert not startup()
        assert (proj / ".agents" / "hooks.json").is_file()  # hooks are separate
        assert mcp_cli("--install").returncode == 0
        assert not (mcp_home / ".agent-sync" / "setup_opt_out.json").exists()
        path.write_text('{"mcpServers": {}}', encoding="utf-8")
        assert startup()

    def test_usage_errors(self, mcp_cli):
        assert mcp_cli("--install", "--uninstall").returncode == 2
        assert mcp_cli("--install", "--client", "codex").returncode == 2
        assert mcp_cli("--uninstall", "--client", "codex").returncode == 2
        assert mcp_cli("--install", "--config").returncode == 2
        assert mcp_cli("--uninstall", "--long-wait").returncode == 2
        proc = mcp_cli("--long-wait")
        assert proc.returncode == 2
        assert b"--config" in proc.stderr
        assert mcp_cli("--client", "agy").returncode == 2

    def test_invalid_config_fails_cleanly(self, mcp_cli, mcp_home):
        path = self.config_path(mcp_home)
        path.parent.mkdir(parents=True)
        bad = b"{this is not valid JSON"
        path.write_bytes(bad)
        proc = mcp_cli("--install")
        assert proc.returncode == 1
        text = proc.stderr.decode("utf-8", "replace")
        assert "JSON" in text
        assert "Traceback" not in text
        assert path.read_bytes() == bad


# ---------------------------------------------------------------------------
# FIX-002: the hook file and the recorded opt-out must not diverge
# ---------------------------------------------------------------------------


def _fail_write(monkeypatch, target):
    """Make ``_atomic_write`` raise OSError only for *target* (a locked or
    read-only file), leaving every other write -- notably the opt-out -- real."""
    real = installer._atomic_write
    target = Path(target)

    def fake(path, settings):
        if Path(path) == target:
            raise OSError("simulated locked/read-only file")
        return real(path, settings)

    monkeypatch.setattr(installer, "_atomic_write", fake)


class TestOptOutOrdering:
    def test_uninstall_malformed_opt_out_leaves_hooks_untouched(self, setup_proj):
        from agent_sync.errors import AgentSyncError

        root = setup_proj.resolve()
        installer.install(root)
        path = installer.settings_path(root)
        before = path.read_bytes()
        opt_out = installer._hooks_opt_out_path(root)
        opt_out.parent.mkdir(parents=True, exist_ok=True)
        opt_out.write_text("{broken", encoding="utf-8")
        with pytest.raises(AgentSyncError):
            installer.uninstall(root)
        assert path.read_bytes() == before  # hooks never removed
        for event in installer.EVENTS:
            assert len(our_entries(settings_of(root), event)) == 1
        # A later startup cannot read the opt-out either: it installs nothing
        # and the hook file is still exactly what it was (nothing to re-add).
        result = installer.ensure_startup_setup(root)
        assert result["status"] == "failed"
        assert path.read_bytes() == before

    def test_uninstall_locked_opt_out_leaves_hooks_untouched(self, setup_proj, monkeypatch):
        from agent_sync.errors import AgentSyncError

        root = setup_proj.resolve()
        installer.install(root)
        path = installer.settings_path(root)
        before = path.read_bytes()

        def boom(*a, **k):
            raise OSError("simulated locked setup_opt_out.json")

        real = installer.set_setup_opt_out
        monkeypatch.setattr(installer, "set_setup_opt_out", boom)
        with pytest.raises(AgentSyncError):
            installer.uninstall(root)
        assert path.read_bytes() == before
        monkeypatch.setattr(installer, "set_setup_opt_out", real)
        # The choice was never recorded and the hooks were never removed, so
        # startup's idempotent merge rewrites nothing: hooks are not re-added.
        installer.ensure_startup_setup(root)
        assert path.read_bytes() == before
        for event in installer.EVENTS:
            assert len(our_entries(settings_of(root), event)) == 1

    def test_install_locked_opt_out_leaves_hooks_untouched(self, setup_proj, monkeypatch):
        from agent_sync.errors import AgentSyncError

        root = setup_proj.resolve()

        def boom(*a, **k):
            raise OSError("simulated locked setup_opt_out.json")

        monkeypatch.setattr(installer, "set_setup_opt_out", boom)
        with pytest.raises(AgentSyncError):
            installer.install(root)
        assert not installer.settings_path(root).exists()

    def test_install_write_failure_restores_opt_out(self, setup_proj, monkeypatch):
        from agent_sync.errors import AgentSyncError

        root = setup_proj.resolve()
        opt_out = installer._hooks_opt_out_path(root)
        installer.set_setup_opt_out(opt_out, "claude", True)  # previously uninstalled
        _fail_write(monkeypatch, installer.settings_path(root))
        with pytest.raises(AgentSyncError):
            installer.install(root)
        # The opt-out is restored, so startup does not silently install hooks
        # the explicit install reported as failed.
        assert "claude" in installer._read_opt_out(opt_out)
        assert not installer.settings_path(root).exists()
        # The fake write only fails for the claude settings path; startup skips
        # the opted-out claude client and still installs agy normally.
        installer.ensure_startup_setup(root)
        assert not installer.settings_path(root).exists()

    def test_uninstall_write_failure_restores_opt_out(self, setup_proj, monkeypatch):
        from agent_sync.errors import AgentSyncError

        root = setup_proj.resolve()
        installer.install(root)
        path = installer.settings_path(root)
        before = path.read_bytes()
        opt_out = installer._hooks_opt_out_path(root)
        _fail_write(monkeypatch, path)
        with pytest.raises(AgentSyncError):
            installer.uninstall(root)
        assert path.read_bytes() == before  # hooks still installed
        assert not opt_out.exists()  # choice rolled back: no divergence


class TestRemoveOursEmptyContainers:
    """FIX-002: pre-existing empty containers are user-owned and survive."""

    def test_pre_existing_empty_event_list_survives(self):
        settings = {"hooks": {"Stop": []}}
        assert installer._remove_ours(settings) == settings

    def test_pre_existing_empty_hooks_object_survives(self):
        settings = {"hooks": {}}
        assert installer._remove_ours(settings) == settings

    def test_empty_event_survives_while_our_other_event_is_removed(self):
        settings = {
            "hooks": {
                "Stop": [],
                "SessionStart": [{"hooks": [installer._entry("py", "SessionStart")]}],
            }
        }
        assert installer._remove_ours(settings) == {"hooks": {"Stop": []}}

    def test_hooks_object_removed_only_when_we_emptied_it(self):
        settings = {
            "hooks": {"Stop": [{"hooks": [installer._entry("py", "Stop")]}]}
        }
        assert installer._remove_ours(settings) == {}

    def test_uninstall_preserves_user_empty_containers(self, setup_proj):
        root = setup_proj.resolve()
        installer.install(root)
        path = installer.settings_path(root)
        settings = settings_of(root)
        settings["hooks"]["Stop"] = []  # a user-owned empty list
        settings["hooks"]["UserPromptSubmit"] = []  # another, ours removed
        path.write_text(json.dumps(settings), encoding="utf-8")
        installer.uninstall(root)
        after = settings_of(root)
        assert after["hooks"]["Stop"] == []
        assert after["hooks"]["UserPromptSubmit"] == []
        assert not our_entries(after, "SessionStart")

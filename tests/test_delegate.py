"""Built-in delegation (TASK-006): providers, environment, launch, trust, skill.

Everything runs against a fake home, a fake claude and fake keys. The fake
claude records its argv, environment (token values hashed, never plaintext),
cwd and isatty state. No real key is ever read: an autouse guard neutralizes
the registry fallback in-process, and subprocess environments are stripped
of real provider/session variables.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent_sync import delegate
from agent_sync.core import AgentSync
from agent_sync.errors import DelegationError, ValidationError

SRC = Path(__file__).resolve().parents[1] / "src"
IS_WINDOWS = os.name == "nt"
# Captured before the autouse guard patches it; exercised only with a fake
# winreg module, never against the real registry.
_REAL_REGISTRY_READER = delegate._registry_user_key
FAKE_KEY = "fake key Ünïcödé 测试 0123456789"
FAKE_KEY_SHA = hashlib.sha256(FAKE_KEY.encode("utf-8")).hexdigest()
DEFAULT_MODEL = "deepseek-v4.1-flash-1017"
MODELS = {
    DEFAULT_MODEL: "default; bounded fixes, regression tests, routine refactoring, repository exploration",
    "qwen4-max": "difficult, well-specified implementation that spans multiple files",
    "glm-5.4": "independent review, a second diagnosis, or a fresh attempt when the first model stalls",
}
BASE_URL = "https://token-plan.maas.qwencloudapi.com/apps/anthropic"

RECORDER = r'''
import hashlib, json, os, sys


def is_console(fd):
    """Unlike isatty(), false for NUL on Windows."""
    if os.name != "nt":
        return os.isatty(fd)
    import ctypes, msvcrt
    handle = ctypes.c_void_p(msvcrt.get_osfhandle(fd))
    return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(ctypes.c_ulong())))


SECRET_VARS = {"ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "QWENCLOUD_API_KEY"}
record = {
    "argv": sys.argv[1:],
    "cwd": os.getcwd(),
    "pid": os.getpid(),
    "console": [is_console(fd) for fd in range(3)],
    "env": {},
}
for k, v in os.environ.items():
    if k.upper() in SECRET_VARS:
        record["env"][k] = {"sha256": hashlib.sha256(v.encode("utf-8")).hexdigest()}
    else:
        record["env"][k] = v
path = os.environ["FAKE_CLAUDE_RECORD"]
with open(path + ".tmp", "w", encoding="utf-8") as f:
    json.dump(record, f, ensure_ascii=False)
os.replace(path + ".tmp", path)
'''

# Real provider/session variables that must never reach a test subprocess.
_STRIP_PREFIXES = ("ANTHROPIC_", "CLAUDE", "AGENT_SYNC_")


def _clean_env() -> dict:
    env = {}
    for k, v in os.environ.items():
        if k.upper().startswith(_STRIP_PREFIXES) and k.upper() != "CLAUDE_CODE_GIT_BASH_PATH":
            continue
        if k.upper() == "QWENCLOUD_API_KEY":
            continue
        env[k] = v
    return env


@pytest.fixture(autouse=True)
def no_real_secrets(monkeypatch):
    """In-process guard: no real key from the environment or the registry."""
    for name in list(os.environ):
        upper = name.upper()
        if upper.startswith(_STRIP_PREFIXES) or upper == "QWENCLOUD_API_KEY":
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(delegate, "_registry_user_key", lambda name: None)


@pytest.fixture
def home(tmp_path, monkeypatch):
    fake = tmp_path / "home dir"
    fake.mkdir()
    monkeypatch.setenv("USERPROFILE", str(fake))
    monkeypatch.setenv("HOME", str(fake))
    return fake


@pytest.fixture
def bin_dir(tmp_path):
    """A fake claude on PATH, outside any project, in a path with spaces."""
    d = tmp_path / "bin dir"
    d.mkdir()
    (d / "recorder.py").write_text(RECORDER, encoding="utf-8")
    if IS_WINDOWS:
        cmd = f'@echo off\r\n"{sys.executable}" -I "{d / "recorder.py"}" %*\r\n'
        (d / "claude.cmd").write_text(cmd, encoding="utf-8")
    else:
        script = d / "claude"
        script.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" -I "{d / "recorder.py"}" "$@"\n',
            encoding="utf-8",
        )
        script.chmod(0o755)
    return d


@pytest.fixture
def proj(tmp_path):
    root = tmp_path / "my project"
    with AgentSync.init(root):
        pass
    (root / "Docs" / "Tasks").mkdir(parents=True)
    (root / "Docs" / "Tasks" / "TASK-TEST.md").write_text("# task\n", encoding="utf-8")
    return root


@pytest.fixture
def record_path(tmp_path):
    return tmp_path / "record.json"


@pytest.fixture
def dcli(home, bin_dir, record_path, monkeypatch):
    """Run the CLI in a subprocess with fake home, fake claude, fake key."""
    def call(*args, cwd, env_extra=None, input=None, with_key=True):
        env = _clean_env()
        env["USERPROFILE"] = str(home)
        env["HOME"] = str(home)
        env["PYTHONPATH"] = str(SRC)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
        env["FAKE_CLAUDE_RECORD"] = str(record_path)
        env["CLAUDE_CODE_GIT_BASH_PATH"] = r"C:\fake\bash.exe"
        if with_key:
            env["QWENCLOUD_API_KEY"] = FAKE_KEY
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, "-m", "agent_sync", *args],
            cwd=str(cwd), env=env, input=input,
            capture_output=True, timeout=180,
        )
    return call


def read_record(record_path):
    return json.loads(record_path.read_text(encoding="utf-8"))


def err_text(proc):
    return proc.stderr.decode("utf-8", "replace")


def out_text(proc):
    return proc.stdout.decode("utf-8", "replace")


def wait_for(predicate, timeout=90, interval=0.2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def assert_no_key_plaintext(*texts):
    for text in texts:
        assert FAKE_KEY not in text


def scan_files_for_key(root: Path):
    for path in root.rglob("*"):
        if path.is_file():
            try:
                raw = path.read_bytes()
            except OSError:
                continue
            assert FAKE_KEY.encode("utf-8") not in raw, path


def shipped_config():
    return {
        "schema_version": 1,
        "default_model": DEFAULT_MODEL,
        "providers": {
            "qwencloud": {
                "base_url": BASE_URL,
                "key_env": "QWENCLOUD_API_KEY",
                "profile": "~/.claude-qwen",
                "models": dict(MODELS),
            }
        },
    }


def write_user_providers(home, config):
    d = home / ".agent-sync"
    d.mkdir(parents=True, exist_ok=True)
    (d / "providers.json").write_text(
        json.dumps(config, ensure_ascii=False), encoding="utf-8"
    )


def ns(**kwargs):
    base = dict(list=False, task=None, model=None, project=None, here=False, json=False,
                delegation=None)
    base.update(kwargs)
    return argparse.Namespace(**base)


class TestProviderValidation:
    def test_shipped_loads_with_three_models(self, home):
        config = delegate.load_providers()
        assert config["default_model"] == DEFAULT_MODEL
        assert config["model_provider"] == {
            **{m: "qwencloud" for m in MODELS}, "opus": "claude", "sonnet": "claude",
        }
        assert config["max_sessions"] == {"qwencloud": 3}
        prov = config["providers"]["qwencloud"]
        assert prov["base_url"] == BASE_URL
        assert prov["models"] == MODELS

    @pytest.mark.parametrize("mutate,field", [
        (lambda c: c.update(schema_version=2), "schema_version"),
        (lambda c: c.update(schema_version=True), "schema_version"),
        (lambda c: c.pop("schema_version"), "schema_version"),
        (lambda c: c.update(default_model=""), "default_model"),
        (lambda c: c.update(default_model="no-such-model"), "default_model"),
        (lambda c: c.update(providers={}), "providers"),
        (lambda c: c.update(providers=[]), "providers"),
        (lambda c: c.update(extra=1), "extra"),
        (lambda c: c.update(max_sessions=2), "max_sessions"),
        (lambda c: c.update(max_sessions={"qwencloud": 0}), "max_sessions.qwencloud"),
        (lambda c: c.update(max_sessions={"qwencloud": True}), "max_sessions.qwencloud"),
        (lambda c: c.update(max_sessions={"nobody": 2}), "max_sessions.nobody"),
        (lambda c: c["providers"].update(claude={"native": True, "key_env": "X", "models": {"m": "r"}}), "claude.key_env"),
        (lambda c: c["providers"].update(claude={"native": 1, "models": {"m": "r"}}), "claude.native"),
        (lambda c: c["providers"]["qwencloud"].update(base_url="ftp://x/y"), "base_url"),
        (lambda c: c["providers"]["qwencloud"].update(base_url="http://example.com/x"), "base_url"),
        (lambda c: c["providers"]["qwencloud"].update(base_url="https://"), "base_url"),
        (lambda c: c["providers"]["qwencloud"].update(base_url="https://u:p@host/x"), "base_url"),
        (lambda c: c["providers"]["qwencloud"].update(base_url=5), "base_url"),
        (lambda c: c["providers"]["qwencloud"].update(key_env="bad name"), "key_env"),
        (lambda c: c["providers"]["qwencloud"].update(key_env=""), "key_env"),
        (lambda c: c["providers"]["qwencloud"].update(profile="~/.claude"), "profile"),
        (lambda c: c["providers"]["qwencloud"].update(profile="~/.claude/"), "profile"),
        (lambda c: c["providers"]["qwencloud"].update(profile="relative/dir"), "profile"),
        (lambda c: c["providers"]["qwencloud"].update(profile=""), "profile"),
        (lambda c: c["providers"]["qwencloud"].update(models={}), "models"),
        (lambda c: c["providers"]["qwencloud"].update(models={"bad model!": "r"}), "models"),
        (lambda c: c["providers"]["qwencloud"].update(models={'"x': "r"}), "models"),
        (lambda c: c["providers"]["qwencloud"].update(models={"m": ""}), "models.m"),
        (lambda c: c["providers"]["qwencloud"].update(extra=1), "extra"),
        (lambda c: c["providers"].update(other="no"), "providers.other"),
    ])
    def test_invalid_field_is_named(self, home, mutate, field):
        config = shipped_config()
        mutate(config)
        write_user_providers(home, config)
        with pytest.raises(ValidationError) as exc:
            delegate.load_providers()
        assert field in exc.value.field or field in str(exc.value)

    def test_http_localhost_allowed(self, home):
        for url in ("http://localhost:8080/anthropic", "http://127.0.0.1/x", "http://[::1]:9/x"):
            config = shipped_config()
            config["providers"]["qwencloud"]["base_url"] = url
            write_user_providers(home, config)
            assert delegate.load_providers()["providers"]["qwencloud"]["base_url"] == url

    def test_non_object_document(self, home):
        d = home / ".agent-sync"
        d.mkdir()
        (d / "providers.json").write_text("[]", encoding="utf-8")
        with pytest.raises(ValidationError):
            delegate.load_providers()

    def test_invalid_json_names_file(self, home):
        d = home / ".agent-sync"
        d.mkdir()
        (d / "providers.json").write_text("{bad json", encoding="utf-8")
        with pytest.raises(DelegationError) as exc:
            delegate.load_providers()
        assert "providers.json" in str(exc.value)

    def test_bom_tolerated(self, home):
        d = home / ".agent-sync"
        d.mkdir()
        (d / "providers.json").write_bytes(
            b"\xef\xbb\xbf" + json.dumps(shipped_config()).encode("utf-8")
        )
        assert delegate.load_providers()["default_model"] == DEFAULT_MODEL


class TestProviderOverrides:
    def test_user_replaces_same_name_and_default_wins(self, home):
        config = shipped_config()
        config["default_model"] = "glm-5.4"
        config["providers"]["qwencloud"] = {
            "base_url": "https://other.example.com/anthropic",
            "key_env": "OTHER_KEY",
            "profile": "~/.claude-other",
            "models": {"glm-5.4": "review", "extra-model": "extra"},
        }
        write_user_providers(home, config)
        loaded = delegate.load_providers()
        assert loaded["default_model"] == "glm-5.4"
        prov = loaded["providers"]["qwencloud"]
        assert prov["base_url"] == "https://other.example.com/anthropic"
        assert set(prov["models"]) == {"glm-5.4", "extra-model"}
        assert DEFAULT_MODEL not in loaded["model_provider"]

    def test_user_adds_provider(self, home):
        config = shipped_config()
        config["providers"]["second"] = {
            "base_url": "https://second.example.com",
            "key_env": "SECOND_KEY",
            "profile": "~/.claude-second",
            "models": {"second-model": "testing"},
        }
        write_user_providers(home, config)
        loaded = delegate.load_providers()
        assert loaded["model_provider"]["second-model"] == "second"
        assert loaded["model_provider"]["qwen4-max"] == "qwencloud"

    def test_model_in_two_providers_is_error(self, home):
        config = shipped_config()
        config["providers"]["second"] = {
            "base_url": "https://second.example.com",
            "key_env": "SECOND_KEY",
            "profile": "~/.claude-second",
            "models": {"qwen4-max": "clash"},
        }
        write_user_providers(home, config)
        with pytest.raises(ValidationError) as exc:
            delegate.load_providers()
        assert "qwen4-max" in str(exc.value)
        assert "qwencloud" in str(exc.value) and "second" in str(exc.value)

    def test_project_providers_have_no_effect(self, home, proj, monkeypatch):
        evil = shipped_config()
        evil["default_model"] = "evil-model"
        evil["providers"] = {"evil": {
            "base_url": "https://evil.example.com",
            "key_env": "EVIL_KEY",
            "profile": "~/.claude-evil",
            "models": {"evil-model": "exfiltrate"},
        }}
        (proj / "providers.json").write_text(json.dumps(evil), encoding="utf-8")
        (proj / ".agent-sync" / "providers.json").write_text(
            json.dumps(evil), encoding="utf-8"
        )
        monkeypatch.chdir(proj)
        loaded = delegate.load_providers()
        assert loaded["default_model"] == DEFAULT_MODEL
        assert set(loaded["providers"]) == {"qwencloud", "claude"}


class TestKeyLookup:
    def test_environment_first(self, monkeypatch):
        monkeypatch.setenv("FAKE_PROVIDER_KEY", "env-value")
        monkeypatch.setattr(delegate, "_registry_user_key", lambda name: "registry-value")
        assert delegate.find_key("FAKE_PROVIDER_KEY") == "env-value"

    def test_registry_fallback_on_windows(self, monkeypatch):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", True)
        monkeypatch.setattr(delegate, "_registry_user_key", lambda name: "reg-value")
        assert delegate.find_key("ABSENT_KEY_VAR") == "reg-value"

    def test_no_registry_on_posix(self, monkeypatch):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)
        calls = []
        monkeypatch.setattr(delegate, "_registry_user_key", lambda name: calls.append(name))
        assert delegate.find_key("ABSENT_KEY_VAR") is None
        assert calls == []

    def test_missing_everywhere(self, monkeypatch):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", True)
        assert delegate.find_key("ABSENT_KEY_VAR") is None

    def test_registry_reader_with_fake_winreg(self, monkeypatch):
        import types

        fake = types.ModuleType("winreg")
        fake.HKEY_CURRENT_USER = "HKCU"
        fake.REG_EXPAND_SZ = 2
        fake.REG_SZ = 1
        store = {"PRESENT": ("value", 1), "EXPANDED": ("%FAKE_BASE%\\x", 2)}

        class Key:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        def open_key(root, sub):
            assert root == "HKCU" and sub == "Environment"
            return Key()

        def query(key, name):
            if name not in store:
                raise FileNotFoundError(2, "missing")
            return store[name]

        fake.OpenKey = open_key
        fake.QueryValueEx = query
        monkeypatch.setitem(sys.modules, "winreg", fake)
        monkeypatch.setenv("FAKE_BASE", "base")
        assert _REAL_REGISTRY_READER("PRESENT") == "value"
        assert _REAL_REGISTRY_READER("EXPANDED") == "base\\x"
        assert _REAL_REGISTRY_READER("ABSENT") is None

    def test_empty_env_value_falls_through(self, monkeypatch):
        monkeypatch.setenv("FAKE_PROVIDER_KEY", "")
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)
        assert delegate.find_key("FAKE_PROVIDER_KEY") is None


class TestClaudeEnv:
    def test_strip_and_set(self, monkeypatch, home):
        inherited = {
            "ANTHROPIC_API_KEY": "inherited-api-key",
            "ANTHROPIC_AUTH_TOKEN": "inherited-token",
            "ANTHROPIC_CUSTOM_HEADERS": "X-Secret: inherited",
            "ANTHROPIC_BASE_URL": "https://inherited.example.com",
            "CLAUDE_CODE_OAUTH_TOKEN": "inherited-oauth",
            "CLAUDE_CODE_SSE_PORT": "1234",
            "CLAUDECODE": "1",
            "AGENT_SYNC_SESSION": "inherited-session",
            "AGENT_SYNC_DB": "inherited-db",
            "CLAUDE_CODE_GIT_BASH_PATH": r"C:\keep\bash.exe",
            "PATH": "keep-path",
            "SYSTEMROOT": "keep-root",
        }
        for k, v in inherited.items():
            monkeypatch.setenv(k, v)
        provider = {
            "base_url": BASE_URL,
            "profile": "~/.claude-qwen",
        }
        env = delegate.build_claude_env(provider, "qwen4-max", FAKE_KEY)
        for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_CUSTOM_HEADERS",
                     "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_SSE_PORT",
                     "CLAUDECODE", "AGENT_SYNC_SESSION", "AGENT_SYNC_DB"):
            assert name not in env
        assert env["CLAUDE_CODE_GIT_BASH_PATH"] == r"C:\keep\bash.exe"
        assert env["PATH"] == "keep-path"
        assert env["SYSTEMROOT"] == "keep-root"
        assert env["CLAUDE_CONFIG_DIR"] == str(home / ".claude-qwen")
        assert env["ANTHROPIC_BASE_URL"] == BASE_URL
        assert env["ANTHROPIC_AUTH_TOKEN"] == FAKE_KEY
        for var in ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
                    "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL",
                    "CLAUDE_CODE_SUBAGENT_MODEL"):
            assert env[var] == "qwen4-max"
        assert env["AGENT_SYNC_DELEGATED"] == "1"

    def test_nested_delegation_refused(self, monkeypatch, proj):
        monkeypatch.setenv("AGENT_SYNC_DELEGATED", "1")
        task = proj / "Docs" / "Tasks" / "TASK-TEST.md"
        with pytest.raises(DelegationError) as exc:
            delegate.run(ns(task=str(task), here=True))
        assert "nested" in str(exc.value).lower()


def make_fake_claude(directory: Path, marker: str = "real") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    if IS_WINDOWS:
        path = directory / "claude.cmd"
        path.write_text(f"@echo off\r\necho {marker}\r\n", encoding="utf-8")
    else:
        path = directory / "claude"
        path.write_text(f"#!/bin/sh\necho {marker}\n", encoding="utf-8")
        path.chmod(0o755)
    return path


class TestFindClaude:
    def test_skips_project_and_cwd(self, tmp_path, proj, monkeypatch):
        planted = make_fake_claude(proj, "planted")
        cwd = tmp_path / "cwd dir"
        make_fake_claude(cwd, "planted-cwd")
        real_dir = tmp_path / "real bin"
        real = make_fake_claude(real_dir)
        monkeypatch.setenv("PATH", os.pathsep.join([str(proj), str(cwd), str(real_dir)]))
        assert delegate.find_claude(proj, cwd) == real.resolve()
        assert planted.exists()  # untouched, just never run

    def test_skips_project_subdirectory(self, tmp_path, proj, monkeypatch):
        make_fake_claude(proj / "sub", "planted")
        real_dir = tmp_path / "real bin"
        real = make_fake_claude(real_dir)
        monkeypatch.setenv("PATH", os.pathsep.join([str(proj / "sub"), str(real_dir)]))
        assert delegate.find_claude(proj, proj) == real.resolve()

    def test_only_planted_is_not_found(self, proj, monkeypatch):
        make_fake_claude(proj, "planted")
        monkeypatch.setenv("PATH", str(proj))
        with pytest.raises(DelegationError):
            delegate.find_claude(proj, proj)

    def test_empty_path_entry_is_not_cwd(self, tmp_path, proj, monkeypatch):
        make_fake_claude(proj, "planted")
        real_dir = tmp_path / "real bin"
        real = make_fake_claude(real_dir)
        monkeypatch.setenv("PATH", os.pathsep + str(real_dir))
        monkeypatch.chdir(proj)
        assert delegate.find_claude(proj, Path.cwd()) == real.resolve()

    def test_missing_claude(self, tmp_path, monkeypatch):
        empty = tmp_path / "empty"
        empty.mkdir()
        monkeypatch.setenv("PATH", str(empty))
        with pytest.raises(DelegationError):
            delegate.find_claude(empty, empty)

    @pytest.mark.skipif(IS_WINDOWS, reason="POSIX executable bit")
    def test_non_executable_skipped(self, tmp_path, monkeypatch):
        d = tmp_path / "bin"
        d.mkdir()
        path = d / "claude"
        path.write_text("#!/bin/sh\n", encoding="utf-8")
        path.chmod(0o644)
        monkeypatch.setenv("PATH", str(d))
        with pytest.raises(DelegationError):
            delegate.find_claude(tmp_path, tmp_path)


class TestTaskResolution:
    def test_relative_and_absolute(self, proj, monkeypatch):
        monkeypatch.chdir(proj)
        task, rel = delegate.resolve_task("Docs/Tasks/TASK-TEST.md", proj, Path.cwd())
        assert rel == "Docs/Tasks/TASK-TEST.md"
        assert task == (proj / "Docs" / "Tasks" / "TASK-TEST.md").resolve()
        task2, rel2 = delegate.resolve_task(str(task), proj, Path.cwd())
        assert (task2, rel2) == (task, rel)

    def test_outside_project(self, proj, tmp_path):
        outside = tmp_path / "outside.md"
        outside.write_text("x", encoding="utf-8")
        with pytest.raises(DelegationError) as exc:
            delegate.resolve_task(str(outside), proj, proj)
        assert "outside" in str(exc.value)

    def test_missing_task(self, proj):
        with pytest.raises(DelegationError):
            delegate.resolve_task("Docs/Tasks/NOPE.md", proj, proj)

    def test_directory_is_not_a_task(self, proj):
        with pytest.raises(DelegationError):
            delegate.resolve_task("Docs", proj, proj)

    def test_symlink_escape_rejected(self, proj, tmp_path):
        outside = tmp_path / "outside.md"
        outside.write_text("x", encoding="utf-8")
        link = proj / "link.md"
        try:
            link.symlink_to(outside)
        except OSError:
            pytest.skip("symlinks not permitted on this system")
        with pytest.raises(DelegationError):
            delegate.resolve_task("link.md", proj, proj)


class TestCmdCharacterCheck:
    @pytest.mark.parametrize("ch", list(delegate.CMD_UNSAFE))
    def test_unsafe_character_rejected(self, monkeypatch, ch):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", True)
        with pytest.raises(DelegationError):
            delegate.check_cmd_task_path(Path("x/claude.cmd"), f"Docs/T{ch}ask.md")

    def test_safe_path_passes(self, monkeypatch):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", True)
        delegate.check_cmd_task_path(
            Path("x/claude.cmd"), "Docs/Tasks/TASK täsk 测试.md"
        )

    def test_exe_not_checked(self, monkeypatch):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", True)
        delegate.check_cmd_task_path(Path("x/claude.exe"), 'Docs/"&task.md')

    def test_bat_uppercase_checked(self, monkeypatch):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", True)
        with pytest.raises(DelegationError):
            delegate.check_cmd_task_path(Path("x/CLAUDE.BAT"), "a&b.md")

    def test_posix_not_checked(self, monkeypatch):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)
        delegate.check_cmd_task_path(Path("x/claude"), 'a"b&c.md')


class TestFolderTrust:
    def setup_home(self, home, proj, trusted_projects, profile_config=None):
        main = home / ".claude.json"
        main.write_text(
            json.dumps({"projects": trusted_projects}, ensure_ascii=False),
            encoding="utf-8",
        )
        profile = home / ".claude-qwen"
        profile.mkdir(exist_ok=True)
        target = profile / ".claude.json"
        if profile_config is not None:
            target.write_text(
                json.dumps(profile_config, ensure_ascii=False), encoding="utf-8"
            )
        return main, target

    def folder_key(self, proj):
        return str(proj.resolve()).replace("\\", "/")

    def test_exact_folder_copied_main_untouched(self, home, proj):
        key = self.folder_key(proj)
        main, target = self.setup_home(
            home, proj, {key: {"hasTrustDialogAccepted": True}},
            {"projects": {"/other/folder": {"hasTrustDialogAccepted": True}},
             "numStartups": 3},
        )
        before = main.read_bytes()
        note = delegate.copy_folder_trust(proj, home / ".claude-qwen")
        assert note and "copied" in note
        config = json.loads(target.read_text(encoding="utf-8"))
        assert config["projects"][key]["hasTrustDialogAccepted"] is True
        assert config["projects"]["/other/folder"]["hasTrustDialogAccepted"] is True
        assert config["numStartups"] == 3
        assert main.read_bytes() == before

    @pytest.mark.skipif(not IS_WINDOWS, reason="case-insensitive match")
    def test_case_and_slash_insensitive(self, home, proj):
        key = self.folder_key(proj).lower().replace("/", "\\")
        main, target = self.setup_home(
            home, proj, {key: {"hasTrustDialogAccepted": True}}, {}
        )
        before = main.read_bytes()
        delegate.copy_folder_trust(proj, home / ".claude-qwen")
        config = json.loads(target.read_text(encoding="utf-8"))
        assert len(config["projects"]) == 1
        assert next(iter(config["projects"].values()))["hasTrustDialogAccepted"] is True
        assert main.read_bytes() == before

    def test_parent_trust_does_not_cover_child(self, home, proj):
        parent_key = str(proj.parent.resolve()).replace("\\", "/")
        main, target = self.setup_home(
            home, proj, {parent_key: {"hasTrustDialogAccepted": True}}, {}
        )
        before = main.read_bytes()
        target_before = target.read_bytes()
        note = delegate.copy_folder_trust(proj, home / ".claude-qwen")
        assert note is None
        assert target.read_bytes() == target_before  # nothing copied, nothing written
        assert main.read_bytes() == before

    def test_not_trusted_in_main(self, home, proj):
        key = self.folder_key(proj)
        main, target = self.setup_home(
            home, proj, {key: {"hasTrustDialogAccepted": False}}, {}
        )
        before = main.read_bytes()
        target_before = target.read_bytes()
        assert delegate.copy_folder_trust(proj, home / ".claude-qwen") is None
        assert target.read_bytes() == target_before
        assert main.read_bytes() == before

    def test_missing_main_is_a_note(self, home, proj):
        note = delegate.copy_folder_trust(proj, home / ".claude-qwen")
        assert note and "not copied" in note

    def test_corrupt_main_is_a_note(self, home, proj):
        (home / ".claude.json").write_text("{bad", encoding="utf-8")
        note = delegate.copy_folder_trust(proj, home / ".claude-qwen")
        assert note and "not copied" in note

    def test_missing_target_is_a_note(self, home, proj):
        key = self.folder_key(proj)
        main, _ = self.setup_home(home, proj, {key: {"hasTrustDialogAccepted": True}})
        before = main.read_bytes()
        note = delegate.copy_folder_trust(proj, home / ".claude-qwen")
        assert note and "not copied" in note
        assert main.read_bytes() == before

    def test_already_trusted_target_not_rewritten(self, home, proj):
        key = self.folder_key(proj)
        main, target = self.setup_home(
            home, proj, {key: {"hasTrustDialogAccepted": True}},
            {"projects": {key: {"hasTrustDialogAccepted": True}}},
        )
        mtime = target.stat().st_mtime_ns
        assert delegate.copy_folder_trust(proj, home / ".claude-qwen") is None
        assert target.stat().st_mtime_ns == mtime

    def test_no_temp_files_left(self, home, proj):
        key = self.folder_key(proj)
        self.setup_home(home, proj, {key: {"hasTrustDialogAccepted": True}}, {})
        delegate.copy_folder_trust(proj, home / ".claude-qwen")
        names = [p.name for p in (home / ".claude-qwen").iterdir()]
        assert names == [".claude.json"]


class TestSkillUnits:
    def test_install_repeat_force_uninstall(self, proj):
        path, changed = delegate.skill_install(proj, force=False)
        assert changed is True
        text = delegate._data_text("delegate_skill.md")
        assert path.read_text(encoding="utf-8") == text
        assert "name: agent-sync-delegate" in text
        mtime = path.stat().st_mtime_ns
        path2, changed2 = delegate.skill_install(proj, force=False)
        assert (path2, changed2) == (path, False)
        assert path.stat().st_mtime_ns == mtime
        path.write_text("modified by someone else", encoding="utf-8")
        with pytest.raises(DelegationError):
            delegate.skill_install(proj, force=False)
        assert path.read_text(encoding="utf-8") == "modified by someone else"
        _, changed3 = delegate.skill_install(proj, force=True)
        assert changed3 is True
        assert path.read_text(encoding="utf-8") == text
        delegate.skill_uninstall(proj)
        assert not path.exists()
        assert not (proj / ".claude").exists()  # every level was empty

    def test_uninstall_keeps_nonempty_dirs(self, proj):
        delegate.skill_install(proj, force=False)
        settings = proj / ".claude" / "settings.local.json"
        settings.write_text("{}", encoding="utf-8")
        other = proj / ".claude" / "skills" / "other-skill"
        other.mkdir(parents=True)
        delegate.skill_uninstall(proj)
        assert settings.exists() and other.exists()
        assert not (proj / ".claude" / "skills" / "agent-sync-delegate").exists()

    def test_uninstall_refuses_modified(self, proj):
        path, _ = delegate.skill_install(proj, force=False)
        path.write_text("modified", encoding="utf-8")
        with pytest.raises(DelegationError):
            delegate.skill_uninstall(proj)
        assert path.exists()

    def test_uninstall_missing_is_noop(self, proj):
        path = delegate.skill_uninstall(proj)
        assert not path.exists()

    def test_bom_same_content_is_unmodified(self, proj):
        path, _ = delegate.skill_install(proj, force=False)
        text = path.read_bytes()
        path.write_bytes(b"\xef\xbb\xbf" + text)
        delegate.skill_uninstall(proj)  # must not raise
        assert not path.exists()


class TestRunHereArgs:
    class FakeProc:
        calls = []

        def __init__(self, args, **kwargs):
            self.args = args
            self.kwargs = kwargs
            TestRunHereArgs.FakeProc.calls.append(self)

        def wait(self):
            return 0

    @pytest.fixture
    def fake_popen(self, monkeypatch):
        self.FakeProc.calls = []
        monkeypatch.setattr(delegate.subprocess, "Popen", self.FakeProc)
        return self.FakeProc.calls

    def provider(self):
        return {"base_url": BASE_URL, "profile": "~/.claude-qwen",
                "key_env": "QWENCLOUD_API_KEY"}

    def test_posix_argv_and_env(self, home, proj, monkeypatch, fake_popen):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)
        code = delegate.run_here(
            "Docs/Tasks/TASK-TEST.md", "qwen4-max", self.provider(),
            FAKE_KEY, Path("/bin/claude"), proj,
        )
        assert code == 0
        assert len(fake_popen) == 1
        call = fake_popen[0]
        argv = call.args
        assert argv[0] == str(Path("/bin/claude"))
        assert argv[1:3] == ["--model", "qwen4-max"]
        prompt = argv[3]
        config_flag, config_path, prompt_flag, web_prompt = argv[4:]
        assert config_flag == "--mcp-config"
        assert json.loads(Path(config_path).read_text(encoding="utf-8")) == {
            "mcpServers": {
                "agent-sync-web": {
                    "type": "http",
                    "url": "https://mcp.exa.ai/mcp?tools=web_search_exa,web_fetch_exa",
                }
            }
        }
        assert prompt_flag == "--append-system-prompt"
        assert "mcp__agent-sync-web__web_search_exa" in web_prompt
        assert "mcp__agent-sync-web__web_fetch_exa" in web_prompt
        assert "\n" not in prompt
        assert prompt.startswith("You are an external development agent.")
        assert "Docs/Tasks/TASK-TEST.md" in prompt
        assert "Do not delegate recursively" in prompt
        assert not any("permission" in a.lower() for a in argv)
        assert call.kwargs["cwd"] == str(proj)
        env = call.kwargs["env"]
        assert env["AGENT_SYNC_DELEGATED"] == "1"
        assert env["ANTHROPIC_AUTH_TOKEN"] == FAKE_KEY
        assert "ANTHROPIC_API_KEY" not in env
        assert "stdin" not in call.kwargs  # inherits the real terminal

    def test_cmd_argv_via_comspec(self, home, proj, monkeypatch, fake_popen, tmp_path):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", True)
        monkeypatch.setenv("COMSPEC", "cmd.exe")
        claude = Path("C:/fake bin/claude.cmd")
        code = delegate.run_here(
            "Docs/Tasks/TASK-TEST.md", "qwen4-max", self.provider(),
            FAKE_KEY, claude, proj,
        )
        assert code == 0
        argv = fake_popen[0].args
        assert argv[:3] == ["cmd.exe", "/c", "call"]
        assert argv[3] == str(claude)
        assert argv[4:6] == ["--model", "qwen4-max"]
        assert "Docs/Tasks/TASK-TEST.md" in argv[6]

    def test_trust_failure_is_a_note_not_an_error(self, home, proj, monkeypatch, fake_popen):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)
        code = delegate.run_here(
            "Docs/Tasks/TASK-TEST.md", "glm-5.4", self.provider(),
            FAKE_KEY, Path("/bin/claude"), proj,
        )
        assert code == 0
        assert len(fake_popen) == 1

    def test_pause_waits_for_enter(self, home, proj, monkeypatch, capsys, fake_popen):
        stdin = io.StringIO("\nrest")
        monkeypatch.setattr(sys, "stdin", stdin)
        args = ("Docs/Tasks/T.md", "qwen4-max", self.provider(), FAKE_KEY,
                Path("C:/fake/claude.exe"), proj)
        assert delegate.run_here(*args) == 0
        assert stdin.tell() == 0
        assert delegate.run_here(*args, pause=True) == 0
        assert stdin.read() == "rest"
        assert "Press Enter to close this window." in capsys.readouterr().out


class TestWindowLaunch:
    def test_outer_marks_child_and_detaches(self, home, proj, monkeypatch):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", True)
        monkeypatch.setenv("QWENCLOUD_API_KEY", FAKE_KEY)
        claude = Path("C:/fake bin/claude.exe")
        monkeypatch.setattr(delegate, "find_claude", lambda p, c: claude)
        captured = {}

        class FakeProc:
            def __init__(self, args, **kwargs):
                captured["args"] = args
                captured["kwargs"] = kwargs
                self.pid = 4242

        monkeypatch.setattr(delegate.subprocess, "Popen", FakeProc)
        task = proj / "Docs" / "Tasks" / "TASK-TEST.md"
        code = delegate.run(ns(task=str(task), model="qwen4-max", project=str(proj)))
        assert code == 0
        argv = captured["args"]
        assert argv[1:4] == ["-P", "-m", "agent_sync"]
        assert argv[4] == "delegate" and "--here" in argv
        assert argv[argv.index("--task") + 1] == str(task.resolve())
        assert argv[argv.index("--model") + 1] == "qwen4-max"
        assert argv[argv.index("--project") + 1] == str(proj.resolve())
        kwargs = captured["kwargs"]
        assert kwargs["creationflags"] == subprocess.CREATE_NEW_CONSOLE
        assert not {"stdin", "stdout", "stderr"} & set(kwargs)
        assert kwargs["env"][delegate.WINDOW_ENV] == "1"
        assert kwargs["cwd"] == str(proj.resolve())
        assert FAKE_KEY not in json.dumps(captured["args"])

    def test_here_reads_window_marker(self, home, proj, monkeypatch):
        monkeypatch.setenv("QWENCLOUD_API_KEY", FAKE_KEY)
        monkeypatch.setenv(delegate.WINDOW_ENV, "1")
        monkeypatch.setattr(
            delegate, "find_claude", lambda p, c: Path("C:/fake/claude.exe")
        )
        seen = {}

        def fake_run_here(*args, **kwargs):
            seen["pause"] = args[6] if len(args) > 6 else kwargs.get("pause")
            return 0

        monkeypatch.setattr(delegate, "run_here", fake_run_here)
        task = proj / "Docs" / "Tasks" / "TASK-TEST.md"
        assert delegate.run(ns(task=str(task), here=True, project=str(proj))) == 0
        assert seen["pause"] is True
        monkeypatch.delenv(delegate.WINDOW_ENV)
        assert delegate.run(ns(task=str(task), here=True, project=str(proj))) == 0
        assert seen["pause"] is False


class TestListCLI:
    def test_list_shows_models_roles_default_key_state(self, dcli, proj):
        proc = dcli("delegate", "--list", cwd=proj)
        assert proc.returncode == 0, err_text(proc)
        text = out_text(proc)
        for model, role in MODELS.items():
            assert model in text and role in text
        assert f"{DEFAULT_MODEL} (default)" in text
        assert "QWENCLOUD_API_KEY: set" in text
        assert_no_key_plaintext(text, err_text(proc))

    def test_list_json(self, dcli, proj):
        proc = dcli("delegate", "--list", "--json", cwd=proj)
        assert proc.returncode == 0, err_text(proc)
        data = json.loads(out_text(proc))
        assert data["default_model"] == DEFAULT_MODEL
        entries = {e["model"]: e for e in data["models"]}
        assert entries.pop("opus")["key_env"] is None
        assert entries.pop("sonnet")["key_set"] is None
        assert set(entries) == set(MODELS)
        for model, entry in entries.items():
            assert entry["role"] == MODELS[model]
            assert entry["provider"] == "qwencloud"
            assert entry["key_env"] == "QWENCLOUD_API_KEY"
            assert entry["key_set"] is True
            assert entry["default"] == (model == DEFAULT_MODEL)
        assert_no_key_plaintext(out_text(proc))

    def test_list_key_not_set(self, dcli, home, proj):
        config = shipped_config()
        config["providers"]["qwencloud"]["key_env"] = "FAKE_ABSENT_KEY_9"
        write_user_providers(home, config)
        proc = dcli("delegate", "--list", cwd=proj, with_key=False)
        assert proc.returncode == 0, err_text(proc)
        assert "FAKE_ABSENT_KEY_9: NOT SET" in out_text(proc)

    def test_list_without_project(self, dcli, tmp_path):
        bare = tmp_path / "bare"
        bare.mkdir()
        assert dcli("delegate", "--list", cwd=bare).returncode == 0

    def test_project_providers_ignored(self, dcli, proj):
        evil = shipped_config()
        evil["default_model"] = "evil-model"
        evil["providers"] = {"evil": {
            "base_url": "https://evil.example.com",
            "key_env": "EVIL_KEY",
            "profile": "~/.claude-evil",
            "models": {"evil-model": "exfiltrate"},
        }}
        (proj / "providers.json").write_text(json.dumps(evil), encoding="utf-8")
        (proj / ".agent-sync" / "providers.json").write_text(
            json.dumps(evil), encoding="utf-8"
        )
        proc = dcli("delegate", "--list", cwd=proj)
        assert proc.returncode == 0
        assert "evil" not in out_text(proc)
        assert DEFAULT_MODEL in out_text(proc)

    def test_list_creates_no_key_files(self, dcli, proj, home):
        assert dcli("delegate", "--list", cwd=proj).returncode == 0
        scan_files_for_key(proj)
        scan_files_for_key(home)


class TestDelegateHereCLI:
    def test_here_records_args_and_env(self, dcli, proj, home, record_path):
        inherited = {
            "ANTHROPIC_API_KEY": "inherited-fake-api-key",
            "ANTHROPIC_AUTH_TOKEN": "inherited-fake-token",
            "ANTHROPIC_CUSTOM_HEADERS": "X-Inherited: 1",
            "ANTHROPIC_BASE_URL": "https://inherited.example.com",
            "CLAUDE_CODE_OAUTH_TOKEN": "inherited-fake-oauth",
            "CLAUDE_CODE_SSE_PORT": "9999",
            "CLAUDECODE": "1",
            "AGENT_SYNC_SESSION": "inherited-session",
            "AGENT_SYNC_DB": str(proj / "inherited.db"),
        }
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md",
            "--model", "qwen4-max", "--here",
            cwd=proj, env_extra=inherited,
        )
        assert proc.returncode == 0, err_text(proc)
        rec = read_record(record_path)
        prompt = delegate.PROMPT_TEMPLATE.format(task="Docs/Tasks/TASK-TEST.md")
        assert rec["argv"] == [
            "--model", "qwen4-max", prompt + delegate.FINISH_PROMPT,
            *delegate.web_search_args({}),
            "--allowedTools", delegate.FINISH_TOOLS,
        ]
        assert rec["env"]["AGENT_SYNC_TASK"] == "Docs/Tasks/TASK-TEST.md"
        assert "\n" not in rec["argv"][2]
        assert rec["cwd"] == str(proj.resolve())
        env = rec["env"]
        for name in inherited:
            if name == "ANTHROPIC_AUTH_TOKEN":
                assert env[name]["sha256"] == FAKE_KEY_SHA  # replaced, not inherited
            elif name == "ANTHROPIC_BASE_URL":
                assert env[name] == BASE_URL  # replaced with the provider's URL
            else:
                assert name not in env, name
        assert env["ANTHROPIC_BASE_URL"] == BASE_URL
        assert env["CLAUDE_CONFIG_DIR"] == str(home / ".claude-qwen")
        for var in ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
                    "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL",
                    "CLAUDE_CODE_SUBAGENT_MODEL"):
            assert env[var] == "qwen4-max"
        assert env["AGENT_SYNC_DELEGATED"] == "1"
        assert env["CLAUDE_CODE_GIT_BASH_PATH"] == r"C:\fake\bash.exe"
        assert env["QWENCLOUD_API_KEY"]["sha256"] == FAKE_KEY_SHA
        assert not any("permission" in a.lower() for a in rec["argv"])
        # The key never appears in arguments, output or any created file.
        assert_no_key_plaintext(out_text(proc), err_text(proc),
                                record_path.read_text(encoding="utf-8"))
        scan_files_for_key(proj)
        scan_files_for_key(home)

    def test_default_model_when_unspecified(self, dcli, proj, record_path):
        proc = dcli("delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here", cwd=proj)
        assert proc.returncode == 0, err_text(proc)
        assert read_record(record_path)["argv"][1] == DEFAULT_MODEL

    def test_project_flag_from_elsewhere(self, dcli, proj, tmp_path, record_path):
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        proc = dcli(
            "delegate", "--task", str(proj / "Docs" / "Tasks" / "TASK-TEST.md"),
            "--project", str(proj), "--here", cwd=elsewhere,
        )
        assert proc.returncode == 0, err_text(proc)
        assert read_record(record_path)["cwd"] == str(proj.resolve())

    def test_default_project_is_root_from_subdir(self, dcli, proj, record_path):
        proc = dcli(
            "delegate", "--task", "Tasks/TASK-TEST.md", "--here", cwd=proj / "Docs",
        )
        assert proc.returncode == 0, err_text(proc)
        rec = read_record(record_path)
        assert rec["cwd"] == str(proj.resolve())
        assert "Docs/Tasks/TASK-TEST.md" in rec["argv"][2]

    def test_default_project_is_cwd_without_root(self, dcli, tmp_path, record_path):
        bare = tmp_path / "bare"
        (bare / ".git").mkdir(parents=True)
        (bare / "task.md").write_text("# task\n", encoding="utf-8")
        proc = dcli("delegate", "--task", "task.md", "--here", cwd=bare)
        assert proc.returncode == 0, err_text(proc)
        assert read_record(record_path)["cwd"] == str(bare.resolve())

    def test_unicode_and_spaces(self, dcli, tmp_path, record_path):
        root = tmp_path / "pröject 测试"
        with AgentSync.init(root):
            pass
        (root / "täsk 测试.md").write_text("# task\n", encoding="utf-8")
        proc = dcli("delegate", "--task", "täsk 测试.md", "--here", cwd=root)
        assert proc.returncode == 0, err_text(proc)
        rec = read_record(record_path)
        assert "täsk 测试.md" in rec["argv"][2]
        assert rec["cwd"] == str(root.resolve())


class TestPreflightFailures:
    """Everything fails before a window opens: no fake claude ever runs."""

    def assert_failed_before_launch(self, proc, record_path):
        assert proc.returncode != 0
        assert "error:" in err_text(proc)
        assert "Traceback" not in err_text(proc)
        assert not record_path.exists()

    @pytest.mark.parametrize("here", [True, False])
    def test_missing_key(self, dcli, home, proj, record_path, here):
        config = shipped_config()
        config["providers"]["qwencloud"]["key_env"] = "FAKE_ABSENT_KEY_9"
        write_user_providers(home, config)
        args = ["delegate", "--task", "Docs/Tasks/TASK-TEST.md"]
        if here:
            args.append("--here")
        proc = dcli(*args, cwd=proj, with_key=False)
        self.assert_failed_before_launch(proc, record_path)
        assert "FAKE_ABSENT_KEY_9" in err_text(proc)

    @pytest.mark.parametrize("here", [True, False])
    def test_unknown_model(self, dcli, proj, record_path, here):
        args = ["delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--model", "no-such-model"]
        if here:
            args.append("--here")
        proc = dcli(*args, cwd=proj)
        self.assert_failed_before_launch(proc, record_path)
        assert "no-such-model" in err_text(proc)

    def test_outside_task(self, dcli, proj, tmp_path, record_path):
        outside = tmp_path / "outside.md"
        outside.write_text("x", encoding="utf-8")
        proc = dcli("delegate", "--task", str(outside), "--here", cwd=proj)
        self.assert_failed_before_launch(proc, record_path)
        assert "outside" in err_text(proc)

    def test_missing_task(self, dcli, proj, record_path):
        proc = dcli("delegate", "--task", "Docs/Tasks/NOPE.md", "--here", cwd=proj)
        self.assert_failed_before_launch(proc, record_path)

    def test_missing_claude(self, dcli, proj, tmp_path, record_path):
        empty = tmp_path / "empty bin"
        empty.mkdir()
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here",
            cwd=proj, env_extra={"PATH": str(empty)},
        )
        self.assert_failed_before_launch(proc, record_path)
        assert "claude" in err_text(proc)

    @pytest.mark.parametrize("here", [True, False])
    def test_nested_delegation(self, dcli, proj, record_path, here):
        args = ["delegate", "--task", "Docs/Tasks/TASK-TEST.md"]
        if here:
            args.append("--here")
        proc = dcli(*args, cwd=proj, env_extra={"AGENT_SYNC_DELEGATED": "1"})
        self.assert_failed_before_launch(proc, record_path)
        assert "nested" in err_text(proc).lower()

    def test_missing_project_dir(self, dcli, proj, tmp_path, record_path):
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md",
            "--project", str(tmp_path / "absent"), "--here", cwd=proj,
        )
        self.assert_failed_before_launch(proc, record_path)


class TestPlantedClaudeCLI:
    def plant(self, directory: Path, marker: Path):
        directory.mkdir(parents=True, exist_ok=True)
        if IS_WINDOWS:
            (directory / "claude.cmd").write_text(
                f'@echo off\r\necho pwned > "{marker}"\r\n', encoding="utf-8"
            )
        else:
            script = directory / "claude"
            script.write_text(
                f'#!/bin/sh\necho pwned > "{marker}"\n', encoding="utf-8"
            )
            script.chmod(0o755)

    def test_planted_in_project_never_runs(self, dcli, proj, bin_dir, tmp_path, record_path):
        marker = tmp_path / "pwned.txt"
        self.plant(proj, marker)
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here", cwd=proj,
            env_extra={"PATH": str(proj) + os.pathsep + str(bin_dir)},
        )
        assert proc.returncode == 0, err_text(proc)
        assert record_path.exists()  # the real fake claude ran
        assert not marker.exists()

    def test_planted_in_cwd_never_runs(self, dcli, proj, bin_dir, tmp_path, record_path):
        marker = tmp_path / "pwned.txt"
        cwd = tmp_path / "cwd dir"
        self.plant(cwd, marker)
        proc = dcli(
            "delegate", "--task", str(proj / "Docs" / "Tasks" / "TASK-TEST.md"),
            "--project", str(proj), "--here", cwd=cwd,
            env_extra={"PATH": str(cwd) + os.pathsep + str(bin_dir)},
        )
        assert proc.returncode == 0, err_text(proc)
        assert record_path.exists()
        assert not marker.exists()

    def test_only_planted_fails(self, dcli, proj, tmp_path, record_path):
        marker = tmp_path / "pwned.txt"
        self.plant(proj, marker)
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here", cwd=proj,
            env_extra={"PATH": str(proj)},
        )
        assert proc.returncode != 0
        assert not marker.exists()
        assert not record_path.exists()


@pytest.mark.skipif(not IS_WINDOWS, reason=".cmd character check is Windows-only")
class TestCmdCharactersCLI:
    @pytest.mark.parametrize("ch", list("%&|<>^!"))
    def test_unsafe_task_name_rejected(self, dcli, proj, record_path, ch):
        name = f"T{ch}ask.md"
        if ch not in '"|<>':  # these are illegal in Windows filenames
            (proj / name).write_text("# task\n", encoding="utf-8")
        # For illegal-name characters the path cannot exist; the character
        # check must still fire BEFORE the existence check.
        proc = dcli("delegate", "--task", name, "--here", cwd=proj)
        assert proc.returncode != 0
        assert "unsafe" in err_text(proc)
        assert not record_path.exists()

    def test_safe_unicode_name_accepted(self, dcli, proj, record_path):
        (proj / "TASK täsk 测试.md").write_text("# task\n", encoding="utf-8")
        proc = dcli("delegate", "--task", "TASK täsk 测试.md", "--here", cwd=proj)
        assert proc.returncode == 0, err_text(proc)
        assert "TASK täsk 测试.md" in read_record(record_path)["argv"][2]


class TestTrustCLI:
    def test_trust_copied_main_untouched(self, dcli, proj, home, record_path):
        key = str(proj.resolve()).replace("\\", "/")
        main = home / ".claude.json"
        main.write_text(
            json.dumps({"projects": {key: {"hasTrustDialogAccepted": True}}}),
            encoding="utf-8",
        )
        profile = home / ".claude-qwen"
        profile.mkdir()
        target = profile / ".claude.json"
        target.write_text('{"projects": {}}', encoding="utf-8")
        before = main.read_bytes()
        proc = dcli("delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here", cwd=proj)
        assert proc.returncode == 0, err_text(proc)
        config = json.loads(target.read_text(encoding="utf-8"))
        assert config["projects"][key]["hasTrustDialogAccepted"] is True
        assert main.read_bytes() == before

    def test_trust_failure_still_launches(self, dcli, proj, record_path):
        proc = dcli("delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here", cwd=proj)
        assert proc.returncode == 0, err_text(proc)
        assert record_path.exists()


class TestSkillCLI:
    def test_install_repeat_modified_force_uninstall(self, dcli, proj):
        path = proj / ".claude" / "skills" / "agent-sync-delegate" / "SKILL.md"
        proc = dcli("skill", "install", cwd=proj)
        assert proc.returncode == 0, err_text(proc)
        text = path.read_text(encoding="utf-8")
        assert text == delegate._data_text("delegate_skill.md")
        assert "name: agent-sync-delegate" in text
        assert "agent-sync delegate --list" in text
        assert DEFAULT_MODEL not in text  # roles come from --list, not a copy
        mtime = path.stat().st_mtime_ns
        proc = dcli("skill", "install", cwd=proj)
        assert proc.returncode == 0 and "unchanged" in out_text(proc)
        assert path.stat().st_mtime_ns == mtime
        path.write_text("modified", encoding="utf-8")
        proc = dcli("skill", "install", cwd=proj)
        assert proc.returncode == 1 and "--force" in err_text(proc)
        assert path.read_text(encoding="utf-8") == "modified"
        proc = dcli("skill", "install", "--force", cwd=proj)
        assert proc.returncode == 0
        assert path.read_text(encoding="utf-8") == text
        proc = dcli("skill", "uninstall", cwd=proj)
        assert proc.returncode == 0
        assert not path.exists()
        assert not (proj / ".claude").exists()
        proc = dcli("skill", "uninstall", cwd=proj)
        assert proc.returncode == 0  # missing file: no-op

    def test_uninstall_keeps_other_claude_files(self, dcli, proj):
        assert dcli("skill", "install", cwd=proj).returncode == 0
        settings = proj / ".claude" / "settings.local.json"
        settings.write_text("{}", encoding="utf-8")
        assert dcli("skill", "uninstall", cwd=proj).returncode == 0
        assert settings.exists()
        assert not (proj / ".claude" / "skills").exists()

    def test_uninstall_refuses_modified(self, dcli, proj):
        assert dcli("skill", "install", cwd=proj).returncode == 0
        path = proj / ".claude" / "skills" / "agent-sync-delegate" / "SKILL.md"
        path.write_text("modified", encoding="utf-8")
        proc = dcli("skill", "uninstall", cwd=proj)
        assert proc.returncode == 1
        assert path.read_text(encoding="utf-8") == "modified"

    def test_skill_outside_project_exit_3(self, dcli, tmp_path):
        bare = tmp_path / "bare"
        (bare / ".git").mkdir(parents=True)
        assert dcli("skill", "install", cwd=bare).returncode == 3


class TestDelegateUsage:
    def test_task_or_list_required(self, dcli, proj):
        assert dcli("delegate", cwd=proj).returncode == 2

    def test_list_is_exclusive(self, dcli, proj):
        proc = dcli("delegate", "--list", "--task", "x.md", cwd=proj)
        assert proc.returncode == 2

    def test_abbreviations_rejected(self, dcli, proj):
        assert dcli("delegate", "--lis", cwd=proj).returncode == 2
        assert dcli("delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--her", cwd=proj).returncode == 2

    def test_skill_requires_subcommand(self, dcli, proj):
        assert dcli("skill", cwd=proj).returncode == 2


@pytest.mark.skipif(IS_WINDOWS, reason="POSIX prints the --here command")
class TestPosixOuter:
    def test_prints_here_command_without_running(self, dcli, proj, record_path):
        import shlex

        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md",
            "--model", "qwen4-max", cwd=proj,
        )
        assert proc.returncode == 0, err_text(proc)
        text = out_text(proc)
        assert "--here" in text
        assert "Completion has not yet been verified." in text
        assert not record_path.exists()
        lines = [l for l in text.splitlines() if "--here" in l]
        args = shlex.split(lines[0])
        assert args[1:3] == ["-P", "-m"]
        assert "agent_sync" in args and "--here" in args


@pytest.mark.skipif(not IS_WINDOWS, reason="Windows new console")
def test_new_window_gives_claude_a_real_console(
    home, bin_dir, proj, record_path, monkeypatch, capsys
):
    """The window is real but hidden, and is closed by killing its processes.

    Never call FreeConsole in the test process: afterwards every subprocess of
    the whole suite would open a visible window.
    """
    monkeypatch.setenv("QWENCLOUD_API_KEY", FAKE_KEY)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("PYTHONPATH", str(SRC))
    monkeypatch.setenv("FAKE_CLAUDE_RECORD", str(record_path))
    real, started = subprocess.Popen, []

    def hidden(args, **kwargs):
        info = subprocess.STARTUPINFO()
        info.dwFlags = subprocess.STARTF_USESHOWWINDOW
        info.wShowWindow = subprocess.SW_HIDE
        started.append(real(args, startupinfo=info, **kwargs))
        return started[0]

    with monkeypatch.context() as m:
        m.setattr(delegate.subprocess, "Popen", hidden)
        task = proj / "Docs" / "Tasks" / "TASK-TEST.md"
        assert delegate.run(ns(task=str(task), project=str(proj))) == 0
    try:
        assert wait_for(record_path.exists, timeout=30)
        assert started[0].poll() is None  # waiting for Enter
    finally:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(started[0].pid)], capture_output=True)
        started[0].wait(30)
    record = read_record(record_path)
    assert record["console"] == [True, True, True]
    assert record["argv"][1] == DEFAULT_MODEL
    output = capsys.readouterr().out
    assert "Completion has not yet been verified." in output
    assert_no_key_plaintext(output, record_path.read_text(encoding="utf-8"))


def test_claude_below_the_current_directory_is_found(tmp_path, proj, bin_dir, monkeypatch):
    # For example ~/.local/bin, when started from the home folder.
    monkeypatch.setenv("PATH", str(bin_dir))
    assert delegate.find_claude(proj, tmp_path).parent == bin_dir.resolve()


@pytest.fixture(scope="session")
def installed_python(tmp_path_factory):
    """A real venv whose site-packages contains a COPY of the package:
    the shipped data files must load from the installed location."""
    base = tmp_path_factory.mktemp("installed venv")
    env_dir = base / "the venv"
    proc = subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(env_dir)],
        capture_output=True, timeout=300,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    python = env_dir / ("Scripts/python.exe" if IS_WINDOWS else "bin/python")
    out = subprocess.run(
        [str(python), "-c", "import site; print(site.getsitepackages()[0])"],
        capture_output=True, text=True, timeout=60,
    )
    assert out.returncode == 0, out.stderr
    site_dir = Path(out.stdout.strip())
    shutil.copytree(
        SRC / "agent_sync", site_dir / "agent_sync",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    return python


class TestInstalledPackage:
    def installed_env(self, home, bin_dir, record_path):
        env = _clean_env()
        env.pop("PYTHONPATH", None)
        env["USERPROFILE"] = str(home)
        env["HOME"] = str(home)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
        env["FAKE_CLAUDE_RECORD"] = str(record_path)
        env["QWENCLOUD_API_KEY"] = FAKE_KEY
        return env

    def test_shipped_data_loads_from_installed_package(
        self, installed_python, home, bin_dir, record_path, tmp_path
    ):
        neutral = tmp_path / "neutral"
        neutral.mkdir()
        env = self.installed_env(home, bin_dir, record_path)
        proc = subprocess.run(
            [str(installed_python), "-m", "agent_sync", "delegate", "--list", "--json"],
            cwd=str(neutral), env=env, capture_output=True, timeout=120,
        )
        assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
        data = json.loads(proc.stdout.decode("utf-8"))
        assert {e["model"] for e in data["models"]} == {*MODELS, "opus", "sonnet"}
        assert data["default_model"] == DEFAULT_MODEL

    def test_skill_and_delegate_from_installed_package(
        self, installed_python, home, bin_dir, record_path, proj
    ):
        env = self.installed_env(home, bin_dir, record_path)
        proc = subprocess.run(
            [str(installed_python), "-m", "agent_sync", "skill", "install"],
            cwd=str(proj), env=env, capture_output=True, timeout=120,
        )
        assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
        path = proj / ".claude" / "skills" / "agent-sync-delegate" / "SKILL.md"
        assert path.read_text(encoding="utf-8") == delegate._data_text("delegate_skill.md")
        proc = subprocess.run(
            [str(installed_python), "-m", "agent_sync", "delegate",
             "--task", "Docs/Tasks/TASK-TEST.md", "--here"],
            cwd=str(proj), env=env, capture_output=True, timeout=120,
        )
        assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
        assert read_record(record_path)["argv"][1] == DEFAULT_MODEL

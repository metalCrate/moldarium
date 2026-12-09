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
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent_sync import completion, delegate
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
                delegation=None, unattended=False)
    base.update(kwargs)
    return argparse.Namespace(**base)


def write_trust(home, folder, *, profile=".claude-qwen", trusted=True, sig=False):
    """Record exact-folder trust in a fake user's Claude profile. profile=None
    writes the main ~/.claude.json. Returns the config path written."""
    key = str(Path(folder).resolve()).replace("\\", "/")
    if profile is None:
        path = Path(home) / ".claude.json"
    else:
        path = Path(home) / profile / ".claude.json"
        path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"projects": {key: {"hasTrustDialogAccepted": trusted}}}),
        encoding="utf-8-sig" if sig else "utf-8",
    )
    return path


class TestProviderValidation:
    def test_shipped_loads_with_tiered_routes(self, home):
        config = delegate.load_providers()
        assert config["default_model"] == DEFAULT_MODEL
        assert config["default_route"] == "flash-t1"
        assert set(config["providers"]) == {"qwencloud", "openai", "google", "claude"}
        assert config["max_sessions"] == {"qwencloud": 3}
        prov = config["providers"]["qwencloud"]
        assert prov["base_url"] == BASE_URL
        assert set(prov["models"]) == set(MODELS)
        routes = config["routes"]
        avail = {rid for rid, r in routes.items() if r["available"]}
        assert avail == {"flash-t1", "qwen-t2"}
        unavail = {rid for rid, r in routes.items() if not r["available"]}
        assert unavail == {
            "glm-review", "sol-t2", "hydrogen-t2", "neon-t3", "sol-t3",
            "neon-t4", "astra-t4", "opus-t3", "sonnet-t2",
        }
        for rid in unavail - {"glm-review"}:  # switched off without a reason
            assert routes[rid]["unavailable_reason"]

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
        assert set(loaded["providers"]) == {"qwencloud", "openai", "google", "claude"}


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

    def test_third_party_env_drops_secrets(self, monkeypatch, home):
        for k in ("GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY", "OTHER_API_KEY",
                  "MY_PASSWORD", "QWENCLOUD_API_KEY"):
            monkeypatch.setenv(k, "leak")
        monkeypatch.setenv("PATH", "keep-path")
        monkeypatch.setenv("AUTHOR_NAME", "keep")
        provider = {"base_url": BASE_URL, "profile": "~/.claude-qwen",
                    "key_env": "QWENCLOUD_API_KEY"}
        env = delegate.build_claude_env(provider, "qwen4-max", FAKE_KEY)
        assert env["QWENCLOUD_API_KEY"] == "leak"  # the route's own key
        for k in ("GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY", "OTHER_API_KEY",
                  "MY_PASSWORD"):
            assert k not in env
        assert env["PATH"] == "keep-path"
        assert env["AUTHOR_NAME"] == "keep"
        native = delegate.build_claude_env({"native": True}, "opus", None)
        assert native["GITHUB_TOKEN"] == "leak"
        # The user's own main session keeps its environment.
        main = delegate.build_claude_env(provider, "qwen4-max", FAKE_KEY, delegated=False)
        assert main["GITHUB_TOKEN"] == "leak"

    def test_secret_filter_names(self):
        leak = ("PGPASSWORD", "MYSQL_PWD", "DB_PASS", "KAGGLE_KEY", "CI_JOB_JWT",
                "HTTP_AUTHORIZATION", "GIT_CONFIG_VALUE_0", "AWS_SESSION_TOKEN",
                "GITHUB_TOKEN")
        keep = ("PATH", "AUTHORITY", "AUTHOR_NAME", "SSH_AUTH_SOCK", "GPG_TTY",
                "AWS_PROFILE", "AWS_REGION", "GOOGLE_CLOUD_PROJECT", "HTTPS_PROXY",
                "KEYBOARD", "PASSENGER", "SYSTEMROOT")
        for name in leak:
            assert delegate._is_secret_name(name), name
        for name in keep:
            assert not delegate._is_secret_name(name), name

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
        assert "do not delegate recursively" in prompt
        assert "Ask before exceeding the approved scope." in prompt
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
        write_trust(home, proj)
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
        assert argv[argv.index("--model") + 1] == "qwen-t2"  # the route ID
        assert argv[argv.index("--effort") + 1] == "high"
        assert argv[argv.index("--project") + 1] == str(proj.resolve())
        kwargs = captured["kwargs"]
        assert kwargs["creationflags"] == subprocess.CREATE_NEW_CONSOLE
        assert not {"stdin", "stdout", "stderr"} & set(kwargs)
        assert kwargs["env"][delegate.WINDOW_ENV] == "1"
        assert kwargs["cwd"] == str(proj.resolve())
        assert FAKE_KEY not in json.dumps(captured["args"])

    def test_here_reads_window_marker(self, home, proj, monkeypatch):
        write_trust(home, proj)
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
        for model in MODELS:
            assert model in text
        for rid in ("flash-t1", "qwen-t2", "glm-review", "sol-t2", "neon-t3", "astra-t4"):
            assert rid in text
        assert f"flash-t1 ({DEFAULT_MODEL}) (default)" in text
        assert "[T1]" in text and "[T2]" in text and "[T3]" in text and "[T4]" in text
        assert "[UNAVAILABLE:" in text
        assert "QWENCLOUD_API_KEY: set" in text
        assert_no_key_plaintext(text, err_text(proc))

    def test_list_json(self, dcli, proj):
        proc = dcli("delegate", "--list", "--json", cwd=proj)
        assert proc.returncode == 0, err_text(proc)
        data = json.loads(out_text(proc))
        assert data["default_model"] == DEFAULT_MODEL
        assert data["default_route"] == "flash-t1"
        by_route = {e["route"]: e for e in data["models"]}
        assert set(by_route) == {
            "flash-t1", "qwen-t2", "glm-review",
            "sol-t2", "hydrogen-t2", "neon-t3", "sol-t3",
            "neon-t4", "astra-t4", "opus-t3", "sonnet-t2",
        }
        assert by_route["glm-review"]["available"] is False
        for rid in ("flash-t1", "qwen-t2"):
            entry = by_route[rid]
            assert entry["available"] is True
            assert entry["unavailable_reason"] is None
            assert entry["provider"] == "qwencloud"
            assert entry["runner"] == "claude"
            assert entry["key_env"] == "QWENCLOUD_API_KEY"
            assert entry["key_set"] is True
            assert entry["tasks"] == entry["role"]
            assert entry["default"] == (rid == "flash-t1")
        for rid in ("sol-t2", "hydrogen-t2", "neon-t3", "astra-t4", "opus-t3", "sonnet-t2"):
            assert by_route[rid]["available"] is False
            assert by_route[rid]["unavailable_reason"]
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
            "--model", "qwen4-max", "--here", "--interactive",
            cwd=proj, env_extra=inherited,
        )
        assert proc.returncode == 0, err_text(proc)
        rec = read_record(record_path)
        prompt = (
            delegate.PROMPT_TEMPLATE.format(task="Docs/Tasks/TASK-TEST.md")
            + delegate.INTERACTIVE_SCOPE_CLAUSE
            # TASK-046: the qwen4-max route (qwen-t2) is tier 2, so the
            # launch prompt carries the T1-T2 stepwise clause.
            + delegate.tier_clause(2)
            + delegate.FINISH_PROMPT
        )
        argv = list(rec["argv"])
        # TASK-045: a launch-time session ID sits before --allowedTools.
        at = argv.index("--session-id")
        assert re.fullmatch(
            r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", argv[at + 1]
        )
        del argv[at:at + 2]
        assert argv == [
            "--model", "qwen4-max", "--effort", "high", prompt,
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

    def test_default_model_when_unspecified(self, dcli, home, proj, record_path):
        write_trust(home, proj)
        proc = dcli("delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here", cwd=proj)
        assert proc.returncode == 0, err_text(proc)
        assert read_record(record_path)["argv"][1] == DEFAULT_MODEL

    def test_project_flag_from_elsewhere(self, dcli, home, proj, tmp_path, record_path):
        write_trust(home, proj)
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        proc = dcli(
            "delegate", "--task", str(proj / "Docs" / "Tasks" / "TASK-TEST.md"),
            "--project", str(proj), "--here", cwd=elsewhere,
        )
        assert proc.returncode == 0, err_text(proc)
        assert read_record(record_path)["cwd"] == str(proj.resolve())

    def test_default_project_is_root_from_subdir(self, dcli, home, proj, record_path):
        write_trust(home, proj)
        proc = dcli(
            "delegate", "--task", "Tasks/TASK-TEST.md", "--here", cwd=proj / "Docs",
        )
        assert proc.returncode == 0, err_text(proc)
        rec = read_record(record_path)
        assert rec["cwd"] == str(proj.resolve())
        prompt = rec["argv"][rec["argv"].index("-p") + 1]
        assert "Docs/Tasks/TASK-TEST.md" in prompt

    def test_default_project_is_cwd_without_root(self, dcli, home, tmp_path, record_path):
        bare = tmp_path / "bare"
        (bare / ".git").mkdir(parents=True)
        (bare / "task.md").write_text("# task\n", encoding="utf-8")
        write_trust(home, bare)
        proc = dcli("delegate", "--task", "task.md", "--here", cwd=bare)
        assert proc.returncode == 0, err_text(proc)
        assert read_record(record_path)["cwd"] == str(bare.resolve())

    def test_unicode_and_spaces(self, dcli, home, tmp_path, record_path):
        root = tmp_path / "pröject 测试"
        with AgentSync.init(root):
            pass
        write_trust(home, root)
        (root / "täsk 测试.md").write_text("# task\n", encoding="utf-8")
        proc = dcli("delegate", "--task", "täsk 测试.md", "--here", cwd=root)
        assert proc.returncode == 0, err_text(proc)
        rec = read_record(record_path)
        prompt = rec["argv"][rec["argv"].index("-p") + 1]
        assert "täsk 测试.md" in prompt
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

    def test_planted_in_project_never_runs(self, dcli, home, proj, bin_dir, tmp_path, record_path):
        write_trust(home, proj)
        marker = tmp_path / "pwned.txt"
        self.plant(proj, marker)
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here", cwd=proj,
            env_extra={"PATH": str(proj) + os.pathsep + str(bin_dir)},
        )
        assert proc.returncode == 0, err_text(proc)
        assert record_path.exists()  # the real fake claude ran
        assert not marker.exists()

    def test_planted_in_cwd_never_runs(self, dcli, home, proj, bin_dir, tmp_path, record_path):
        write_trust(home, proj)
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

    def test_safe_unicode_name_accepted(self, dcli, home, proj, record_path):
        write_trust(home, proj)
        (proj / "TASK täsk 测试.md").write_text("# task\n", encoding="utf-8")
        proc = dcli("delegate", "--task", "TASK täsk 测试.md", "--here", cwd=proj)
        assert proc.returncode == 0, err_text(proc)
        argv = read_record(record_path)["argv"]
        assert "TASK täsk 测试.md" in argv[argv.index("-p") + 1]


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
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here", "--interactive",
            cwd=proj,
        )
        assert proc.returncode == 0, err_text(proc)
        config = json.loads(target.read_text(encoding="utf-8"))
        assert config["projects"][key]["hasTrustDialogAccepted"] is True
        assert main.read_bytes() == before

    def test_trust_failure_still_launches(self, dcli, proj, record_path):
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here", "--interactive",
            cwd=proj,
        )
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
    def test_prints_here_command_without_running(self, dcli, home, proj, record_path):
        import shlex

        write_trust(home, proj)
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
    write_trust(home, proj)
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
        assert delegate.run(ns(task=str(task), project=str(proj), interactive=True)) == 0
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
        assert {e["model"] for e in data["models"]} >= {*MODELS, "opus", "sonnet", "gpt-6.2-sol", "gemini-4-neon"}
        assert data["default_model"] == DEFAULT_MODEL

    def test_skill_and_delegate_from_installed_package(
        self, installed_python, home, bin_dir, record_path, proj
    ):
        write_trust(home, proj)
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


# ---------------------------------------------------------------------------
# Opt-in console auto-close (TASK-016; TASK-013 phase 1)
# ---------------------------------------------------------------------------

AUTO_CLOSE_ID = "0123456789ab"


def publish_report(proj, delegation=AUTO_CLOSE_ID):
    with AgentSync.open(proj) as sync:
        return sync.publish_event({
            "type": "task_completed", "summary": "done",
            "references": [f"delegation:{delegation}"],
        }).event


class TestAutoCloseDecision:
    @pytest.mark.parametrize("exit_code,has_report,opted_in,is_window,expected", [
        (0, True, True, True, True),      # the only eligible case
        (0, True, False, True, False),    # explicitly disabled
        (0, True, True, False, False),    # manual terminal
        (0, False, True, True, False),    # no report
        (1, True, True, True, False),     # error exit, even with a report
        (-1, True, True, True, False),
        (2, False, True, True, False),
        (None, True, True, True, False),  # exception: no exit code at all
    ])
    def test_decision_table(self, monkeypatch, exit_code, has_report,
                            opted_in, is_window, expected):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", True)
        assert delegate.may_skip_pause(
            exit_code, has_report, opted_in, is_window
        ) is expected

    def test_posix_never_closes(self, monkeypatch):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)
        assert delegate.may_skip_pause(0, True, True, True) is False


class TestRunHereAutoClose:
    @pytest.fixture
    def fake_popen(self, monkeypatch):
        real_popen = subprocess.Popen

        class FakeProc:
            code = 0
            exc = None
            calls = []

            def __init__(self, args, **kwargs):
                self.args = args
                FakeProc.calls.append(self)

            def wait(self):
                if FakeProc.exc is not None:
                    raise FakeProc.exc
                return FakeProc.code

        def selective(args, **kwargs):
            # Only claude is faked; real subprocesses (e.g. git for the
            # database path) must keep working while Popen is patched.
            if args and Path(str(args[0])).name.lower().startswith("claude"):
                return FakeProc(args, **kwargs)
            return real_popen(args, **kwargs)

        FakeProc.calls = []
        monkeypatch.setattr(delegate.subprocess, "Popen", selective)
        return FakeProc

    def provider(self):
        return {"base_url": BASE_URL, "profile": "~/.claude-qwen",
                "key_env": "QWENCLOUD_API_KEY"}

    def run(self, proj, **kwargs):
        options = dict(pause=True, delegation=AUTO_CLOSE_ID, close_on_finish=True)
        options.update(kwargs)
        return delegate.run_here(
            "Docs/Tasks/TASK-TEST.md", "qwen4-max", self.provider(), FAKE_KEY,
            Path("C:/fake/claude.exe"), proj, **options,
        )

    def test_report_and_clean_exit_skips_pause(self, home, proj, monkeypatch,
                                               capsys, fake_popen):
        publish_report(proj)
        stdin = io.StringIO("rest")
        monkeypatch.setattr(sys, "stdin", stdin)
        assert self.run(proj) == 0
        assert stdin.tell() == 0  # never waited for Enter
        assert "Press Enter to close this window." not in capsys.readouterr().out

    def test_error_exit_keeps_pause_even_with_report(self, home, proj, monkeypatch,
                                                     capsys, fake_popen):
        publish_report(proj)
        fake_popen.code = 1
        stdin = io.StringIO("\nrest")
        monkeypatch.setattr(sys, "stdin", stdin)
        assert self.run(proj) == 1
        assert stdin.read() == "rest"
        assert "Press Enter to close this window." in capsys.readouterr().out

    def test_missing_report_keeps_pause(self, home, proj, monkeypatch,
                                        capsys, fake_popen):
        stdin = io.StringIO("\nrest")
        monkeypatch.setattr(sys, "stdin", stdin)
        assert self.run(proj) == 0
        assert stdin.read() == "rest"
        assert "Press Enter to close this window." in capsys.readouterr().out

    def test_other_delegations_report_keeps_pause(self, home, proj, monkeypatch,
                                                  capsys, fake_popen):
        publish_report(proj, "ffffffffffff")
        stdin = io.StringIO("\nrest")
        monkeypatch.setattr(sys, "stdin", stdin)
        assert self.run(proj) == 0
        assert stdin.read() == "rest"
        assert "Press Enter to close this window." in capsys.readouterr().out

    def test_disabled_optin_keeps_pause(self, home, proj, monkeypatch,
                                        capsys, fake_popen):
        publish_report(proj)
        stdin = io.StringIO("\nrest")
        monkeypatch.setattr(sys, "stdin", stdin)
        assert self.run(proj, close_on_finish=False) == 0
        assert stdin.read() == "rest"
        assert "Press Enter to close this window." in capsys.readouterr().out

    def test_lookup_failure_keeps_pause_and_exit_code(self, home, proj, monkeypatch,
                                                      capsys, fake_popen):
        publish_report(proj)

        def locked(root, delegation):
            raise OSError("database is locked")

        monkeypatch.setattr(delegate.completion, "find_report", locked)
        stdin = io.StringIO("\nrest")
        monkeypatch.setattr(sys, "stdin", stdin)
        assert self.run(proj) == 0  # original exit code preserved
        assert stdin.read() == "rest"
        out = capsys.readouterr().out
        assert "Completion report not checked" in out
        assert "database is locked" in out
        assert "Press Enter to close this window." in out

    def test_exception_keeps_pause_and_propagates(self, home, proj, monkeypatch,
                                                  capsys, fake_popen):
        publish_report(proj)
        fake_popen.exc = RuntimeError("boom")
        stdin = io.StringIO("\nrest")
        monkeypatch.setattr(sys, "stdin", stdin)
        with pytest.raises(RuntimeError, match="boom"):
            self.run(proj)
        assert stdin.read() == "rest"  # the pause still happened
        assert "Press Enter to close this window." in capsys.readouterr().out

    def test_posix_keeps_pause(self, home, proj, monkeypatch, capsys, fake_popen):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)
        publish_report(proj)
        stdin = io.StringIO("\nrest")
        monkeypatch.setattr(sys, "stdin", stdin)
        assert self.run(proj) == 0
        assert stdin.read() == "rest"
        assert "Press Enter to close this window." in capsys.readouterr().out

    def test_manual_terminal_never_looks_up_a_report(self, home, proj, monkeypatch,
                                                     capsys, fake_popen):
        publish_report(proj)

        def forbidden(root, delegation):
            raise AssertionError("a manual terminal must not query the report")

        monkeypatch.setattr(delegate.completion, "find_report", forbidden)
        stdin = io.StringIO("rest")
        monkeypatch.setattr(sys, "stdin", stdin)
        assert self.run(proj, pause=False) == 0
        assert stdin.tell() == 0
        assert "Press Enter" not in capsys.readouterr().out

    def test_no_delegation_keeps_pause_without_lookup(self, home, proj, monkeypatch,
                                                      capsys, fake_popen):
        def forbidden(root, delegation):
            raise AssertionError("no delegation id: no report lookup")

        monkeypatch.setattr(delegate.completion, "find_report", forbidden)
        stdin = io.StringIO("\nrest")
        monkeypatch.setattr(sys, "stdin", stdin)
        assert self.run(proj, delegation=None) == 0
        assert stdin.read() == "rest"
        assert "Press Enter to close this window." in capsys.readouterr().out


class TestAutoCloseEnvWiring:
    def test_here_child_defaults_to_auto_close(self, home, proj, monkeypatch):
        write_trust(home, proj)
        monkeypatch.setenv("QWENCLOUD_API_KEY", FAKE_KEY)
        monkeypatch.setenv(delegate.WINDOW_ENV, "1")
        monkeypatch.setattr(
            delegate, "find_claude", lambda p, c: Path("C:/fake/claude.exe")
        )
        seen = {}

        def fake_run_here(*args, **kwargs):
            seen["pause"] = args[6]
            seen["close"] = kwargs.get("close_on_finish")
            return 0

        monkeypatch.setattr(delegate, "run_here", fake_run_here)
        task = proj / "Docs" / "Tasks" / "TASK-TEST.md"
        for value, expected in [("1", True), ("0", False), ("", False),
                                ("true", False)]:
            monkeypatch.setenv(delegate.CLOSE_ENV, value)
            assert delegate.run(ns(task=str(task), here=True, project=str(proj))) == 0
            assert seen["pause"] is True
            assert seen["close"] is expected
        monkeypatch.delenv(delegate.CLOSE_ENV)
        assert delegate.run(ns(task=str(task), here=True, project=str(proj))) == 0
        assert seen["close"] is True

    def _capture_launch(self, monkeypatch):
        captured = {}

        class FakeProc:
            def __init__(self, args, **kwargs):
                captured["args"] = args
                captured["kwargs"] = kwargs
                self.pid = 4242

        monkeypatch.setattr(delegate.subprocess, "Popen", FakeProc)
        return captured

    def test_cli_launch_forwards_optin_to_window(self, home, proj, monkeypatch):
        write_trust(home, proj)
        monkeypatch.setattr(delegate, "_IS_WINDOWS", True)
        monkeypatch.setenv("QWENCLOUD_API_KEY", FAKE_KEY)
        monkeypatch.setenv(delegate.CLOSE_ENV, "1")
        monkeypatch.setattr(
            delegate, "find_claude", lambda p, c: Path("C:/fake bin/claude.exe")
        )
        captured = self._capture_launch(monkeypatch)
        task = proj / "Docs" / "Tasks" / "TASK-TEST.md"
        assert delegate.run(ns(task=str(task), project=str(proj))) == 0
        env = captured["kwargs"]["env"]
        assert env[delegate.WINDOW_ENV] == "1"
        assert env[delegate.CLOSE_ENV] == "1"

    def test_mcp_delegate_forwards_optin_to_window(self, home, proj, monkeypatch):
        import threading

        from agent_sync import mcp_server

        write_trust(home, proj)
        monkeypatch.setattr(delegate, "_IS_WINDOWS", True)
        monkeypatch.setenv("QWENCLOUD_API_KEY", FAKE_KEY)
        monkeypatch.setenv(delegate.CLOSE_ENV, "1")
        monkeypatch.setattr(
            delegate, "find_claude", lambda p, c: Path("C:/fake bin/claude.exe")
        )
        captured = self._capture_launch(monkeypatch)
        task = proj / "Docs" / "Tasks" / "TASK-TEST.md"
        result = mcp_server._delegate(
            {"task": str(task), "model": None, "project": str(proj)},
            threading.Event(),
        )
        assert result["launched"] is True
        env = captured["kwargs"]["env"]
        assert env[delegate.WINDOW_ENV] == "1"
        assert env[delegate.CLOSE_ENV] == "1"

    def test_posix_launch_starts_nothing_even_opted_in(self, home, proj, monkeypatch,
                                                       capsys):
        write_trust(home, proj)
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)
        monkeypatch.setenv("QWENCLOUD_API_KEY", FAKE_KEY)
        monkeypatch.setenv(delegate.CLOSE_ENV, "1")
        monkeypatch.setattr(
            delegate, "find_claude", lambda p, c: Path("/bin/claude")
        )

        def no_popen(*args, **kwargs):
            raise AssertionError("nothing may start on POSIX")

        monkeypatch.setattr(delegate.subprocess, "Popen", no_popen)
        task = proj / "Docs" / "Tasks" / "TASK-TEST.md"
        assert delegate.run(ns(task=str(task), project=str(proj))) == 0
        assert "--here" in capsys.readouterr().out


class TestAutoCloseCLI:
    def window_env(self, **extra):
        env = {delegate.WINDOW_ENV: "1", delegate.CLOSE_ENV: "1"}
        env.update(extra)
        return env

    def test_window_child_with_report_skips_pause_by_default(self, dcli, home, proj, record_path):
        write_trust(home, proj)
        publish_report(proj)
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here",
            "--delegation", AUTO_CLOSE_ID,
            cwd=proj, env_extra={delegate.WINDOW_ENV: "1"}, input=b"",
        )
        assert proc.returncode == 0, err_text(proc)
        assert record_path.exists()
        assert "Press Enter to close this window." not in out_text(proc)

    def test_opt_out_keeps_pause(self, dcli, home, proj, record_path):
        write_trust(home, proj)
        publish_report(proj)
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here",
            "--delegation", AUTO_CLOSE_ID,
            cwd=proj, env_extra={delegate.WINDOW_ENV: "1", delegate.CLOSE_ENV: "0"},
            input=b"\n",
        )
        assert proc.returncode == 0, err_text(proc)
        assert "Press Enter to close this window." in out_text(proc)

    def test_missing_report_keeps_pause(self, dcli, home, proj, record_path):
        write_trust(home, proj)
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here",
            "--delegation", AUTO_CLOSE_ID,
            cwd=proj, env_extra=self.window_env(), input=b"\n",
        )
        assert proc.returncode == 0, err_text(proc)
        assert "Press Enter to close this window." in out_text(proc)

    def test_manual_terminal_ignores_optin(self, dcli, home, proj, record_path):
        write_trust(home, proj)
        publish_report(proj)
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here",
            "--delegation", AUTO_CLOSE_ID,
            cwd=proj, env_extra={delegate.CLOSE_ENV: "1"}, input=b"",
        )
        assert proc.returncode == 0, err_text(proc)
        assert "Press Enter to close this window." not in out_text(proc)

    def test_error_exit_keeps_pause(self, dcli, home, proj, tmp_path, record_path):
        write_trust(home, proj)
        publish_report(proj)
        failing = tmp_path / "failing bin"
        failing.mkdir()
        if IS_WINDOWS:
            (failing / "claude.cmd").write_text(
                "@echo off\r\nexit /b 1\r\n", encoding="utf-8"
            )
        else:
            script = failing / "claude"
            script.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            script.chmod(0o755)
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here",
            "--delegation", AUTO_CLOSE_ID,
            cwd=proj, env_extra=self.window_env(PATH=str(failing)), input=b"\n",
        )
        assert proc.returncode == 1
        assert "Press Enter to close this window." in out_text(proc)
        assert not record_path.exists()  # the recorder claude never ran

    def test_lookup_failure_keeps_pause_and_exit_code(self, dcli, home, proj, record_path):
        write_trust(home, proj)
        publish_report(proj)
        (proj / ".agent-sync" / "runtime" / "state.db").unlink()
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here",
            "--delegation", AUTO_CLOSE_ID,
            cwd=proj, env_extra=self.window_env(), input=b"\n",
        )
        assert proc.returncode == 0, err_text(proc)
        out = out_text(proc)
        assert "Completion report not checked" in out
        assert "Press Enter to close this window." in out


# ---------------------------------------------------------------------------
# Opt-in unattended delegation (TASK-020)
# ---------------------------------------------------------------------------

UNATTENDED_PROVIDER = {
    "base_url": BASE_URL, "profile": "~/.claude-qwen", "key_env": "QWENCLOUD_API_KEY",
}


class TestUnattendedOptIn:
    @pytest.mark.parametrize("flag,interactive,unatt_env,inter_env,expected", [
        (False, False, None, None, True),      # unattended default (D24)
        (False, False, "1", None, True),
        (False, False, "", None, True),
        (False, False, "true", None, True),
        (False, False, "yes", None, True),
        (False, False, "0", None, False),     # env opt-out
        (False, False, None, "1", False),     # env opt-out
        (False, False, "1", "1", False),      # explicit interactive env wins
        (False, True, None, None, False),     # --interactive flag
        (True, False, "0", None, True),       # --unattended overrides env=0
    ])
    def test_resolution(self, monkeypatch, flag, interactive, unatt_env, inter_env, expected):
        if unatt_env is None:
            monkeypatch.delenv(delegate.UNATTENDED_ENV, raising=False)
        else:
            monkeypatch.setenv(delegate.UNATTENDED_ENV, unatt_env)
        if inter_env is None:
            monkeypatch.delenv(delegate.INTERACTIVE_ENV, raising=False)
        else:
            monkeypatch.setenv(delegate.INTERACTIVE_ENV, inter_env)
        assert delegate.unattended_requested(flag, interactive=interactive) is expected

    @pytest.fixture
    def ready(self, home, proj, bin_dir, monkeypatch):
        monkeypatch.setenv("PATH", str(bin_dir))
        monkeypatch.setenv("QWENCLOUD_API_KEY", FAKE_KEY)
        monkeypatch.chdir(proj)
        return proj

    def test_prepare_shared_by_flag_and_env(self, ready, home, proj, monkeypatch):
        write_trust(home, proj)
        task = "Docs/Tasks/TASK-TEST.md"
        plan = delegate.prepare(task, "qwen4-max", str(proj))
        assert plan.unattended is True
        plan = delegate.prepare(task, "qwen4-max", str(proj), interactive=True)
        assert plan.unattended is False
        monkeypatch.setenv(delegate.INTERACTIVE_ENV, "1")
        plan = delegate.prepare(task, "qwen4-max", str(proj))
        assert plan.unattended is False
        monkeypatch.delenv(delegate.INTERACTIVE_ENV)
        monkeypatch.setenv(delegate.UNATTENDED_ENV, "0")
        plan = delegate.prepare(task, "qwen4-max", str(proj))
        assert plan.unattended is False

    def test_prepare_fails_closed_without_trust(self, ready, proj, monkeypatch):
        monkeypatch.setattr(delegate.subprocess, "Popen", pytest.fail)
        with pytest.raises(DelegationError, match="unattended"):
            delegate.prepare(
                "Docs/Tasks/TASK-TEST.md", "qwen4-max", str(proj)
            )

    def test_prepare_env_opt_in_fails_closed_without_trust(self, ready, proj, monkeypatch):
        monkeypatch.setenv(delegate.UNATTENDED_ENV, "1")
        monkeypatch.setattr(delegate.subprocess, "Popen", pytest.fail)
        with pytest.raises(DelegationError, match="unattended"):
            delegate.prepare("Docs/Tasks/TASK-TEST.md", "qwen4-max", str(proj))

    def test_prepare_rejects_main_only_trust_without_writing(self, ready, home, proj):
        main = write_trust(home, proj, profile=None)
        target = home / ".claude-qwen" / ".claude.json"
        target.parent.mkdir()
        target.write_text("{}", encoding="utf-8")
        before = main.read_bytes()
        with pytest.raises(DelegationError, match="not trusted"):
            delegate.prepare(
                "Docs/Tasks/TASK-TEST.md", "qwen4-max", str(proj), unattended=True
            )
        assert target.read_text(encoding="utf-8") == "{}"
        assert main.read_bytes() == before

    def test_interactive_prepare_never_requires_trust(self, ready, proj, monkeypatch):
        monkeypatch.setattr(delegate.subprocess, "Popen", pytest.fail)
        plan = delegate.prepare(
            "Docs/Tasks/TASK-TEST.md", "qwen4-max", str(proj), interactive=True
        )
        assert plan.unattended is False


class TestRequireFolderTrust:
    def provider(self):
        return dict(UNATTENDED_PROVIDER)

    def test_exact_trust_passes(self, home, proj):
        write_trust(home, proj)
        delegate.require_folder_trust(proj, self.provider())

    def test_parent_trust_does_not_cover_child(self, home, proj):
        write_trust(home, proj.parent)
        with pytest.raises(DelegationError, match="not trusted"):
            delegate.require_folder_trust(proj, self.provider())

    def test_child_trust_does_not_cover_parent(self, home, proj):
        write_trust(home, proj / "Docs")
        with pytest.raises(DelegationError, match="not trusted"):
            delegate.require_folder_trust(proj, self.provider())

    def test_missing_file_fails_closed(self, home, proj):
        with pytest.raises(DelegationError, match="cannot read"):
            delegate.require_folder_trust(proj, self.provider())

    def test_corrupt_json_fails_closed(self, home, proj):
        path = home / ".claude-qwen" / ".claude.json"
        path.parent.mkdir()
        path.write_text("{bad", encoding="utf-8")
        with pytest.raises(DelegationError, match="cannot read"):
            delegate.require_folder_trust(proj, self.provider())

    def test_invalid_encoding_fails_closed(self, home, proj):
        path = home / ".claude-qwen" / ".claude.json"
        path.parent.mkdir()
        path.write_bytes(b"\xff\xfe\x00bad")
        with pytest.raises(DelegationError, match="cannot read"):
            delegate.require_folder_trust(proj, self.provider())

    @pytest.mark.parametrize("config", [
        [], {"projects": []}, {"projects": {}}, {"projects": None},
    ])
    def test_unusable_projects_fail_closed(self, home, proj, config):
        path = home / ".claude-qwen" / ".claude.json"
        path.parent.mkdir()
        path.write_text(json.dumps(config), encoding="utf-8")
        with pytest.raises(DelegationError, match="not trusted"):
            delegate.require_folder_trust(proj, self.provider())

    @pytest.mark.parametrize("value", [False, "true", 1, None])
    def test_only_literal_true_counts(self, home, proj, value):
        path = home / ".claude-qwen" / ".claude.json"
        path.parent.mkdir()
        key = str(proj.resolve()).replace("\\", "/")
        path.write_text(
            json.dumps({"projects": {key: {"hasTrustDialogAccepted": value}}}),
            encoding="utf-8",
        )
        with pytest.raises(DelegationError, match="not trusted"):
            delegate.require_folder_trust(proj, self.provider())

    def test_bom_tolerated(self, home, proj):
        write_trust(home, proj, sig=True)
        delegate.require_folder_trust(proj, self.provider())

    @pytest.mark.skipif(not IS_WINDOWS, reason="case-insensitive match")
    def test_case_and_slash_insensitive(self, home, proj):
        path = home / ".claude-qwen" / ".claude.json"
        path.parent.mkdir()
        key = str(proj.resolve()).lower().replace("/", "\\")
        path.write_text(
            json.dumps({"projects": {key: {"hasTrustDialogAccepted": True}}}),
            encoding="utf-8",
        )
        delegate.require_folder_trust(proj, self.provider())

    def test_native_reads_the_main_profile(self, home, proj):
        native = {"native": True, "models": {"opus": "review"}}
        write_trust(home, proj, profile=None)
        delegate.require_folder_trust(proj, native)
        # A provider-profile trust does not satisfy the native provider.
        (home / ".claude.json").unlink()
        write_trust(home, proj)
        with pytest.raises(DelegationError, match="cannot read"):
            delegate.require_folder_trust(proj, native)

    def test_main_profile_untouched(self, home, proj):
        main = write_trust(home, proj, profile=None)
        before = main.read_bytes()
        delegate.require_folder_trust(proj, {"native": True, "models": {}})
        assert main.read_bytes() == before


class TestUnattendedRunHere:
    class FakeProc:
        calls = []
        code = 0

        def __init__(self, args, **kwargs):
            self.args = args
            self.kwargs = kwargs
            TestUnattendedRunHere.FakeProc.calls.append(self)

        def wait(self):
            return TestUnattendedRunHere.FakeProc.code

    @pytest.fixture
    def fake_popen(self, monkeypatch):
        real_popen = subprocess.Popen
        self.FakeProc.calls = []
        self.FakeProc.code = 0

        def selective(args, **kwargs):
            # Only claude is faked; real subprocesses (e.g. git for the
            # database path) must keep working while Popen is patched.
            if args and Path(str(args[0])).name.lower().startswith("claude"):
                return self.FakeProc(args, **kwargs)
            return real_popen(args, **kwargs)

        monkeypatch.setattr(delegate.subprocess, "Popen", selective)
        return self.FakeProc.calls

    def run(self, proj, **kwargs):
        options = dict(delegation=AUTO_CLOSE_ID, unattended=True)
        options.update(kwargs)
        return delegate.run_here(
            "Docs/Tasks/TASK-TEST.md", "qwen4-max", dict(UNATTENDED_PROVIDER),
            FAKE_KEY, Path("C:/fake/claude.exe"), proj, **options,
        )

    def test_print_argv_denies_prompts_without_bypass(self, home, proj, monkeypatch,
                                                      fake_popen):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)
        write_trust(home, proj)
        assert self.run(proj) == 0
        assert len(fake_popen) == 1
        argv = fake_popen[0].args
        assert argv[0] == str(Path("C:/fake/claude.exe"))
        assert argv[1:3] == ["--model", "qwen4-max"]
        assert argv[3] == "-p"
        prompt = argv[4]
        assert prompt.startswith("You are an external development agent.")
        assert "agent-sync finish" in prompt  # the finish instruction is kept
        assert argv[argv.index("--permission-mode") + 1] == "auto"
        assert argv[argv.index("--permission-prompts") + 1] == "none"
        # The narrow finish pre-approval stays last and alone.
        assert argv[-2:] == ["--allowedTools", delegate.FINISH_TOOLS]
        assert not any(
            "bypass" in a.lower() or "dangerously" in a.lower() for a in argv
        )
        assert "--mcp-config" in argv  # web search wiring is unchanged
        env = fake_popen[0].kwargs["env"]
        assert env["AGENT_SYNC_DELEGATED"] == "1"
        assert env[completion.ID_ENV] == AUTO_CLOSE_ID
        assert env["ANTHROPIC_AUTH_TOKEN"] == FAKE_KEY
        assert delegate.UNATTENDED_ENV not in env  # stripped from claude's env

    def test_strict_allows_only_pre_approved_actions(self, home, proj, monkeypatch,
                                                     fake_popen):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)
        write_trust(home, proj)
        assert self.run(proj, strict=True) == 0
        argv = fake_popen[0].args
        assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
        assert argv[argv.index("--permission-prompts") + 1] == "none"
        assert argv[-2:] == ["--allowedTools", delegate.FINISH_TOOLS]

    def test_without_delegation_no_pre_approval(self, home, proj, monkeypatch,
                                                fake_popen):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)
        write_trust(home, proj)
        assert self.run(proj, delegation=None) == 0
        argv = fake_popen[0].args
        assert argv[3] == "-p"
        assert "--allowedTools" not in argv
        assert "agent-sync finish" not in argv[4]
        assert argv[argv.index("--permission-mode") + 1] == "auto"
        assert completion.ID_ENV not in fake_popen[0].kwargs["env"]

    def test_interactive_default_has_no_print_or_permission_flags(
        self, home, proj, monkeypatch, fake_popen
    ):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)
        assert self.run(proj, unattended=False) == 0
        argv = fake_popen[0].args
        assert "-p" not in argv and "--print" not in argv
        assert not any("permission" in a.lower() for a in argv)
        assert argv[-2:] == ["--allowedTools", delegate.FINISH_TOOLS]

    def test_trust_failure_never_starts_claude_and_keeps_pause(
        self, home, proj, monkeypatch, capsys, fake_popen
    ):
        stdin = io.StringIO("\nrest")
        monkeypatch.setattr(sys, "stdin", stdin)
        released = []

        class Slot:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                released.append(True)

        with pytest.raises(DelegationError, match="unattended"):
            self.run(proj, pause=True, slot=Slot())
        assert fake_popen == []           # claude never started
        assert released == [True]         # the slot is released on the failure
        assert stdin.read() == "rest"     # the window stays inspectable
        assert "Press Enter to close this window." in capsys.readouterr().out

    def test_main_only_trust_never_starts_unattended(self, home, proj, monkeypatch, fake_popen):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)
        write_trust(home, proj, profile=None)
        target = home / ".claude-qwen" / ".claude.json"
        target.parent.mkdir()
        target.write_text("{}", encoding="utf-8")
        with pytest.raises(DelegationError, match="not trusted"):
            self.run(proj)
        assert fake_popen == []
        assert target.read_text(encoding="utf-8") == "{}"

    def test_auto_close_gate_unchanged(self, home, proj, monkeypatch, capsys,
                                       fake_popen):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", True)
        write_trust(home, proj)
        publish_report(proj)
        stdin = io.StringIO("rest")
        monkeypatch.setattr(sys, "stdin", stdin)
        assert self.run(proj, pause=True) == 0
        assert stdin.tell() == 0  # exit 0 + report still skips the pause
        assert "Press Enter" not in capsys.readouterr().out
        # A nonzero exit keeps the pause even with a report.
        self.FakeProc.code = 1
        stdin = io.StringIO("\nrest")
        monkeypatch.setattr(sys, "stdin", stdin)
        assert self.run(proj, pause=True) == 1
        assert stdin.read() == "rest"
        assert "Press Enter to close this window." in capsys.readouterr().out

    def test_missing_report_keeps_pause(self, home, proj, monkeypatch, capsys,
                                        fake_popen):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", True)
        write_trust(home, proj)
        stdin = io.StringIO("\nrest")
        monkeypatch.setattr(sys, "stdin", stdin)
        assert self.run(proj, pause=True) == 0
        assert stdin.read() == "rest"
        assert "Press Enter to close this window." in capsys.readouterr().out

    # TASK-029 P0.4: the declared handoff, and only it, is pre-approved.

    def test_declared_handoff_pre_approved_exactly(self, home, proj, monkeypatch,
                                                   fake_popen):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)
        write_trust(home, proj)
        write_task(proj, COMPLIANT_TASK)
        assert self.run(proj) == 0
        argv = fake_popen[0].args
        assert argv[-2] == "--allowedTools"
        rules = argv[-1]
        assert rules == (
            delegate.FINISH_TOOLS + f",Edit({HANDOFF_REL}),Write({HANDOFF_REL})"
        )
        file_rules = rules[len(delegate.FINISH_TOOLS) + 1:]
        assert "*" not in file_rules and "?" not in file_rules
        assert HANDOFF_REL in argv[4]  # the prompt names the handoff too
        assert not re.search(r"\bask\b", argv[4], re.I)

    def test_interactive_keeps_write_prompts(self, home, proj, monkeypatch,
                                             fake_popen):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)
        write_task(proj, COMPLIANT_TASK)
        assert self.run(proj, unattended=False) == 0
        argv = fake_popen[0].args
        assert argv[-2:] == ["--allowedTools", delegate.FINISH_TOOLS]
        assert not any("permission" in a.lower() for a in argv)
        assert HANDOFF_REL in argv[3]  # still named in the interactive prompt
        assert "Ask before exceeding the approved scope." in argv[3]

    def test_invalid_declaration_gets_no_write_rule(self, home, proj, monkeypatch,
                                                    fake_popen):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)
        write_trust(home, proj)
        write_task(proj, "# t\n\nExpected handoff: ../escape.md\n")
        assert self.run(proj) == 0
        argv = fake_popen[0].args
        assert argv[-2:] == ["--allowedTools", delegate.FINISH_TOOLS]

    def test_handoff_path_with_spaces_and_unicode(self, home, proj, monkeypatch,
                                                  fake_popen):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)
        write_trust(home, proj)
        rel = "Docs/Handoffs/TASK täsk 测试.md"
        write_task(proj, f"# t\n\nExpected handoff: {rel}\n")
        assert self.run(proj) == 0
        assert fake_popen[0].args[-1] == (
            delegate.FINISH_TOOLS + f",Edit({rel}),Write({rel})"
        )


class TestUnattendedPropagation:
    def test_here_command_carries_the_flag(self):
        cmd = delegate.here_command(Path("t.md"), "m", Path("p"), AUTO_CLOSE_ID)
        assert "--unattended" in cmd and "--interactive" not in cmd
        cmd = delegate.here_command(
            Path("t.md"), "m", Path("p"), AUTO_CLOSE_ID, unattended=False
        )
        assert "--interactive" in cmd and "--unattended" not in cmd
        assert cmd[cmd.index("--delegation") + 1] == AUTO_CLOSE_ID

    def _capture_launch(self, monkeypatch):
        captured = {}

        class FakeProc:
            def __init__(self, args, **kwargs):
                captured["args"] = args
                captured["kwargs"] = kwargs
                self.pid = 4242

        monkeypatch.setattr(delegate.subprocess, "Popen", FakeProc)
        return captured

    def _ready(self, home, proj, monkeypatch):
        monkeypatch.setenv("QWENCLOUD_API_KEY", FAKE_KEY)
        write_trust(home, proj)
        monkeypatch.setattr(
            delegate, "find_claude", lambda p, c: Path("C:/fake bin/claude.exe")
        )

    def test_windows_child_argv_carries_the_flag(self, home, proj, monkeypatch):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", True)
        self._ready(home, proj, monkeypatch)
        captured = self._capture_launch(monkeypatch)
        task = proj / "Docs" / "Tasks" / "TASK-TEST.md"
        assert delegate.run(ns(task=str(task), project=str(proj), unattended=True)) == 0
        assert "--unattended" in captured["args"]
        assert "--here" in captured["args"]

    def test_env_opt_out_reaches_the_windows_child(self, home, proj, monkeypatch):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", True)
        self._ready(home, proj, monkeypatch)
        monkeypatch.setenv(delegate.INTERACTIVE_ENV, "1")
        captured = self._capture_launch(monkeypatch)
        task = proj / "Docs" / "Tasks" / "TASK-TEST.md"
        assert delegate.run(ns(task=str(task), project=str(proj))) == 0
        assert "--interactive" in captured["args"]
        assert "--unattended" not in captured["args"]

    def test_default_child_argv_is_unattended(self, home, proj, monkeypatch):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", True)
        self._ready(home, proj, monkeypatch)
        captured = self._capture_launch(monkeypatch)
        task = proj / "Docs" / "Tasks" / "TASK-TEST.md"
        assert delegate.run(ns(task=str(task), project=str(proj))) == 0
        assert "--unattended" in captured["args"]

    def test_posix_command_carries_the_flag(self, home, proj, monkeypatch, capsys):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)
        self._ready(home, proj, monkeypatch)
        monkeypatch.setattr(delegate.subprocess, "Popen", pytest.fail)
        task = proj / "Docs" / "Tasks" / "TASK-TEST.md"
        assert delegate.run(
            ns(task=str(task), project=str(proj), unattended=True, json=True)
        ) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["launched"] is False
        assert result["unattended"] is True
        assert "--unattended" in result["command"]

    def test_posix_interactive_command_carries_opt_out(self, home, proj, monkeypatch, capsys):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)
        self._ready(home, proj, monkeypatch)
        monkeypatch.setattr(delegate.subprocess, "Popen", pytest.fail)
        task = proj / "Docs" / "Tasks" / "TASK-TEST.md"
        assert delegate.run(
            ns(task=str(task), project=str(proj), interactive=True, json=True)
        ) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["unattended"] is False
        assert "--interactive" in result["command"]
        assert "--unattended" not in result["command"]


class TestUnattendedCLI:
    @pytest.mark.parametrize("flags,env,mode", [
        (["--strict"], {}, "dontAsk"),
        (["--strict"], {delegate.INTERACTIVE_ENV: "1"}, "dontAsk"),
        ([], {delegate.STRICT_ENV: "1"}, "dontAsk"),
        ([], {delegate.STRICT_ENV: "0"}, "auto"),
        (["--interactive"], {delegate.STRICT_ENV: "1"}, None),
    ])
    def test_strict_selection(
        self, dcli, proj, home, record_path, flags, env, mode
    ):
        write_trust(home, proj)
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here", *flags,
            cwd=proj, env_extra=env,
        )
        assert proc.returncode == 0, err_text(proc)
        record = read_record(record_path)
        argv = record["argv"]
        assert ("-p" in argv) == (mode is not None)
        if mode:
            assert argv[argv.index("--permission-mode") + 1] == mode
        else:
            assert "--permission-mode" not in argv
        assert delegate.STRICT_ENV not in record["env"]

    def test_strict_and_interactive_is_usage_error(self, dcli, proj):
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md",
            "--strict", "--interactive", cwd=proj,
        )
        assert proc.returncode == 2

    def test_here_unattended_records_print_argv(self, dcli, proj, home, record_path):
        write_trust(home, proj)
        publish_report(proj)
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here",
            "--unattended", "--delegation", AUTO_CLOSE_ID,
            cwd=proj, env_extra={delegate.WINDOW_ENV: "1"}, input=b"",
        )
        assert proc.returncode == 0, err_text(proc)
        record = read_record(record_path)
        argv = record["argv"]
        assert "-p" in argv
        assert argv[argv.index("--permission-mode") + 1] == "auto"
        assert argv[argv.index("--permission-prompts") + 1] == "none"
        assert argv[-2:] == ["--allowedTools", delegate.FINISH_TOOLS]
        assert not any("bypass" in a.lower() or "dangerously" in a.lower() for a in argv)
        assert record["env"][completion.ID_ENV] == AUTO_CLOSE_ID
        assert delegate.UNATTENDED_ENV not in record["env"]
        # The unchanged gate: exit 0 + report closes the spawned console.
        assert "Press Enter to close this window." not in out_text(proc)
        assert "unattended" in out_text(proc)

    def test_env_opt_in_without_the_flag(self, dcli, proj, home, record_path):
        write_trust(home, proj)
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here",
            "--delegation", AUTO_CLOSE_ID,
            cwd=proj,
            env_extra={delegate.WINDOW_ENV: "1", delegate.UNATTENDED_ENV: "1"},
            input=b"\n",
        )
        assert proc.returncode == 0, err_text(proc)
        assert "-p" in read_record(record_path)["argv"]

    @pytest.mark.parametrize("env_extra", [
        {delegate.UNATTENDED_ENV: "0"},
        {delegate.INTERACTIVE_ENV: "1"},
    ])
    def test_env_opt_out_runs_interactive(self, dcli, proj, home, record_path, env_extra):
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here",
            "--delegation", AUTO_CLOSE_ID,
            cwd=proj,
            env_extra={delegate.WINDOW_ENV: "1", **env_extra},
            input=b"\n",
        )
        assert proc.returncode == 0, err_text(proc)
        argv = read_record(record_path)["argv"]
        assert "-p" not in argv
        assert not any("permission" in a.lower() for a in argv)

    @pytest.mark.parametrize("value", ["true", ""])
    def test_non_opt_out_env_values_stay_unattended(self, dcli, proj, home, record_path, value):
        write_trust(home, proj)
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here",
            "--delegation", AUTO_CLOSE_ID,
            cwd=proj,
            env_extra={delegate.WINDOW_ENV: "1", delegate.UNATTENDED_ENV: value},
            input=b"\n",
        )
        assert proc.returncode == 0, err_text(proc)
        assert "-p" in read_record(record_path)["argv"]

    def test_untrusted_fails_closed_before_claude(self, dcli, proj, record_path):
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here",
            "--unattended", "--delegation", AUTO_CLOSE_ID,
            cwd=proj, input=b"",
        )
        assert proc.returncode == 1
        assert "unattended" in err_text(proc)
        assert not record_path.exists()  # claude never ran

    def test_env_opt_in_untrusted_fails_closed(self, dcli, proj, record_path):
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here",
            "--delegation", AUTO_CLOSE_ID,
            cwd=proj, env_extra={delegate.UNATTENDED_ENV: "1"}, input=b"",
        )
        assert proc.returncode == 1
        assert "unattended" in err_text(proc)
        assert not record_path.exists()

    def test_missing_report_keeps_the_pause(self, dcli, proj, home, record_path):
        write_trust(home, proj)
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here",
            "--unattended", "--delegation", AUTO_CLOSE_ID,
            cwd=proj, env_extra={delegate.WINDOW_ENV: "1"}, input=b"\n",
        )
        assert proc.returncode == 0, err_text(proc)
        assert "Press Enter to close this window." in out_text(proc)

    def test_list_with_unattended_is_a_usage_error(self, dcli, proj):
        proc = dcli("delegate", "--list", "--unattended", cwd=proj)
        assert proc.returncode == 2
        assert "--list" in err_text(proc)

    def test_list_with_interactive_is_a_usage_error(self, dcli, proj):
        proc = dcli("delegate", "--list", "--interactive", cwd=proj)
        assert proc.returncode == 2
        assert "--list" in err_text(proc)

    def test_unattended_and_interactive_mutually_exclusive(self, dcli, proj):
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md",
            "--unattended", "--interactive", cwd=proj,
        )
        assert proc.returncode == 2
        assert "--interactive" in err_text(proc)


@pytest.mark.skipif(not IS_WINDOWS, reason="Windows new console")
def test_unattended_window_runs_print_mode(home, bin_dir, proj, record_path, monkeypatch):
    """The real spawned console runs the print-mode command; without a report
    its Enter pause keeps it open (the gate is unchanged)."""
    monkeypatch.setenv("QWENCLOUD_API_KEY", FAKE_KEY)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("PYTHONPATH", str(SRC))
    monkeypatch.setenv("FAKE_CLAUDE_RECORD", str(record_path))
    write_trust(home, proj)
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
        assert delegate.run(ns(task=str(task), project=str(proj), unattended=True)) == 0
    try:
        assert wait_for(record_path.exists, timeout=30)
        assert started[0].poll() is None  # no report: waiting for Enter
        record = read_record(record_path)
        argv = record["argv"]
        assert "-p" in argv
        assert argv[argv.index("--permission-mode") + 1] == "auto"
        assert argv[argv.index("--permission-prompts") + 1] == "none"
        assert argv[-2:] == ["--allowedTools", delegate.FINISH_TOOLS]
        assert record["console"] == [True, True, True]
    finally:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(started[0].pid)], capture_output=True)
        started[0].wait(30)
    assert_no_key_plaintext(record_path.read_text(encoding="utf-8"))


@pytest.mark.skipif(IS_WINDOWS, reason="POSIX prints the --here command")
def test_posix_command_carries_unattended(dcli, proj, home, record_path):
    import shlex

    write_trust(home, proj)
    proc = dcli(
        "delegate", "--task", "Docs/Tasks/TASK-TEST.md",
        "--model", "qwen4-max", "--unattended", cwd=proj,
    )
    assert proc.returncode == 0, err_text(proc)
    text = out_text(proc)
    lines = [l for l in text.splitlines() if "--here" in l]
    args = shlex.split(lines[0])
    assert "--unattended" in args
    assert not record_path.exists()


# ---------------------------------------------------------------------------
# Task schema, scoped handoff writes and mode-aware prompt (TASK-029)
# ---------------------------------------------------------------------------

REPO = Path(__file__).resolve().parents[1]
HANDOFF_REL = "Docs/Handoffs/TASK-TEST-handoff.md"
COMPLIANT_TASK = (
    "# TASK-TEST compliant\n"
    "\n"
    f"Expected handoff: {HANDOFF_REL}\n"
    "\n"
    "## Objective\n\nDo the thing.\n"
    "\n"
    "## Allowed modifications\n\n- the handoff file\n"
    "\n"
    "## Acceptance criteria\n\n1. It works.\n"
)
SKILL_COPIES = (
    "src/agent_sync/data/delegate_skill.md",
    "src/agent_sync/data/codex_skill.md",
    ".agents/skills/agent-sync-delegate/SKILL.md",
)


def write_task(proj, text, name="TASK-TEST.md"):
    path = proj / "Docs" / "Tasks" / name
    path.write_text(text, encoding="utf-8")
    return path


class TestTaskHandoffScope:
    def scope(self, proj):
        return delegate.task_handoff_scope(proj, "Docs/Tasks/TASK-TEST.md")

    def test_no_declaration(self, proj):
        assert self.scope(proj) == (None, None)

    def test_valid_declaration_file_need_not_exist(self, proj):
        write_task(proj, COMPLIANT_TASK)
        assert not (proj / HANDOFF_REL).exists()
        assert self.scope(proj) == (HANDOFF_REL, None)

    def test_absolute_inside_project(self, proj):
        write_task(proj, f"# t\n\nExpected handoff: {proj / HANDOFF_REL}\n")
        assert self.scope(proj) == (HANDOFF_REL, None)

    def test_outside_project_rejected(self, proj, tmp_path):
        outside = tmp_path / "outside.md"
        write_task(proj, f"# t\n\nExpected handoff: {outside}\n")
        rel, problem = self.scope(proj)
        assert rel is None and "outside the project" in problem

    def test_parent_escape_rejected(self, proj):
        write_task(proj, "# t\n\nExpected handoff: ../outside.md\n")
        rel, problem = self.scope(proj)
        assert rel is None and "outside the project" in problem

    def test_directory_rejected(self, proj):
        (proj / "Docs" / "Handoffs").mkdir(parents=True)
        write_task(proj, "# t\n\nExpected handoff: Docs/Handoffs\n")
        rel, problem = self.scope(proj)
        assert rel is None and "not a file path" in problem

    @pytest.mark.parametrize("decl", [
        "Docs/Handoffs/*.md", "Docs/Handoffs/TASK-?.md", "Docs/Handoffs/[ab].md",
        "!Docs/Handoffs/x.md", "Docs/Handoffs/#x.md",
        "Docs/Handoffs/a,Bash(echo hi).md",
        "Docs/Handoffs/a(b).md",
        "Docs/Handoffs/a).md",
    ])
    def test_wildcard_and_unsafe_patterns_rejected(self, proj, decl):
        write_task(proj, f"# t\n\nExpected handoff: {decl}\n")
        rel, problem = self.scope(proj)
        assert rel is None and problem

    def test_symlink_escape_rejected(self, proj, tmp_path):
        outside = tmp_path / "outside.md"
        outside.write_text("x", encoding="utf-8")
        link = proj / "link.md"
        try:
            link.symlink_to(outside)
        except OSError:
            pytest.skip("symlinks not permitted on this system")
        write_task(proj, "# t\n\nExpected handoff: link.md\n")
        rel, problem = self.scope(proj)
        assert rel is None and "outside the project" in problem

    def test_indented_declaration_ignored(self, proj):
        write_task(proj, "# t\n\n  Expected handoff: Docs/Handoffs/x.md\n")
        assert self.scope(proj) == (None, None)

    def test_fenced_declaration_ignored(self, proj):
        write_task(proj, "# t\n\n```\nExpected handoff: Docs/Handoffs/x.md\n```\n")
        assert self.scope(proj) == (None, None)

    def test_bom_tolerated(self, proj):
        path = proj / "Docs" / "Tasks" / "TASK-TEST.md"
        path.write_bytes(b"\xef\xbb\xbf" + COMPLIANT_TASK.encode("utf-8"))
        assert self.scope(proj) == (HANDOFF_REL, None)


class TestTaskSchemaWarnings:
    def warnings(self, proj):
        return delegate.task_schema_warnings(proj, "Docs/Tasks/TASK-TEST.md")

    def test_compliant_task_has_no_warnings(self, proj):
        write_task(proj, COMPLIANT_TASK)
        assert self.warnings(proj) == []

    def test_missing_everything_warns(self, proj):
        warnings = self.warnings(proj)  # the fixture task is just "# task"
        text = "\n".join(warnings)
        assert "Expected handoff:" in text
        assert "Allowed modifications" in text
        assert "Acceptance criteria" in text
        assert all(w.startswith("Warning:") for w in warnings)

    def test_invalid_declaration_warns_once(self, proj):
        write_task(
            proj,
            "# t\n\nExpected handoff: ../escape.md\n"
            "\n## Allowed modifications\n\nx\n"
            "\n## Acceptance criteria\n\n1. x\n",
        )
        warnings = self.warnings(proj)
        assert len(warnings) == 1
        assert "not a safe project-relative file path" in warnings[0]

    def test_fenced_headings_do_not_count(self, proj):
        write_task(
            proj, "# t\n\n```\n## Allowed modifications\n## Acceptance criteria\n```\n"
        )
        text = "\n".join(self.warnings(proj))
        assert "Allowed modifications" in text and "Acceptance criteria" in text

    def test_unreadable_task_is_a_warning_not_an_error(self, proj):
        # A directory cannot be read as a task file; launch checks must not raise.
        warnings = delegate.task_schema_warnings(proj, "Docs")
        assert warnings and all(w.startswith("Warning:") for w in warnings)


class TestModeAwarePrompt:
    def test_interactive_asks(self):
        prompt = delegate.build_prompt("Docs/Tasks/T.md", delegation=AUTO_CLOSE_ID)
        assert "Ask before exceeding the approved scope." in prompt
        assert delegate.FINISH_PROMPT in prompt

    def test_unattended_stops_and_reports_without_asking(self):
        prompt = delegate.build_prompt(
            "Docs/Tasks/T.md", unattended=True, delegation=AUTO_CLOSE_ID
        )
        assert not re.search(r"\bask\b", prompt, re.I)
        assert "stop" in prompt and "agent-sync finish" in prompt
        assert delegate.FINISH_PROMPT in prompt

    def test_both_modes_check_acceptance_and_tests(self):
        for unattended in (False, True):
            prompt = delegate.build_prompt(
                "Docs/Tasks/T.md", unattended=unattended, delegation=AUTO_CLOSE_ID
            )
            assert "acceptance criterion" in prompt
            assert "required tests" in prompt
            assert "handoff file specified by the task" in prompt
            assert "\n" not in prompt

    def test_handoff_named_in_both_modes(self):
        for unattended in (False, True):
            prompt = delegate.build_prompt(
                "Docs/Tasks/T.md", unattended=unattended,
                delegation=AUTO_CLOSE_ID, handoff_rel=HANDOFF_REL,
            )
            assert HANDOFF_REL in prompt
            assert "links it automatically" in prompt
            assert "\n" not in prompt

    def test_no_finish_without_delegation(self):
        prompt = delegate.build_prompt("Docs/Tasks/T.md", unattended=True)
        assert "agent-sync finish" not in prompt
        assert delegate.FINISH_PROMPT not in prompt
        assert "stop" in prompt
        assert not re.search(r"\bask\b", prompt, re.I)

    @pytest.mark.parametrize("mode", [
        delegate.INTERACTIVE_SCOPE_CLAUSE,
        delegate.UNATTENDED_SCOPE_CLAUSE,
        delegate.UNATTENDED_SCOPE_CLAUSE_NO_FINISH,
    ])
    def test_single_line_and_bounded_clause_count(self, mode):
        # TASK-046 raised the cap from 6 to 8: the static core gained the
        # guide pointer and the trust-boundary sentence (AUDIT-002 ranks 5
        # and 10), on top of the five original clauses and one mode clause.
        # The prompt stays single-line and the core stays bounded.
        text = delegate.PROMPT_TEMPLATE + mode
        assert "\n" not in text
        clauses = [s for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s]
        assert len(clauses) <= 8

    def test_strict_prompt_does_not_unconditionally_demand_tests(self):
        # TASK-046 / AUDIT-002 rank 7: strict (dontAsk) denies tests, so the
        # test clause is conditional and the strict suffix says so explicitly.
        prompt = delegate.build_prompt(
            "Docs/Tasks/T.md", unattended=True, delegation=AUTO_CLOSE_ID,
            strict=True,
        )
        assert "when the task requires them and your mode permits it" in prompt
        assert delegate.STRICT_CLAUSE in prompt
        assert "and run the required tests; report" not in prompt
        # Clause boundaries keep their separating space.
        assert "approval. Your mode is strict" in prompt
        assert "\n" not in prompt
        assert not re.search(r"\bask\b", prompt, re.I)

    def test_optional_parameters_keep_the_old_prompt_shape(self):
        # Backward compatibility: omitting tier/delegation_mode/strict adds
        # nothing beyond the pre-TASK-046 structure.
        for unattended in (False, True):
            prompt = delegate.build_prompt(
                "Docs/Tasks/T.md", unattended=unattended,
                delegation=AUTO_CLOSE_ID,
            )
            assert delegate.tier_clause(2) not in prompt
            assert delegate.STRICT_CLAUSE not in prompt
            for clause in delegate.MODE_CLAUSES.values():
                assert clause not in prompt


class TestTierClause:
    def test_low_tiers_get_stepwise_verification(self):
        for tier in (1, 2):
            clause = delegate.tier_clause(tier)
            assert "small steps" in clause
            assert "one-line plan" in clause
            assert "when your mode permits" in clause
            assert "\n" not in clause

    def test_high_tiers_get_consistency_and_edge_cases(self):
        for tier in (3, 4):
            clause = delegate.tier_clause(tier)
            assert "cross-file consistency" in clause
            assert "edge cases" in clause
            assert "\n" not in clause

    def test_unknown_tier_adds_nothing(self):
        for tier in (None, 0, 5, -1, "2", True):
            assert delegate.tier_clause(tier) == ""

    def test_build_prompt_appends_the_tier_clause(self):
        for tier in (1, 2, 3, 4):
            prompt = delegate.build_prompt(
                "Docs/Tasks/T.md", delegation=AUTO_CLOSE_ID, tier=tier
            )
            assert prompt == (
                delegate.PROMPT_TEMPLATE.format(task="Docs/Tasks/T.md")
                + delegate.INTERACTIVE_SCOPE_CLAUSE
                + delegate.tier_clause(tier)
                + delegate.FINISH_PROMPT
            )
            assert "\n" not in prompt

    def test_static_core_identical_across_tiers(self):
        prompts = [
            delegate.build_prompt("Docs/Tasks/T.md", tier=t) for t in (1, 2, 3, 4)
        ]
        core = delegate.PROMPT_TEMPLATE.format(task="Docs/Tasks/T.md")
        assert all(p.startswith(core) for p in prompts)


class TestDelegationModeClauses:
    def test_review_research_explore_add_one_sentence(self):
        base = delegate.build_prompt("Docs/Tasks/T.md")
        for mode, marker in (
            ("review", "claim, not proof"),
            ("research", "dated URL"),
            ("explore", "make no edits"),
        ):
            prompt = delegate.build_prompt("Docs/Tasks/T.md", delegation_mode=mode)
            assert marker in prompt
            assert prompt == base + delegate.MODE_CLAUSES[mode]
            assert "\n" not in prompt

    def test_implement_and_unknown_add_nothing(self):
        base = delegate.build_prompt("Docs/Tasks/T.md")
        for mode in ("implement", None, "", "persona"):
            assert delegate.build_prompt(
                "Docs/Tasks/T.md", delegation_mode=mode
            ) == base


class TestDelegationModeParsing:
    def mode(self, proj, text):
        write_task(proj, text)
        return delegate.task_delegation_mode(proj, "Docs/Tasks/TASK-TEST.md")

    def test_declared_mode(self, proj):
        for mode in delegate.DELEGATION_MODES:
            assert self.mode(proj, f"# t\nDelegation mode: {mode}\n") == mode

    def test_default_is_implement(self, proj):
        assert self.mode(proj, "# t\nno declaration\n") == "implement"

    def test_bom_is_stripped(self, proj):
        path = write_task(proj, "# t\nDelegation mode: research\n")
        path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
        assert delegate.task_delegation_mode(proj, "Docs/Tasks/TASK-TEST.md") == "research"

    def test_fenced_declaration_is_ignored(self, proj):
        assert self.mode(
            proj, "# t\n```\nDelegation mode: explore\n```\n"
        ) == "implement"

    def test_indented_declaration_is_ignored(self, proj):
        assert self.mode(proj, "# t\n  Delegation mode: explore\n") == "implement"

    def test_first_declaration_wins(self, proj):
        assert self.mode(
            proj, "# t\nDelegation mode: research\nDelegation mode: explore\n"
        ) == "research"

    def test_review_of_infers_review(self, proj):
        assert self.mode(proj, "# t\nReview of: 0123456789ab\n") == "review"

    def test_declared_mode_overrides_review_inference(self, proj):
        assert self.mode(
            proj, "# t\nDelegation mode: implement\nReview of: 0123456789ab\n"
        ) == "implement"

    def test_unknown_value_is_ignored_and_warns(self, proj):
        text = (
            "# t\nDelegation mode: persona\n"
            "\n## Allowed modifications\n\nx\n"
            "\n## Acceptance criteria\n\n1. x\n"
        )
        assert self.mode(proj, text) == "implement"
        warnings = delegate.task_schema_warnings(proj, "Docs/Tasks/TASK-TEST.md")
        assert any("Delegation mode" in w and "persona" in w for w in warnings)
        assert all(w.startswith("Warning:") for w in warnings)

    def test_unknown_value_falls_back_to_review_inference(self, proj):
        assert self.mode(
            proj, "# t\nDelegation mode: persona\nReview of: 0123456789ab\n"
        ) == "review"

    def test_unreadable_task_defaults_to_implement(self, proj):
        # A directory cannot be read as a task file; parsing must not raise.
        assert delegate.task_delegation_mode(proj, "Docs") == "implement"

    def test_mode_from_text_is_pure(self):
        assert delegate.mode_from_text("Delegation mode: explore\n") == "explore"
        assert delegate.mode_from_text("") == "implement"


class TestModeAndTierReachTheLaunch:
    """TASK-046: run() passes plan.tier and run_here parses the task's
    delegation mode, so both suffixes reach the real launch prompt."""

    def prompt_of(self, record_path):
        argv = read_record(record_path)["argv"]
        return next(
            a for a in argv
            if isinstance(a, str)
            and a.startswith("You are an external development agent.")
        )

    def test_cli_prompt_carries_tier_and_mode(self, dcli, proj, home, record_path):
        write_task(proj, "# t\nDelegation mode: review\n")
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md",
            "--model", "qwen4-max", "--here", "--interactive", cwd=proj,
        )
        assert proc.returncode == 0, err_text(proc)
        prompt = self.prompt_of(record_path)
        assert delegate.tier_clause(2) in prompt  # qwen4-max routes at tier 2
        assert delegate.MODE_CLAUSES["review"] in prompt

    def test_strict_cli_prompt_is_mode_aware(self, dcli, proj, home, record_path):
        write_trust(home, proj)
        write_task(proj, COMPLIANT_TASK)
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here",
            "--unattended", "--strict", "--delegation", AUTO_CLOSE_ID,
            cwd=proj, env_extra={delegate.WINDOW_ENV: "1"}, input=b"",
        )
        assert proc.returncode == 0, err_text(proc)
        prompt = self.prompt_of(record_path)
        assert delegate.STRICT_CLAUSE in prompt
        assert "when the task requires them and your mode permits it" in prompt
        assert delegate.tier_clause(1) in prompt  # the default route is T1


class TestHandoffCLI:
    def test_unattended_cli_scopes_the_handoff(self, dcli, proj, home, record_path):
        write_trust(home, proj)
        write_task(proj, COMPLIANT_TASK)
        publish_report(proj)
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here",
            "--unattended", "--delegation", AUTO_CLOSE_ID,
            cwd=proj, env_extra={delegate.WINDOW_ENV: "1"}, input=b"",
        )
        assert proc.returncode == 0, err_text(proc)
        argv = read_record(record_path)["argv"]
        assert argv[-2:] == [
            "--allowedTools",
            delegate.FINISH_TOOLS + f",Edit({HANDOFF_REL}),Write({HANDOFF_REL})",
        ]
        assert "Warning:" not in out_text(proc) + err_text(proc)

    def test_warnings_are_non_blocking(self, dcli, home, proj, record_path):
        write_trust(home, proj)
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here", cwd=proj,
        )
        assert proc.returncode == 0, err_text(proc)
        # Warnings go to stderr: --json stdout and the MCP stream stay pure.
        err = err_text(proc)
        assert "Warning:" in err and "Expected handoff:" in err
        assert "Allowed modifications" in err and "Acceptance criteria" in err
        assert record_path.exists()  # launched anyway

    def test_compliant_task_has_no_warnings(self, dcli, home, proj, record_path):
        write_trust(home, proj)
        write_task(proj, COMPLIANT_TASK)
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here", cwd=proj,
        )
        assert proc.returncode == 0, err_text(proc)
        assert "Warning:" not in out_text(proc) + err_text(proc)

    @pytest.mark.skipif(not IS_WINDOWS, reason=".cmd character check is Windows-only")
    def test_cmd_unsafe_handoff_fails_before_launch(self, dcli, home, proj, record_path):
        write_trust(home, proj)
        write_task(proj, "# t\n\nExpected handoff: Docs/Handoffs/a&b.md\n")
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here", cwd=proj,
        )
        assert proc.returncode != 0
        assert "unsafe" in err_text(proc)
        assert not record_path.exists()


class TestSkillAndTemplateSync:
    def test_no_stale_unattended_prohibition(self):
        for rel in SKILL_COPIES:
            text = (REPO / rel).read_text(encoding="utf-8")
            assert "Do not launch unattended" not in text, rel
            assert "Unattended launch is the default" in text, rel
            assert "--interactive" in text and "AGENT_SYNC_INTERACTIVE=1" in text, rel

    def test_agents_copy_matches_shipped_codex_skill(self):
        installed = (REPO / ".agents/skills/agent-sync-delegate/SKILL.md").read_bytes()
        shipped = (REPO / "src/agent_sync/data/codex_skill.md").read_bytes()
        assert installed == shipped

    def test_skills_reference_the_template_and_schema(self):
        for rel in SKILL_COPIES:
            text = (REPO / rel).read_text(encoding="utf-8")
            assert "Docs/Tasks/TEMPLATE.md" in text, rel
            assert "Expected handoff:" in text, rel
            assert "Review of:" in text, rel
            assert "Stop conditions" in text, rel

    def test_template_has_canonical_sections(self):
        text = (REPO / "Docs/Tasks/TEMPLATE.md").read_text(encoding="utf-8")
        assert re.search(r"^Expected handoff: \S+", text, re.M)
        for heading in (
            "Objective", "Relevant files", "Architectural constraints",
            "Allowed modifications", "Prohibited modifications",
            "Acceptance criteria", "Required tests", "Stop conditions",
        ):
            assert f"## {heading}" in text

    def test_template_does_not_declare_a_review(self):
        # The review example is fenced, so copying the template never
        # triggers the report-injection path by accident.
        from agent_sync import hooks

        text = (REPO / "Docs/Tasks/TEMPLATE.md").read_text(encoding="utf-8")
        assert hooks._review_declaration(text) is None


class TestTieredRoutesAndAntiPatterns:
    """TASK-035 Phase 1: route resolution, effort override, anti-pattern
    blocking, and unavailable-route preflight rejection."""

    def test_route_id_and_effort_forwarded_to_claude(
        self, dcli, home, proj, record_path
    ):
        write_trust(home, proj)
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md",
            "--route", "qwen-t2", "--effort", "medium", "--here",
            cwd=proj,
        )
        assert proc.returncode == 0, err_text(proc)
        rec = read_record(record_path)
        argv = rec["argv"]
        assert argv[:4] == ["--model", "qwen4-max", "--effort", "medium"]
        assert rec["env"][delegate.ROUTE_ENV] == "qwen-t2"

    @pytest.mark.parametrize("selector,expected_reason", [
        ("sol-t2", "codex"),
        ("neon-t3", "agy"),
        ("opus-t3", "Transitional"),
        ("gpt-6.2-astra", "codex"),
        ("gemini-4-hydrogen", "agy"),
    ])
    def test_unavailable_routes_fail_closed_before_launch(
        self, dcli, home, proj, record_path, selector, expected_reason
    ):
        write_trust(home, proj)
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md",
            "--model", selector, "--here", cwd=proj,
        )
        assert proc.returncode == 1
        err = err_text(proc)
        assert "unavailable" in err and expected_reason in err
        assert not record_path.exists()

    @pytest.mark.parametrize("model,effort", [
        ("sonnet", "xhigh"),
        ("claude-sonnet-5-5", "xhigh"),
        ("gemini-4-hydrogen", "low"),
    ])
    def test_hard_anti_patterns_rejected_in_config_and_override(
        self, home, model, effort
    ):
        with pytest.raises(ValidationError, match="anti-pattern"):
            delegate.validate_model_effort(model, effort, "effort")
        bad = {
            "schema_version": 1,
            "default_route": "bad-route",
            "providers": {"p": {"native": True}},
            "routes": {
                "bad-route": {
                    "provider": "p",
                    "runner": "claude",
                    "model": model,
                    "tier": 2,
                    "effort": effort,
                    "tasks": "should fail",
                    "available": True,
                }
            },
        }
        write_user_providers(home, bad)
        with pytest.raises(ValidationError, match="anti-pattern"):
            delegate.load_providers()

    @pytest.mark.parametrize("extra,expected", [
        ([], {"pair-a": "medium", "pair-b": "max"}),
        (["--effort", "low"], {"pair-a": "low", "pair-b": "low"}),
    ])
    def test_routes_sharing_a_model_keep_route_and_effort_through_launch(
        self, dcli, home, proj, record_path, monkeypatch, extra, expected
    ):
        """The command launch() builds for the new window, then run for real."""
        write_trust(home, proj)
        route = {
            "provider": "qwencloud", "runner": "claude", "model": "shared-model",
            "tasks": "t", "available": True,
        }
        write_user_providers(home, {"schema_version": 1, "routes": {
            "pair-a": {**route, "tier": 2, "effort": "medium"},
            "pair-b": {**route, "tier": 3, "effort": "max"},
        }})
        launched = []

        class FakeProc:
            pid = 1

            def __init__(self, args, **kwargs):
                launched.append(args)

        for route_id, effort in expected.items():
            with monkeypatch.context() as patch:
                patch.setattr(delegate, "_IS_WINDOWS", True)
                patch.setattr(
                    delegate.subprocess, "CREATE_NEW_CONSOLE", 16, raising=False
                )
                patch.setattr(delegate.subprocess, "Popen", FakeProc)
                config = delegate.load_providers()
                resolved = config["routes"][route_id]
                plan = delegate.Plan(
                    config, "shared-model", "qwencloud",
                    config["providers"]["qwencloud"], None, Path("claude"), proj,
                    proj / "Docs/Tasks/TASK-TEST.md", "Docs/Tasks/TASK-TEST.md",
                    None, True, route=route_id, tier=resolved["tier"],
                    effort=extra[1] if extra else resolved["effort"],
                )
                result = delegate.launch(plan)
            assert (result["route"], result["effort"]) == (route_id, effort)
            argv = launched.pop()
            assert argv[argv.index("--model") + 1] == route_id
            proc = dcli(*argv[argv.index("delegate"):], cwd=proj)
            assert proc.returncode == 0, err_text(proc)
            rec = read_record(record_path)
            assert rec["argv"][:4] == ["--model", "shared-model", "--effort", effort]

    def test_here_applies_the_route_effort(self, dcli, home, proj, record_path):
        write_trust(home, proj)
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md",
            "--model", "qwen4-max", "--here", cwd=proj,
        )
        assert proc.returncode == 0, err_text(proc)
        assert read_record(record_path)["argv"][:4] == [
            "--model", "qwen4-max", "--effort", "high",
        ]

    def test_conflicting_model_and_route_is_usage_error(self, dcli, proj):
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md",
            "--model", "qwen4-max", "--route", "flash-t1", cwd=proj,
        )
        assert proc.returncode == 2
        assert "--route" in err_text(proc)


# ---------------------------------------------------------------------------
# TASK-042: the delegation source label and the task_started event
# ---------------------------------------------------------------------------

SOURCE_ID = "0123456789ab"


class TestSourceCleaning:
    """Criterion 1: one line, no control or bidi characters, at most 80
    characters; a provider key value is refused without being printed."""

    def test_control_characters_become_spaces(self):
        assert delegate.clean_source("a\x00b\tc\nd\x7fe\x9ff") == "a b c d e f"

    def test_bidi_format_characters_removed(self):
        raw = "a\u202eb\u2066c\u200fd\u061ce\u202a f\u2069"
        cleaned = delegate.clean_source(raw)
        assert cleaned == "abcde f"
        assert not delegate._BIDI_RE.search(cleaned)

    def test_whitespace_collapsed_and_stripped(self):
        assert delegate.clean_source("  claude   opus  ") == "claude opus"

    def test_line_separators_collapse_to_one_line(self):
        assert delegate.clean_source("a\u2028b\u2029c") == "a b c"

    def test_limited_to_80_characters(self):
        assert len(delegate.clean_source("x" * 200)) == 80
        assert delegate.clean_source("y" * 80) == "y" * 80

    def test_unicode_preserved(self):
        assert delegate.clean_source(" Ünïcödé 测试 ") == "Ünïcödé 测试"

    def test_none_and_blank_record_nothing(self):
        config = {"providers": {}}
        assert delegate.validate_source(None, config) is None
        assert delegate.validate_source("", config) is None
        assert delegate.validate_source("   \t ", config) is None

    def test_non_string_refused(self):
        with pytest.raises(ValidationError):
            delegate.validate_source(123, {"providers": {}})

    def test_key_value_refused_without_printing(self, monkeypatch):
        monkeypatch.setenv("QWENCLOUD_API_KEY", FAKE_KEY)
        config = {"providers": {"p": {"key_env": "QWENCLOUD_API_KEY"}}}
        label = f"agent {FAKE_KEY} suffix"
        with pytest.raises(ValidationError) as exc:
            delegate.validate_source(label, config)
        message = str(exc.value)
        assert FAKE_KEY not in message and label not in message
        assert "key" in message

    def test_key_revealed_by_cleaning_is_refused(self, monkeypatch):
        # A control character inside the key becomes a space when cleaned, so
        # the cleaned label carries the key even though the raw one did not.
        monkeypatch.setenv("QWENCLOUD_API_KEY", "a b")
        config = {"providers": {"p": {"key_env": "QWENCLOUD_API_KEY"}}}
        with pytest.raises(ValidationError):
            delegate.validate_source("a\x00b", config)

    def test_native_provider_has_no_key_to_refuse(self):
        config = {"providers": {"n": {"native": True}}}
        assert delegate.validate_source("anything", config) == "anything"


class TestSourcePropagation:
    """Criteria 2, 3, 7: the label reaches the launcher (never claude), one
    task_started is published after the slot is acquired, and the launch JSON
    carries source."""

    @pytest.fixture
    def fake_claude(self, monkeypatch):
        # Only claude is faked; real subprocesses (git for the database path)
        # keep working while Popen is patched.
        real_popen = subprocess.Popen
        calls = []

        class FakeProc:
            def __init__(self, args, **kwargs):
                self.args = args
                self.kwargs = kwargs
                calls.append(self)

            def wait(self):
                return 0

        def selective(args, **kwargs):
            if args and Path(str(args[0])).name.lower().startswith("claude"):
                return FakeProc(args, **kwargs)
            return real_popen(args, **kwargs)

        monkeypatch.setattr(delegate.subprocess, "Popen", selective)
        return calls

    @pytest.fixture
    def fake_window(self, monkeypatch):
        # launch() spawns the python window command (not claude) and never
        # asks git, so a full fake with a pid is safe here.
        calls = []

        class FakeProc:
            pid = 4242

            def __init__(self, args, **kwargs):
                self.args = args
                self.kwargs = kwargs
                calls.append(self)

            def wait(self):
                return 0

        monkeypatch.setattr(delegate.subprocess, "Popen", FakeProc)
        return calls

    def provider(self):
        return {"base_url": BASE_URL, "profile": "~/.claude-qwen",
                "key_env": "QWENCLOUD_API_KEY"}

    def test_here_command_carries_source(self):
        cmd = delegate.here_command(
            Path("t.md"), "m", Path("p"), SOURCE_ID, source="claude-opus"
        )
        assert cmd[cmd.index("--source") + 1] == "claude-opus"
        assert "--source" not in delegate.here_command(
            Path("t.md"), "m", Path("p"), SOURCE_ID
        )

    def test_prepare_cleans_and_stores_source(self, home, proj, bin_dir, monkeypatch):
        monkeypatch.setenv("PATH", str(bin_dir))
        monkeypatch.setenv("QWENCLOUD_API_KEY", FAKE_KEY)
        monkeypatch.chdir(proj)
        write_trust(home, proj)
        plan = delegate.prepare(
            "Docs/Tasks/TASK-TEST.md", "qwen4-max", str(proj),
            source="  claude\u202e opus  ",
        )
        assert plan.source == "claude opus"

    def test_prepare_refuses_key_source(self, home, proj, bin_dir, monkeypatch):
        monkeypatch.setenv("PATH", str(bin_dir))
        monkeypatch.setenv("QWENCLOUD_API_KEY", FAKE_KEY)
        monkeypatch.chdir(proj)
        write_trust(home, proj)
        with pytest.raises(ValidationError):
            delegate.prepare(
                "Docs/Tasks/TASK-TEST.md", "qwen4-max", str(proj), source=FAKE_KEY
            )

    def test_launch_json_and_argv_include_source(self, home, proj, monkeypatch, fake_window):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", True)
        config = delegate.load_providers()
        plan = delegate.Plan(
            config, "shared-model", "qwencloud", config["providers"]["qwencloud"],
            None, Path("claude"), proj, proj / "Docs/Tasks/TASK-TEST.md",
            "Docs/Tasks/TASK-TEST.md", SOURCE_ID, True, route="qwen-t2",
            source="claude-opus",
        )
        result = delegate.launch(plan)
        assert result["source"] == "claude-opus"
        argv = fake_window[0].args
        assert argv[argv.index("--source") + 1] == "claude-opus"

    def test_cli_json_includes_source(self, home, proj, monkeypatch, capsys, fake_window):
        write_trust(home, proj)
        monkeypatch.chdir(proj)
        monkeypatch.setattr(delegate, "_IS_WINDOWS", True)
        monkeypatch.setenv("QWENCLOUD_API_KEY", FAKE_KEY)
        monkeypatch.setattr(
            delegate, "find_claude", lambda p, c: Path("C:/fake/claude.exe")
        )
        code = delegate.run(ns(
            task="Docs/Tasks/TASK-TEST.md", project=str(proj), json=True,
            source="claude-opus",
        ))
        assert code == 0
        assert json.loads(capsys.readouterr().out)["source"] == "claude-opus"

    def test_source_absent_from_claude_prompt_args_env(self, home, proj, monkeypatch, fake_claude):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)
        code = delegate.run_here(
            "Docs/Tasks/TASK-TEST.md", "qwen4-max", self.provider(), FAKE_KEY,
            Path("/bin/claude"), proj, False, SOURCE_ID, None, source="claude-opus",
        )
        assert code == 0
        call = fake_claude[0]
        assert "--source" not in call.args
        assert not any("claude-opus" in str(a) for a in call.args)
        assert not any("claude-opus" in str(v) for v in call.kwargs["env"].values())

    def test_task_started_published_after_slot(self, home, proj, monkeypatch, fake_claude):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)
        held = []

        class Slot:
            def __enter__(self):
                held.append(True)
                return self

            def __exit__(self, *a):
                held.append(False)
                return False

        seen = []
        real = completion.publish_started

        def spy(root, delegation, task_rel, source=None, claude_session=None,
                title=None):
            seen.append(held[-1])
            return real(root, delegation, task_rel, source, claude_session,
                        title=title)

        monkeypatch.setattr(completion, "publish_started", spy)
        code = delegate.run_here(
            "Docs/Tasks/TASK-TEST.md", "qwen4-max", self.provider(), FAKE_KEY,
            Path("/bin/claude"), proj, False, SOURCE_ID, Slot(), source="claude-opus",
        )
        assert code == 0
        assert seen == [True]  # published while the provider slot was held
        with AgentSync.open(proj) as sync:
            events = sync.events_of_type("task_started")
        assert len(events) == 1
        event = events[0]
        assert event.priority == "low"
        assert event.author.kind == "unknown" and event.author.session_id is None
        assert event.references[:3] == [
            "Docs/Tasks/TASK-TEST.md", f"delegation:{SOURCE_ID}", "source:claude-opus",
        ]
        # TASK-045: the launch-time Claude session is recorded and is the very
        # ID passed to claude, so the hub can link a running delegation.
        recorded = event.references[3].removeprefix("claude-session:")
        passed = fake_claude[0].args
        assert passed[passed.index("--session-id") + 1] == recorded
        # TASK-052: the deterministic title of the task file ("# task") is
        # the last reference.
        assert len(event.references) == 5
        assert event.references[4] == "title:task"

    def test_task_started_carries_declared_title(self, home, proj, monkeypatch, fake_claude):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)
        (proj / "Docs" / "Tasks" / "TASK-TEST.md").write_text(
            "Title: Declared ‮ title\n# TASK-TEST Heading\n", encoding="utf-8"
        )
        code = delegate.run_here(
            "Docs/Tasks/TASK-TEST.md", "qwen4-max", self.provider(), FAKE_KEY,
            Path("/bin/claude"), proj, False, SOURCE_ID, None,
        )
        assert code == 0
        with AgentSync.open(proj) as sync:
            events = sync.events_of_type("task_started")
        assert len(events) == 1
        assert events[0].references[-1] == "title:Declared title"

    def test_title_failure_drops_only_the_title(self, home, proj, monkeypatch, fake_claude):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)

        def boom(path):
            raise OSError("task file locked")

        monkeypatch.setattr(delegate, "extract_task_title", boom)
        code = delegate.run_here(
            "Docs/Tasks/TASK-TEST.md", "qwen4-max", self.provider(), FAKE_KEY,
            Path("/bin/claude"), proj, False, SOURCE_ID, None,
        )
        assert code == 0
        with AgentSync.open(proj) as sync:
            events = sync.events_of_type("task_started")
        assert len(events) == 1
        assert not any(r.startswith("title:") for r in events[0].references)

    def test_untracked_delegation_publishes_nothing(self, home, proj, monkeypatch, fake_claude):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)
        code = delegate.run_here(
            "Docs/Tasks/TASK-TEST.md", "qwen4-max", self.provider(), FAKE_KEY,
            Path("/bin/claude"), proj, False, None, None, source="claude-opus",
        )
        assert code == 0
        with AgentSync.open(proj) as sync:
            assert sync.events_of_type("task_started") == []

    def test_publish_failure_warns_once_and_launches(self, home, proj, monkeypatch, fake_claude, capsys):
        monkeypatch.setattr(delegate, "_IS_WINDOWS", False)

        def boom(*a, **k):
            raise OSError("database is locked")

        monkeypatch.setattr(completion, "publish_started", boom)
        code = delegate.run_here(
            "Docs/Tasks/TASK-TEST.md", "qwen4-max", self.provider(), FAKE_KEY,
            Path("/bin/claude"), proj, False, SOURCE_ID, None, source="claude-opus",
        )
        assert code == 0
        assert len(fake_claude) == 1  # claude started despite the publish failure
        err = capsys.readouterr().err
        assert err.count("task_started not published") == 1
        assert "database is locked" in err


class TestSourceCLI:
    """End to end through the real CLI subprocess (fake claude, fake key)."""

    def test_here_source_recorded_and_absent_from_claude(self, dcli, home, proj, record_path):
        write_trust(home, proj)
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md", "--here",
            "--source", "  claude\u202e opus  ", cwd=proj,
        )
        assert proc.returncode == 0, err_text(proc)
        rec = read_record(record_path)
        assert not any("claude opus" in str(a) for a in rec["argv"])
        assert not any("claude opus" in str(v) for v in rec["env"].values())
        with AgentSync.open(proj) as sync:
            events = sync.events_of_type("task_started")
        assert len(events) == 1
        assert events[0].priority == "low"
        assert "source:claude opus" in events[0].references
        assert_no_key_plaintext(out_text(proc), err_text(proc))

    def test_key_source_refused_before_launch(self, dcli, home, proj):
        write_trust(home, proj)
        proc = dcli(
            "delegate", "--task", "Docs/Tasks/TASK-TEST.md",
            "--source", FAKE_KEY, cwd=proj,
        )
        assert proc.returncode != 0
        assert_no_key_plaintext(out_text(proc), err_text(proc))

    def test_list_with_source_is_usage_error(self, dcli, proj):
        proc = dcli("delegate", "--list", "--source", "x", cwd=proj)
        assert proc.returncode == 2


# ---------------------------------------------------------------------------
# TASK-052: deterministic task title and progress pre-approval
# ---------------------------------------------------------------------------


class TestExtractTaskTitle:
    """Criterion 1: Title: or first H1, BOM-safe, fence-aware, cleaned to one
    line of at most 80 characters, stem fallback, provider key values refused."""

    def write(self, tmp_path, text, name="TASK-052.md", bom=False):
        path = tmp_path / name
        data = text.encode("utf-8")
        if bom:
            data = b"\xef\xbb\xbf" + data
        path.write_bytes(data)
        return path

    def test_title_declaration_wins_over_h1(self, tmp_path):
        path = self.write(tmp_path, "# Heading title\n\nTitle: Declared title\n")
        assert delegate.extract_task_title(path) == "Declared title"

    def test_first_title_declaration_wins(self, tmp_path):
        path = self.write(tmp_path, "Title: First\nTitle: Second\n")
        assert delegate.extract_task_title(path) == "First"

    @pytest.mark.parametrize("prefix", ["TASK", "SEARCH", "AUDIT", "PLAN", "FIX"])
    def test_h1_strips_id_prefix(self, tmp_path, prefix):
        path = self.write(tmp_path, f"# {prefix}-052 The real title\n")
        assert delegate.extract_task_title(path) == "The real title"

    def test_h1_without_prefix_kept(self, tmp_path):
        path = self.write(tmp_path, "# Plain heading\n")
        assert delegate.extract_task_title(path) == "Plain heading"

    def test_bare_id_heading_keeps_whole_text(self, tmp_path):
        path = self.write(tmp_path, "# TASK-052\n")
        assert delegate.extract_task_title(path) == "TASK-052"

    def test_first_h1_wins(self, tmp_path):
        path = self.write(tmp_path, "# First\n\n# Second\n")
        assert delegate.extract_task_title(path) == "First"

    def test_bom_and_crlf(self, tmp_path):
        path = self.write(
            tmp_path, "# TASK-052 BOM title\r\n\r\nBody\r\n", bom=True
        )
        assert delegate.extract_task_title(path) == "BOM title"

    def test_fenced_lines_ignored(self, tmp_path):
        text = (
            "```\nTitle: Fenced\n# Fenced heading\n```\n"
            "~~~\n# Also fenced\n~~~\n"
            "# Real heading\n"
        )
        path = self.write(tmp_path, text)
        assert delegate.extract_task_title(path) == "Real heading"

    def test_indented_declaration_is_not_top_level(self, tmp_path):
        path = self.write(tmp_path, "  Title: Indented\n")
        assert delegate.extract_task_title(path) == "TASK-052"  # stem

    def test_second_level_heading_is_not_h1(self, tmp_path):
        path = self.write(tmp_path, "## Sub heading\n")
        assert delegate.extract_task_title(path) == "TASK-052"  # stem

    def test_stem_fallback_without_heading(self, tmp_path):
        path = self.write(tmp_path, "Only prose, no heading.\n", name="My Task.md")
        assert delegate.extract_task_title(path) == "My Task"

    def test_missing_file_falls_back_to_stem(self, tmp_path):
        assert delegate.extract_task_title(tmp_path / "absent.md") == "absent"

    def test_non_utf8_file_falls_back_to_stem(self, tmp_path):
        path = tmp_path / "bad.md"
        path.write_bytes(b"# \xff\xfe invalid utf-8")
        assert delegate.extract_task_title(path) == "bad"

    def test_control_and_bidi_characters_cleaned(self, tmp_path):
        path = self.write(tmp_path, "# A\x00B‮C   D\n")
        assert delegate.extract_task_title(path) == "A BC D"

    def test_limited_to_80_characters_single_line(self, tmp_path):
        path = self.write(tmp_path, "# " + "x" * 200 + "\n")
        title = delegate.extract_task_title(path)
        assert title == "x" * 80
        assert "\n" not in title

    def test_blank_after_cleaning_returns_none(self, tmp_path):
        # Bidi-only heading: \S matches, but cleaning removes everything.
        path = self.write(tmp_path, "# ‮\n")
        assert delegate.extract_task_title(path) is None

    def test_key_value_refused_without_printing(self, monkeypatch, tmp_path):
        monkeypatch.setenv("QWENCLOUD_API_KEY", FAKE_KEY)
        monkeypatch.setattr(
            delegate, "load_providers",
            lambda: {"providers": {"p": {"key_env": "QWENCLOUD_API_KEY"}}},
        )
        path = self.write(tmp_path, f"# Title with {FAKE_KEY} inside\n")
        assert delegate.extract_task_title(path) is None

    def test_key_revealed_by_cleaning_is_refused(self, monkeypatch, tmp_path):
        monkeypatch.setenv("QWENCLOUD_API_KEY", "a b")
        monkeypatch.setattr(
            delegate, "load_providers",
            lambda: {"providers": {"p": {"key_env": "QWENCLOUD_API_KEY"}}},
        )
        path = self.write(tmp_path, "# a\x00b\n")
        assert delegate.extract_task_title(path) is None

    def test_broken_provider_config_degrades_to_title(self, monkeypatch, tmp_path):
        def boom():
            raise RuntimeError("broken config")

        monkeypatch.setattr(delegate, "load_providers", boom)
        path = self.write(tmp_path, "# Still a title\n")
        assert delegate.extract_task_title(path) == "Still a title"


class TestProgressPreApproval:
    """Criterion 2: FINISH_TOOLS pre-approves progress alongside finish."""

    def test_finish_tools_include_progress(self):
        for rule in (
            "Bash(agent-sync finish *)", "PowerShell(agent-sync finish *)",
            "Bash(agent-sync progress *)", "PowerShell(agent-sync progress *)",
        ):
            assert rule in delegate.FINISH_TOOLS.split(",")

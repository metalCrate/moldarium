import json

from agent_sync import cli, workspace_registry


def test_cli_registration_status_and_opt_out_round_trip(tmp_path, monkeypatch, capsys):
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in ("MOLDARIUM_AUTO_REGISTER", "AGENT_SYNC_DB"):
        monkeypatch.delenv(key, raising=False)
    root = tmp_path / "Research project"
    assert cli.moldarium_main(["init", "--root", str(root)]) == 0
    capsys.readouterr()
    command = ["workspace", "registration", "--project", str(root), "--json"]
    assert cli.moldarium_main(command) == 0
    assert json.loads(capsys.readouterr().out)["is_registered"] is True
    path = root / ".agent-sync" / "config.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    config["scan"] = {"max_hash_bytes": 4000}
    path.write_text(json.dumps(config), encoding="utf-8-sig")

    assert cli.moldarium_main([*command, "--disable"]) == 0
    disabled = json.loads(capsys.readouterr().out)
    assert not disabled["auto_register"] and not disabled["is_registered"]
    assert workspace_registry.load_workspaces() == []
    monkeypatch.chdir(root)
    assert cli.moldarium_main(["status"]) == 0
    assert workspace_registry.load_workspaces() == []
    capsys.readouterr()
    assert json.loads(path.read_text(encoding="utf-8"))["scan"] == config["scan"]

    assert cli.moldarium_main([*command, "--enable"]) == 0
    enabled = json.loads(capsys.readouterr().out)
    assert enabled["auto_register"] and enabled["is_registered"]
    assert len(workspace_registry.load_workspaces()) == 1
    # A registered workspace takes the no-write path.
    before = workspace_registry.registry_path().stat().st_mtime_ns
    workspace_registry.announce(root)
    assert workspace_registry.registry_path().stat().st_mtime_ns == before


def test_announcement_does_not_replace_malformed_registry(tmp_path, monkeypatch, capsys):
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in ("MOLDARIUM_AUTO_REGISTER", "AGENT_SYNC_DB"):
        monkeypatch.delenv(key, raising=False)
    registry = workspace_registry.registry_path()
    registry.parent.mkdir()
    registry.write_bytes(b"unfinished user edit")
    assert cli.moldarium_main(["init", "--root", str(tmp_path / "project")]) == 0
    assert registry.read_bytes() == b"unfinished user edit"
    assert "workspace registration" in capsys.readouterr().err

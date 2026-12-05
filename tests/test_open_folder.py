import shlex

import pytest

from omnimcp import hyprctl, server
from omnimcp.adapters import desktop
from omnimcp.core.registry import Fault, Registry


@pytest.fixture
def open_folder():
    registry = Registry()
    desktop.register(registry)

    def call(**params):
        action = registry.get("desktop.open_folder")
        return action.handler(None, **action.validate(params))

    return call


def test_open_folder_waits_for_thunar_and_reports_observed_workspace(
    tmp_path, monkeypatch, open_folder
):
    folder = tmp_path / "Reports $(test); Ü"
    folder.mkdir()
    client = {
        "address": "0xabc",
        "class": "thunar",
        "title": f"{folder.name} - Thunar",
        "workspace": {"id": 4, "name": "4"},
    }

    def launch(command, wait_s, accept):
        assert shlex.split(command) == ["thunar", "--window", "--", folder.as_uri()]
        assert not accept({"class": "kitty", "workspace": "4"})
        assert accept(client)
        return client

    monkeypatch.setattr(server, "_launch_and_wait", launch)
    monkeypatch.setattr(server.trust, "remember_seat", lambda: None)
    monkeypatch.setattr(
        hyprctl, "query", lambda name: [{**client, "workspace": {"id": 7, "name": "7"}}]
    )

    result = open_folder(path=str(folder))
    assert result["status"] == "ok" and result["verified"]
    assert result["path"] == str(folder)
    assert result["workspace"] == 7


def test_open_folder_rejects_files_before_launch(tmp_path, monkeypatch, open_folder):
    file = tmp_path / "file"
    file.touch()

    def unexpected_launch(*args):
        pytest.fail("A regular file must not trigger a desktop launch")

    monkeypatch.setattr(server, "_launch_and_wait", unexpected_launch)
    with pytest.raises(Fault) as fault:
        open_folder(path=str(file))
    assert fault.value.code == "invalid_params"

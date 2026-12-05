"""Codex plugin packaging contract: offline checks, no Codex login required."""

import json
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "packaging" / "codex"
PLUGIN = PACKAGE / "omnimcp"


def load(relative):
    return json.loads((relative).read_text())


def test_codex_local_plugin_manifests_and_marketplace_agree():
    portable = load(PLUGIN / "plugin.json")
    compat = load(PLUGIN / ".codex-plugin" / "plugin.json")
    marketplace = load(PACKAGE / ".agents/plugins/marketplace.json")
    assert portable["name"] == compat["name"] == "omnimcp"
    assert portable["version"] == compat["version"] == "0.2.2"
    assert marketplace["name"] == "omnimcp-local"
    (entry,) = marketplace["plugins"]
    assert entry["name"] == portable["name"]
    assert (PACKAGE / entry["source"]["path"]).resolve() == PLUGIN.resolve()


def test_codex_plugin_stdio_launcher_and_skills():
    portable = load(PLUGIN / "mcp.json")
    service = portable["mcpServers"]["omnimcp"]
    assert service["type"] == "stdio"
    assert service["command"] == "./bin/OmniMCP"
    assert service["env"]["OMNIMCP_PROFILE"] == "legacy"
    launcher = PLUGIN / "bin/omnimcp"
    assert launcher.exists() and launcher.stat().st_mode & 0o111
    source = launcher.read_text()
    assert source.startswith("#!/bin/sh")
    assert "OMNIMCP_BIN" in source
    assert "local/share/uv/tools/omnimcp" not in source
    for skill in ("omnimcp", "omnimcp-agents", "self-learing-os"):
        assert (PLUGIN / "skills" / skill / "SKILL.md").is_file()

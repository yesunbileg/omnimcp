"""Legacy MCP registration; validated desktop functions remain shared with the core."""

from typing import Any

from omnimcp import __app_name__


def build_app(desktop) -> Any:
    from mcp.server.fastmcp import FastMCP
    from mcp.types import ToolAnnotations

    from omnimcp.core.fastmcp import hide_validation_input

    readonly = desktop.READONLY
    instructions = desktop._instructions
    if not readonly:
        instructions += (
            "\nUse opencode to delegate an explicit subagent task in a project directory. "
            "No desktop snapshot is needed. Poll its job_id for completion and verify effects.\n"
            'For ChatGPT delegation, use agent(action="list_agents") to find persistent agents; '
            "reuse their agent_id with send_input. Only call spawn_agent for genuinely new "
            "agents; wait_agent reads a job without resubmission. "
            "For five parallel agents use five direct spawn_agent calls with "
            "distinct names and stable request_id, wait_s=0; do NOT embed a large "
            "multi-agent script in a terminal argument. status_agents reads compact "
            "local counts; wait_any(job_ids=[...]) and wait_all(job_ids=[...]) "
            "observe up to 20 jobs without resubmitting. Preserve the exact job_id "
            "and independently verify any reported success. "
            "Unknown remote outcomes must never be auto-retried.\n"
        )
    app = FastMCP(__app_name__, instructions=instructions)
    app._mcp_server.version = desktop.__version__
    from omnimcp.codex_usage import codex_usage

    app.tool(
        structured_output=False,
        annotations=ToolAnnotations(
            title="Codex account usage",
            readOnlyHint=True,
            destructiveHint=False,
            openWorldHint=True,
        ),
    )(codex_usage)
    for tool in desktop._OBSERVE_TOOLS:
        app.tool(
            structured_output=tool.__name__ not in {"screenshot", "zoom"},
            annotations=ToolAnnotations(
                title=desktop._TITLES[tool.__name__], readOnlyHint=True, openWorldHint=False
            ),
        )(tool)
    if not readonly:
        from omnimcp.chatgpt_agent import agent, chatgpt_agent
        from omnimcp.opencode import opencode

        app.tool(
            structured_output=False,
            annotations=ToolAnnotations(
                title="ChatGPT Project agent",
                readOnlyHint=False,
                destructiveHint=True,
                openWorldHint=True,
            ),
        )(chatgpt_agent)
        app.tool(
            structured_output=False,
            annotations=ToolAnnotations(
                title="ChatGPT Project agent (send and wait)",
                readOnlyHint=False,
                destructiveHint=True,
                openWorldHint=True,
            ),
        )(agent)

        app.tool(
            structured_output=False,
            annotations=ToolAnnotations(
                title="OpenCode subagent",
                readOnlyHint=False,
                destructiveHint=True,
                openWorldHint=True,
            ),
        )(opencode)
        acting = [
            desktop.pointer,
            desktop.keyboard,
            desktop.click_ui,
            desktop.hypr,
            desktop.launch,
            desktop.sequence,
        ]
        if desktop.CLIPBOARD:
            acting.append(desktop.clipboard)
        for tool in acting:
            app.tool(
                annotations=ToolAnnotations(
                    title=desktop._TITLES[tool.__name__], readOnlyHint=False, destructiveHint=True
                )
            )(tool)
    hide_validation_input(app)
    return app

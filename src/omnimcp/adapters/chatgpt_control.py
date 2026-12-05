"""Four compact operations on durable ChatGPT sessions."""

from omnimcp.chatgpt_sessions import controller
from omnimcp.core.registry import Fault


def send(
    ctx, prompt: str, chat: str = "", name: str = "", request_id: str = "", timeout_s: float = 600
):
    """Queue a prompt in an existing Project chat; spawn_agent explicitly creates new agents.
    request_id makes retries return the same durable job; conflicting input is rejected.
    """
    if not chat:
        raise Fault("agent_required", "Select an existing chat or explicitly spawn_agent.")
    return controller(ctx).send(ctx, prompt, chat, name, request_id, timeout_s)


def read(
    ctx, chat: str = "", job_id: str = "", wait_s: float = 0, cursor: str = "", length: int = 12000
):
    """Read a turn, wait up to 30s, page locally saved UTF-8 reports.
    No remote answer recovery. read(chat=...) selects that chat's latest turn.
    """
    return controller(ctx).read(ctx, chat, job_id, wait_s, cursor, length)


def list_chats(ctx, source: str = "local", limit: int = 20, cursor: str = ""):
    """List locally named chats or ordinary remote Project chats, with opaque pagination."""
    return controller(ctx).list(ctx, source, limit, cursor)


def cancel(ctx, chat: str = "", job_id: str = ""):
    """Cancel an unsent turn or stop local waiting; remote work may continue."""
    return controller(ctx).cancel(ctx, chat, job_id)


def agent(
    ctx,
    prompt: str = "",
    chat: str = "",
    request_id: str = "",
    job_id: str = "",
    wait_s: float = 25,
    action: str = "auto",
    agent_id: str = "",
    name: str = "",
    limit: int = 20,
    cursor: str = "",
    timeout_s: float = 600,
    job_ids: list[str] | None = None,
):
    """Persistent agent lifecycle: spawn_agent, send_input, wait_agent,
    list_agents, close_agent and resume_agent. Only explicit spawn creates agents.
    """
    return controller(ctx).agent(
        ctx,
        prompt,
        chat,
        request_id,
        job_id,
        wait_s,
        action,
        agent_id,
        name,
        limit,
        cursor,
        timeout_s,
        job_ids,
    )


def status_agents(ctx, limit: int = 20):
    """Fast local-only status and blocked queue visibility; no prompts or remote calls."""
    return controller(ctx).status_agents(limit=limit)


def wait_any(ctx, job_ids: list[str], wait_s: float = 0):
    """Read-only wait for first settled or blocked job among 1..20 local jobs."""
    return controller(ctx).wait_many(ctx, job_ids, wait_s=wait_s)


def wait_all(ctx, job_ids: list[str], wait_s: float = 0):
    """Read-only wait for all jobs to settle or need lead attention."""
    return controller(ctx).wait_many(ctx, job_ids, wait_s=wait_s, all_done=True)


def register(registry):
    for name, handler in [
        ("agent", agent),
        ("send", send),
        ("read", read),
        ("list", list_chats),
        ("cancel", cancel),
        ("status_agents", status_agents),
        ("wait_any", wait_any),
        ("wait_all", wait_all),
    ]:
        registry.add(
            "chatgpt." + name,
            handler,
            readonly=name in {"read", "list", "status_agents", "wait_any", "wait_all"},
            verification=(
                "Validated local report for this turn; independently verify agent effects."
            ),
        )

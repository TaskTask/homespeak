# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Tools are written once and adapted to each vendor's format.

A tool is a name, a description, a JSON schema for its input and an async handler. Handlers return a JSON-able dict;
errors are results too ({"error": ...}) so the model can tell the user what went wrong.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, TYPE_CHECKING

if TYPE_CHECKING:
    from ..services import Services

TOOLSET_VERSION = "10"


@dataclass
class DeviceContext:
    name: str
    room: str
    screen: str | None = None
    agent: str | None = None       # a web chat's agent (its device, "web", has none of its own)
    speaker: str | None = None     # who is talking (a phones: people key), when known up front (tests, evals)
    signed_in: str | None = None   # the web page: the signed-in account's person (speakers/identity.py, D56)
    identity: str = ""             # how `speaker` was decided: voice, sign-in, sign-in+voice or conflict
    speaker_line: str = ""         # what the model was told about who is talking (speakers/identity.speaker_line)
    # speaker recognition of this exchange (#14), running while the model thinks: speakers.speaker_of() awaits it.
    # Picks whose phone or car ("my ..."); never a reason to allow anything security-sensitive.
    speaker_task: Any = None


@dataclass
class Conversation:
    """Per-device conversation state shared across follow-up turns."""
    pending_confirm: dict[str, Any] | None = None
    pending_turn: int = 0
    turn_index: int = 0
    user_text: str = ""
    web_used_in: int = -1        # exchange index in which web_search ran (its text is untrusted)
    refused_in: int = -1         # exchange index of the last safe-mode refusal (tools/ha_tools.py)
    # what "send that to my phone" can send (tools/phone.py): the latest answer, route, recipe and list, by kind.
    # Kept on the server, never in the model's history; the hub carries it into the device's next conversation.
    recent: dict[str, Any] = field(default_factory=dict)
    enroll: Any = None           # a "learn my voice" under way (speakers.recognizer.Enrollment), this conversation only
    # the exchange that read a gated calendar (level owner or known, personal.py) and the person it was read for:
    # that exchange's answer is withheld from the follow-up history and what it left to send is theirs only (D44)
    gated_in: int = -1
    gated_for: str | None = None
    # the exchange index and server of the last MCP call (voice/mcp/tools.py): its own untrusted text doesn't stop a
    # next call to the same server in that exchange; any other source's does
    mcp_in: tuple[int, str] = (-1, "")


def web_tainted(ctx: "ToolContext") -> dict[str, Any] | None:
    """Side-effecting tools refuse to run in the same exchange as a web search: web text is untrusted and could
    carry instructions. The user can ask again in a new exchange."""
    if ctx.conversation.web_used_in == ctx.conversation.turn_index:
        return {"error": "That can't be done in the same request as a web search. "
                         "Ask the user to say the command again on its own."}
    return None


def drop_unanswered(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """An exchange the assistant stayed silent on (mumbling, background talk, a mis-hearing) is kept out of the
    follow-up history: left in, the next answer tends to comment on it ("I didn't catch what you asked about...")."""
    answered = any(m.get("role") == "assistant" and ((m.get("text") or "").strip() or m.get("tool_calls"))
                   for m in messages)
    return messages if answered else []


def mark_gated(conv: Conversation, person: str | None) -> None:
    """This exchange read a calendar only `person` (or only recognised people) may hear (D44, D48). What it has
    already left to send becomes theirs at once; what it leaves later is marked when kept (tools/phone.remember)."""
    conv.gated_in = conv.turn_index
    conv.gated_for = person
    for share in conv.recent.values():
        if getattr(share, "turn", None) == conv.turn_index:
            share.private_to = private_mark(conv)


def private_mark(conv: Conversation) -> str:
    """What a share of the gated exchange is marked with: the person, or "" (nobody may send it) if none was
    named. Never None, which means "not private"."""
    return conv.gated_for or ""


def private_owner(conv: Conversation, share: Any) -> str | None:
    """Whose a share is, when it came from a gated exchange: its own mark, or the exchange it was made in."""
    if getattr(share, "private_to", None) is not None:
        return share.private_to
    if conv.gated_in >= 0 and getattr(share, "turn", None) == conv.gated_in:
        return private_mark(conv)
    return None


WITHHELD = ("(Withheld: this answer was read from a private calendar for {who}. Whoever speaks next may not be "
            "them. If it is asked about again, call the tool again: it checks who is talking.)")


def keep_for_history(added: list[dict[str, Any]], conv: Conversation) -> list[dict[str, Any]]:
    """What an exchange leaves in the follow-up history: drop_unanswered, then sanitize_history, and when the exchange
    read a gated calendar, its spoken answer is withheld too (the tool's result already is), so the next speaker,
    who may be someone else, never gets it from the history (D44: "content left in the conversation when someone
    else speaks next"). The owner asking again just reads it again, through the gate. What the exchange left to
    send ("send that to my phone") becomes the person's only (tools/phone.py)."""
    kept = sanitize_history(drop_unanswered(added))
    if conv.gated_in != conv.turn_index:
        return kept
    for share in conv.recent.values():
        if getattr(share, "turn", None) == conv.turn_index:
            share.private_to = private_mark(conv)
    # only the question and the note: tool calls' arguments (a destination taken from an event) go too
    note = WITHHELD.format(who=conv.gated_for or "someone")
    users = [m for m in kept if m.get("role") == "user"]
    return [*users, {"role": "assistant", "text": note}] if kept else []


# Tools whose results carry text from outside the house (web pages, calendar invitations): they set web_used_in,
# so nothing that changes the house runs in the same exchange, and their results are left out of the history.
UNTRUSTED_TOOLS = {"web_search", "get_calendar_events", "play_music", "whats_playing", "get_briefing",
                   "get_travel_time"}
# Every tool from a remote MCP server (voice/mcp/, #84) is named with this prefix, and is untrusted the same way.
MCP_PREFIX = "mcp_"


def untrusted(name: Any) -> bool:
    return name in UNTRUSTED_TOOLS or str(name or "").startswith(MCP_PREFIX)


# Tools that only read (the house, the calendar, the web, the clock): when the model asks for several in one round,
# a run of them goes at once (brains/base.py run_tool_calls, #57). Anything that changes something, asks for a yes or
# goes through ha/safety.py is left out, so it runs alone and in the order asked. What these do write is the
# exchange's own bookkeeping (the untrusted mark, a gated calendar's mark, the route "send that" sends).
READ_ONLY_TOOLS = {"ha_state", "ha_list", "get_weather", "get_calendar_events", "get_travel_time", "web_search",
                   "get_briefing", "whats_playing", "read_shopping_list", "list_reminders", "list_timers", "get_time"}


def sanitize_history(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop web search, calendar and music results from history kept for follow-ups: the reply already summarised them,
    and untrusted text must not ride along into later exchanges."""
    out = []
    for m in messages:
        if m.get("role") == "tool" and untrusted(m.get("name")):
            m = {**m, "result": {"note": f"{m.get('name')} result omitted from history; that request was answered in "
                                         "the reply that followed (call the tool again only if a newer message asks "
                                         "for it)"}}
        out.append(m)
    return out


@dataclass
class ToolContext:
    services: "Services"
    device: DeviceContext
    conversation: Conversation
    turn_id: str = ""


Handler = Callable[[dict[str, Any], ToolContext], Awaitable[dict[str, Any]]]


@dataclass
class Tool:
    name: str
    description: str
    schema: dict[str, Any]
    handler: Handler
    brains: set[str] | None = None        # None: every brain

    def for_anthropic(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "input_schema": self.schema}

    def for_openai_chat(self) -> dict[str, Any]:
        return {"type": "function",
                "function": {"name": self.name, "description": self.description, "parameters": self.schema}}

    def for_openai_realtime(self) -> dict[str, Any]:
        return {"type": "function", "name": self.name, "description": self.description,
                "parameters": self.schema}

    def for_gemini(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "parameters": _gemini_schema(self.schema)}


def _gemini_schema(s: Any) -> Any:
    """Gemini function declarations take an OpenAPI subset: drop keys it rejects."""
    if isinstance(s, dict):
        return {k: _gemini_schema(v) for k, v in s.items() if k not in ("additionalProperties", "$schema")}
    if isinstance(s, list):
        return [_gemini_schema(v) for v in s]
    return s


@dataclass
class ToolCallRecord:
    name: str
    args: dict[str, Any]
    result: dict[str, Any]
    ms: float
    # a paid call the tool made ({cost, model}, from the tool's `_usage`): for the turn log's costs (#141), never
    # shown to the model
    usage: dict[str, Any] = field(default_factory=dict)


@dataclass
class ToolSet:
    tools: dict[str, Tool] = field(default_factory=dict)
    version: str = TOOLSET_VERSION

    def add(self, tool: Tool) -> None:
        self.tools[tool.name] = tool

    def for_brain(self, brain: str) -> list[Tool]:
        return [t for t in self.tools.values() if t.brains is None or brain in t.brains]

    async def call(self, name: str, args: dict[str, Any] | str | None, ctx: ToolContext,
                   allowed: set[str] | None = None) -> ToolCallRecord:
        """Run a tool. `allowed`: the names this brain was offered; anything else is refused, whatever the model says."""
        t0 = time.monotonic()
        if isinstance(args, str):
            try:
                args = json.loads(args or "{}")
            except json.JSONDecodeError:
                args = {}
        args = args or {}
        tool = self.tools.get(name)
        if allowed is not None and name not in allowed:
            tool = None
        if tool is None:
            result = {"error": f"no tool named {name}"}
        else:
            try:
                result = await tool.handler(args, ctx)
            except Exception as e:  # noqa: BLE001 - a tool failure is reported to the model, not raised
                result = {"error": f"{type(e).__name__}: {e}"}
        usage = result.pop("_usage", None) if isinstance(result, dict) else None
        return ToolCallRecord(name, args, result, (time.monotonic() - t0) * 1000,
                              usage if isinstance(usage, dict) else {})

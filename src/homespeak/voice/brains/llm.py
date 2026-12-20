# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Streaming chat LLMs with tool use, behind one small interface.

Messages are kept in a neutral form and converted per vendor:
  {"role": "user", "text": str}
  {"role": "assistant", "text": str, "tool_calls": [{"id", "name", "args"}]}
  {"role": "tool", "id": str, "name": str, "result": dict}
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Protocol

import aiohttp

from ..keys import key
from ..tools.base import Tool

# Room for one answer: a show_recipe call carries the whole recipe (often 500+ tokens of arguments). At 400 its
# arguments were cut off mid-JSON, parsed as {}, and no recipe ever reached the screen (found re-recording the
# evals, Dec 14). Spoken replies stay short because the prompt says so, not because of this.
MAX_TOKENS = 2000


@dataclass
class LLMEvent:
    kind: str                        # text | tool_call | done
    text: str = ""
    tool_call: dict[str, Any] | None = None
    usage: dict[str, Any] = field(default_factory=dict)


class LLM(Protocol):
    model: str

    # tool_choice="none": the tools are listed but the model must answer in words (the chain's last round)
    def stream(self, system: str, messages: list[dict[str, Any]], tools: list[Tool],
               tool_choice: str | None = None) -> AsyncIterator[LLMEvent]: ...


class LLMError(RuntimeError):
    pass


# ---------------------------------------------------------------- OpenAI-compatible (OpenRouter, OpenAI)
def to_openai_messages(system: str, messages: list[dict[str, Any]], cache: bool = False) -> list[dict[str, Any]]:
    sys_msg: dict[str, Any] = {"role": "system", "content": system}
    if cache:  # OpenRouter passes cache_control through to Anthropic
        sys_msg["content"] = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
    out = [sys_msg]
    for m in messages:
        if m["role"] == "user":
            out.append({"role": "user", "content": m["text"]})
        elif m["role"] == "assistant":
            a: dict[str, Any] = {"role": "assistant", "content": m.get("text") or ""}
            if m.get("tool_calls"):
                a["tool_calls"] = [{"id": c["id"], "type": "function",
                                    "function": {"name": c["name"], "arguments": json.dumps(c["args"])}}
                                   for c in m["tool_calls"]]
            out.append(a)
        elif m["role"] == "tool":
            out.append({"role": "tool", "tool_call_id": m["id"], "content": json.dumps(m["result"])})
    return out


class OpenAIChatLLM:
    """Chat Completions with streaming tool calls. OpenRouter by default (Claude, Gemini and others)."""

    def __init__(self, model: str, api_key: str | None = None, base_url: str = "https://openrouter.ai/api/v1",
                 key_env: str = "OPENROUTER_API_KEY", max_tokens: int = MAX_TOKENS, effort: str | None = None,
                 session: aiohttp.ClientSession | None = None, extra: dict[str, Any] | None = None):
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key or os.environ.get(key_env, "") or key("openrouter")
        self.max_tokens = max_tokens
        self.effort = effort
        self.extra = extra or {}
        self._session = session

    async def stream(self, system: str, messages: list[dict[str, Any]], tools: list[Tool],
                     tool_choice: str | None = None) -> AsyncIterator[LLMEvent]:
        if not self.api_key:
            raise LLMError("no API key for the LLM")
        body: dict[str, Any] = {
            "model": self.model, "stream": True, "max_tokens": self.max_tokens,
            "messages": to_openai_messages(system, messages, cache=self.model.startswith("anthropic/")),
            **self.extra,
        }
        if tools:
            body["tools"] = [t.for_openai_chat() for t in tools]
            if tool_choice:
                body["tool_choice"] = tool_choice
        if self.effort and "openrouter" in self.base_url:
            body["reasoning"] = {"effort": self.effort} if self.effort != "none" else {"enabled": False}
        if "openrouter" in self.base_url:
            body["usage"] = {"include": True}
        session = self._session or aiohttp.ClientSession()
        try:
            async with session.post(f"{self.base_url}/chat/completions", json=body,
                                    headers={"Authorization": f"Bearer {self.api_key}",
                                             "X-Title": "nightstand-voice"},
                                    timeout=aiohttp.ClientTimeout(total=60, sock_read=30)) as r:
                if r.status != 200:
                    raise LLMError(f"{r.status}: {(await r.text())[:300]}")
                calls: dict[int, dict[str, Any]] = {}
                usage: dict[str, Any] = {}
                async for raw in r.content:
                    line = raw.decode().strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    chunk = json.loads(data)
                    if chunk.get("error"):
                        raise LLMError(str(chunk["error"])[:300])
                    if chunk.get("usage"):
                        usage = chunk["usage"]
                    for ch in chunk.get("choices") or []:
                        delta = ch.get("delta") or {}
                        if delta.get("content"):
                            yield LLMEvent("text", text=delta["content"])
                        for tc in delta.get("tool_calls") or []:
                            c = calls.setdefault(tc.get("index", 0), {"id": "", "name": "", "args": ""})
                            c["id"] = tc.get("id") or c["id"]
                            fn = tc.get("function") or {}
                            c["name"] += fn.get("name") or ""
                            c["args"] += fn.get("arguments") or ""
                for i in sorted(calls):
                    c = calls[i]
                    try:
                        args = json.loads(c["args"] or "{}")
                    except json.JSONDecodeError:
                        args = {}
                    yield LLMEvent("tool_call", tool_call={"id": c["id"] or f"call_{i}", "name": c["name"],
                                                           "args": args})
                yield LLMEvent("done", usage=usage)
        finally:
            if self._session is None:
                await session.close()


# ---------------------------------------------------------------- Anthropic (direct)
def to_anthropic_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for m in messages:
        if m["role"] == "user":
            out.append({"role": "user", "content": [{"type": "text", "text": m["text"]}]})
        elif m["role"] == "assistant":
            content: list[dict[str, Any]] = []
            if m.get("text"):
                content.append({"type": "text", "text": m["text"]})
            for c in m.get("tool_calls") or []:
                content.append({"type": "tool_use", "id": c["id"], "name": c["name"], "input": c["args"]})
            out.append({"role": "assistant", "content": content})
        elif m["role"] == "tool":
            block = {"type": "tool_result", "tool_use_id": m["id"], "content": json.dumps(m["result"])}
            if out and out[-1]["role"] == "user" and out[-1]["content"][0].get("type") == "tool_result":
                out[-1]["content"].append(block)
            else:
                out.append({"role": "user", "content": [block]})
    return out


class AnthropicLLM:
    def __init__(self, model: str, api_key: str | None = None, max_tokens: int = MAX_TOKENS, effort: str | None = None):
        import anthropic
        self.model = model
        self.max_tokens = max_tokens
        self.effort = effort
        self.client = anthropic.AsyncAnthropic(api_key=api_key or os.environ.get("ANTHROPIC_API_KEY"))

    async def stream(self, system: str, messages: list[dict[str, Any]], tools: list[Tool],
                     tool_choice: str | None = None) -> AsyncIterator[LLMEvent]:
        tool_defs = [t.for_anthropic() for t in tools]
        if tool_defs:
            tool_defs[-1] = {**tool_defs[-1], "cache_control": {"type": "ephemeral"}}
        kwargs: dict[str, Any] = {}
        if self.effort:
            kwargs["output_config"] = {"effort": self.effort}
        if tool_choice and tool_defs:
            kwargs["tool_choice"] = {"type": tool_choice}
        async with self.client.messages.stream(
            model=self.model, max_tokens=self.max_tokens,
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=to_anthropic_messages(messages), tools=tool_defs, **kwargs,
        ) as s:
            async for ev in s:
                if ev.type == "content_block_delta" and getattr(ev.delta, "type", "") == "text_delta":
                    yield LLMEvent("text", text=ev.delta.text)
            final = await s.get_final_message()
        for b in final.content:
            if b.type == "tool_use":
                yield LLMEvent("tool_call", tool_call={"id": b.id, "name": b.name, "args": b.input})
        yield LLMEvent("done", usage=final.usage.model_dump() if final.usage else {})


# ---------------------------------------------------------------- scripted (tests, replay)
class ScriptedLLM:
    """Replays a fixed list of responses; each response is a list of LLMEvents. Records what it was sent."""

    def __init__(self, responses: list[list[LLMEvent]], model: str = "scripted"):
        self.responses = list(responses)
        self.model = model
        self.requests: list[dict[str, Any]] = []

    async def stream(self, system: str, messages: list[dict[str, Any]], tools: list[Tool],
                     tool_choice: str | None = None) -> AsyncIterator[LLMEvent]:
        self.requests.append({"system": system, "messages": json.loads(json.dumps(messages)),
                              "tools": [t.name for t in tools], "tool_choice": tool_choice})
        if not self.responses:
            raise LLMError("scripted LLM ran out of responses")
        for ev in self.responses.pop(0):
            yield ev


def make_llm(cfg: dict[str, Any]) -> LLM:
    vendor = cfg.get("vendor", "openrouter")
    if vendor == "openrouter":
        return OpenAIChatLLM(cfg["model"], effort=cfg.get("effort"), max_tokens=cfg.get("max_tokens", MAX_TOKENS))
    if vendor == "anthropic":
        return AnthropicLLM(cfg["model"], effort=cfg.get("effort"), max_tokens=cfg.get("max_tokens", MAX_TOKENS))
    raise ValueError(f"unknown llm vendor {vendor}")

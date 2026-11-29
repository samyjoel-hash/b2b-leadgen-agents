"""Claude agent runtime: a tool-use loop on the Anthropic Messages API.

- One `AgentSpec` per role (model, effort, system prompt, tools, optional JSON output schema).
- Client tools are plain Python functions; Anthropic's server-side web search runs on their side.
- The loop handles `tool_use`, `pause_turn`, `max_tokens` and `refusal`, caches the stable system
  prompt, records token usage, and enables server-side refusal fallbacks on the models that support them.

The Anthropic client is injected, so tests run with a scripted fake and no network.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

log = logging.getLogger(__name__)

WEB_SEARCH = "web_search_20260209"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
# server-side fallbacks exist for these families (not for Haiku)
_FALLBACK_MODELS = ("claude-opus-", "claude-sonnet-", "claude-fable-")
MAX_TOOL_RESULT_CHARS = 12_000


class AgentError(RuntimeError):
    pass


class AgentRefused(AgentError):
    pass


@dataclass
class Tool:
    name: str
    description: str
    input_schema: Dict[str, Any]
    fn: Callable[..., Any]

    def definition(self) -> Dict[str, Any]:
        return {"name": self.name, "description": self.description, "input_schema": self.input_schema}


def schema(properties: Dict[str, Any], required: Optional[List[str]] = None) -> Dict[str, Any]:
    """Small helper for JSON schemas with `additionalProperties: false`."""
    return {"type": "object", "properties": properties,
            "required": required if required is not None else list(properties),
            "additionalProperties": False}


@dataclass
class AgentSpec:
    name: str
    model: str
    system: str
    tools: List[Tool] = field(default_factory=list)
    effort: str = "medium"                      # low | medium | high | xhigh | max
    web_search_uses: int = 0                    # 0 = no web search for this agent
    output_schema: Optional[Dict[str, Any]] = None
    max_turns: int = 30
    max_tokens: int = 16_000


@dataclass
class AgentResult:
    text: str
    data: Optional[Dict[str, Any]]
    turns: int
    input_tokens: int
    output_tokens: int


class Agent:
    def __init__(self, client: Any, spec: AgentSpec, on_usage: Optional[Callable[[str, int, int], None]] = None,
                 on_event: Optional[Callable[[str, str], None]] = None):
        self.client = client
        self.spec = spec
        self.on_usage = on_usage
        self.on_event = on_event or (lambda kind, text: None)
        self._tools = {t.name: t for t in spec.tools}

    # ---- request building --------------------------------------------------------------
    def _tool_defs(self) -> List[Dict[str, Any]]:
        defs = [t.definition() for t in sorted(self.spec.tools, key=lambda t: t.name)]  # stable order for caching
        if self.spec.web_search_uses:
            defs.append({"type": WEB_SEARCH, "name": "web_search", "max_uses": self.spec.web_search_uses})
        return defs

    def _request(self, messages: List[Dict[str, Any]]) -> Dict[str, Any]:
        output_config: Dict[str, Any] = {"effort": self.spec.effort}
        if self.spec.output_schema:
            output_config["format"] = {"type": "json_schema", "schema": self.spec.output_schema}
        req: Dict[str, Any] = {
            "model": self.spec.model,
            "max_tokens": self.spec.max_tokens,
            "system": [{"type": "text", "text": self.spec.system, "cache_control": {"type": "ephemeral"}}],
            "messages": messages,
            "output_config": output_config,
        }
        tools = self._tool_defs()
        if tools:
            req["tools"] = tools
        if self.spec.model.startswith(_FALLBACK_MODELS):
            req["betas"] = [FALLBACK_BETA]
            req["fallbacks"] = "default"
        return req

    def _create(self, messages: List[Dict[str, Any]]) -> Any:
        req = self._request(messages)
        if "betas" in req:
            return self.client.beta.messages.create(**req)
        return self.client.messages.create(**req)

    # ---- tools ---------------------------------------------------------------------
    def _run_tool(self, block: Any) -> Dict[str, Any]:
        tool = self._tools.get(block.name)
        args = block.input if isinstance(block.input, dict) else {}
        if tool is None:
            content, is_error = f"Unknown tool {block.name}", True
        else:
            try:
                out = tool.fn(**args)
                content = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False, default=str)
                is_error = False
            except Exception as e:  # a failing tool is information for the model, not a crash
                log.warning("tool %s failed: %s", block.name, e)
                content, is_error = f"{type(e).__name__}: {e}", True
        if len(content) > MAX_TOOL_RESULT_CHARS:
            content = content[:MAX_TOOL_RESULT_CHARS] + "\n[truncated]"
        self.on_event("tool", f"{block.name}({json.dumps(args, ensure_ascii=False)[:300]})"
                              f"{' -> error' if is_error else ''}")
        result = {"type": "tool_result", "tool_use_id": block.id, "content": content}
        if is_error:
            result["is_error"] = True
        return result

    # ---- loop ------------------------------------------------------------------------
    def run(self, task: str) -> AgentResult:
        messages: List[Dict[str, Any]] = [{"role": "user", "content": task}]
        tokens_in = tokens_out = 0
        for turn in range(1, self.spec.max_turns + 1):
            response = self._create(messages)
            usage = getattr(response, "usage", None)
            if usage is not None:
                i, o = int(getattr(usage, "input_tokens", 0) or 0), int(getattr(usage, "output_tokens", 0) or 0)
                tokens_in += i
                tokens_out += o
                if self.on_usage:
                    self.on_usage(getattr(response, "model", self.spec.model), i, o)

            stop = response.stop_reason
            if stop == "refusal":
                details = getattr(response, "stop_details", None)
                raise AgentRefused(f"{self.spec.name} refused: {getattr(details, 'category', None)}")

            messages.append({"role": "assistant", "content": response.content})

            if stop == "pause_turn":  # a long server-side tool turn: send it back to continue
                continue
            if stop == "tool_use":
                results = [self._run_tool(b) for b in response.content if b.type == "tool_use"]
                messages.append({"role": "user", "content": results})  # all results in one message
                continue
            if stop == "max_tokens":
                raise AgentError(f"{self.spec.name} hit max_tokens on turn {turn}")

            text = "".join(b.text for b in response.content if b.type == "text").strip()
            data = None
            if self.spec.output_schema:
                try:
                    data = json.loads(text)
                except ValueError as e:
                    raise AgentError(f"{self.spec.name} returned invalid JSON: {e}") from e
            return AgentResult(text, data, turn, tokens_in, tokens_out)
        raise AgentError(f"{self.spec.name} did not finish within {self.spec.max_turns} turns")


def make_client() -> Any:
    """The real Anthropic client (reads ANTHROPIC_API_KEY or an `ant auth login` profile)."""
    import anthropic  # imported lazily so the rest of the package works without the SDK

    return anthropic.Anthropic(max_retries=4)

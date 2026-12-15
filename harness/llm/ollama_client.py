from __future__ import annotations

import json
import os

from .base import DEFAULT_EFFORTS, ChatResponse, LLMClient, ThinkingCaps, ToolCall, parse_tool_args
from .http import HTTPClient, LLMHTTPError, normalize_base_url

# Message fields Ollama's /api/chat understands (the ollama SDK kept exactly these).
_MESSAGE_FIELDS = ("role", "content", "thinking", "images", "tool_name", "tool_calls")


def _is_qwen(model: str) -> bool:
    return "qwen" in model.lower()


def _xml_escape_str(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _xml_escape_args(obj: object) -> object:
    """Recursively escape XML special chars in string values within a tool-call argument structure."""
    if isinstance(obj, dict):
        return {k: _xml_escape_args(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_xml_escape_args(v) for v in obj]
    if isinstance(obj, str):
        return _xml_escape_str(obj)
    return obj


def _xml_escape_for_ollama(messages: list[dict]) -> list[dict]:
    """Return a shallow copy of messages with XML-special characters escaped for Qwen3's template.

    Qwen3's Ollama template wraps tool results in <tool_response>…</tool_response> XML and
    embeds past tool-call arguments in XML-like structure.  Unescaped < > & in either location
    broke the XML parser of one such template and produced a 500.  We escape only the copy sent
    to the API — the caller's stored messages keep the correct, unescaped content so history is
    accurate.  Only for a model whose server answered that 500 (OllamaClient.chat): the escaped
    copy is what the model reads, and it copied `&lt;` from tool results into its edits."""
    result = []
    for m in messages:
        role = m.get("role")
        if role == "tool" and isinstance(m.get("content"), str):
            m = dict(m)
            m["content"] = _xml_escape_str(m["content"])
        elif role == "assistant" and m.get("tool_calls"):
            m = dict(m)
            m["tool_calls"] = [
                {"function": {
                    "name": tc["function"]["name"],
                    "arguments": _xml_escape_args(tc["function"]["arguments"]),
                }}
                for tc in m["tool_calls"]
            ]
        result.append(m)
    return result


class OllamaClient(LLMClient):
    """Adapter for Ollama's native REST API: /api/chat, /api/show, /api/tags."""

    provider_name = "ollama"

    def __init__(self, host: str, model: str, auth_token: str | None = None):
        super().__init__(host=host, model=model, auth_token=auth_token)
        self._client = self._make_client()

    def _headers(self) -> dict:
        # OLLAMA_API_KEY is the ollama SDK's fallback for a key that was not set.
        token = self._auth_token or os.environ.get("OLLAMA_API_KEY")
        return {"Authorization": f"Bearer {token}"} if token else {}

    def _make_client(self, host: str | None = None) -> HTTPClient:
        return HTTPClient(normalize_base_url(self.host if host is None else host, 11434),
                          self._headers())

    def set_host(self, host: str):
        # Built first: a bad URL raises ValueError before the working client is closed.
        client = self._make_client(host)
        self.host = host
        self._client.close()
        self._client = client
        self.forget_thinking_caps()

    def set_auth_token(self, token: str | None):
        self._auth_token = token
        self._client.headers = self._headers()

    def abort(self):
        """Close the underlying HTTP client to interrupt any in-flight request."""
        self._client.close()
        self._client = self._make_client()

    @staticmethod
    def _wire_messages(messages: list[dict]) -> list[dict]:
        """Keep only the fields /api/chat knows, and drop empty ones — what the
        ollama SDK did before sending."""
        out = []
        for m in messages:
            w = {k: m[k] for k in _MESSAGE_FIELDS if m.get(k)}
            if m.get("role") == "tool" and m.get("name") and "tool_name" not in w:
                w["tool_name"] = m["name"]   # the harness stores it as "name"
            if m.get("reasoning"):          # the model's own reasoning, sent back
                w["thinking"] = m["reasoning"]
            if "tool_calls" in w:
                w["tool_calls"] = [{"function": {"name": (tc.get("function") or {}).get("name", ""),
                                                 "arguments": (tc.get("function") or {}).get("arguments", {})}}
                                   for tc in w["tool_calls"]]
            out.append(w)
        return out

    def _show(self) -> dict:
        """POST /api/show for the model, reused for 5 s: the thinking and
        vision probes run back to back and need one answer, not two."""
        import time
        now = time.monotonic()
        cached = self.__dict__.get("_probe_cache")
        if cached and now - cached[0] < 5 and cached[1] == (self.host, self.model):
            return cached[2]
        info = self._client.request_json("POST", "/api/show", {"model": self.model})
        self._probe_cache = (now, (self.host, self.model), info)
        return info

    def _probe_thinking(self) -> ThinkingCaps:
        """/api/show: the `thinking` capability says `think` is accepted; effort
        words only where the template reads .ThinkLevel (gpt-oss), which also
        can't be told not to think."""
        try:
            info = self._show()
        except Exception:
            return ThinkingCaps()
        capabilities = info.get("capabilities")
        if not isinstance(capabilities, list):
            return ThinkingCaps()      # an older server that doesn't say
        if "thinking" not in capabilities:
            return ThinkingCaps(toggle=False, known=True)
        family = ((info.get("details") or {}).get("family") or "").lower()
        graded = "ThinkLevel" in (info.get("template") or "") or family == "gptoss"
        return ThinkingCaps(toggle=True, levels=DEFAULT_EFFORTS if graded else (),
                            can_disable=not graded, known=True)

    def _probe_vision(self) -> bool | None:
        """/api/show lists "vision" in the capabilities of a model that reads images."""
        try:
            capabilities = self._show().get("capabilities")
        except Exception:
            return None
        return "vision" in capabilities if isinstance(capabilities, list) else None

    def chat(self, messages: list[dict], tools: list[dict],
             think=None, num_ctx: int | None = None,
             on_delta=None) -> ChatResponse:
        # One Qwen3 Ollama template parsed message content as XML and failed (a
        # 500) on < > & in tool results and arguments.  Escaping the copy sent
        # avoids that, but the model then reads `&lt;` in code and copies it, so
        # it is done only for a model whose server answered with that error.
        escaped = self.__dict__.setdefault("_xml_escape_models", set())
        if self.model in escaped:
            return self._chat(_xml_escape_for_ollama(messages), tools, think, num_ctx, on_delta)
        try:
            return self._chat(messages, tools, think, num_ctx, on_delta)
        except LLMHTTPError as e:
            if not _is_qwen(self.model) or "xml" not in str(e).lower():
                raise
            escaped.add(self.model)
            return self._chat(_xml_escape_for_ollama(messages), tools, think, num_ctx, on_delta)

    def _chat(self, messages: list[dict], tools: list[dict], think, num_ctx, on_delta) -> ChatResponse:
        body: dict = {"model": self.model, "messages": self._wire_messages(messages),
                      "stream": on_delta is not None}
        if tools:
            body["tools"] = tools
        if num_ctx is not None:
            body["options"] = {"num_ctx": num_ctx}
        if self.max_output_tokens:
            body.setdefault("options", {})["num_predict"] = self.max_output_tokens
        think = self.wire_think(think)
        if think is not None:
            body["think"] = think
        client = self._client   # abort() swaps in a fresh one; keep reading this one
        if on_delta is None:
            return self._normalize(client.request_json("POST", "/api/chat", body, timeout=None))
        return self._consume_stream(self._json_lines(client.stream_lines("POST", "/api/chat", body)),
                                    on_delta)

    @staticmethod
    def _json_lines(lines):
        """One JSON object per line; an {"error": ...} line ends the stream."""
        for line in lines:
            if not line.strip():
                continue
            try:
                chunk = json.loads(line)
            except ValueError:
                continue
            if isinstance(chunk, dict) and chunk.get("error"):
                raise LLMHTTPError(str(chunk["error"]))
            yield chunk

    @classmethod
    def _consume_stream(cls, chunks, on_delta) -> ChatResponse:
        """Accumulate streamed chunks; the final chunk (done=True) carries the stats."""
        content: list[str] = []
        thinking: list[str] = []
        raw_calls: list = []
        last: dict = {}
        for chunk in chunks:
            msg = chunk.get("message") or {}
            if (t := msg.get("thinking")):
                thinking.append(t)
                on_delta("thinking", t)
            if (c := msg.get("content")):
                content.append(c)
                on_delta("content", c)
            raw_calls.extend(msg.get("tool_calls") or [])
            last = chunk
        return ChatResponse(
            content="".join(content),
            thinking="".join(thinking),
            tool_calls=cls._convert_calls(raw_calls),
            prompt_tokens=last.get("prompt_eval_count"),
            eval_tokens=last.get("eval_count"),
            done_reason=last.get("done_reason"),
        )

    @staticmethod
    def _convert_calls(raw_calls) -> list[ToolCall]:
        calls: list[ToolCall] = []
        for tc in raw_calls:
            fn = (tc or {}).get("function") or {}
            args = fn.get("arguments") or {}
            err = ""
            # Older Ollama versions return arguments as a raw JSON string.
            if isinstance(args, str):
                args, err = parse_tool_args(args)
            calls.append(ToolCall(name=fn.get("name", ""), arguments=args if isinstance(args, dict) else {},
                                  args_error=err))
        return calls

    @classmethod
    def _normalize(cls, response: dict) -> ChatResponse:
        msg = response.get("message") or {}
        return ChatResponse(
            content=msg.get("content") or "",
            thinking=msg.get("thinking") or "",
            tool_calls=cls._convert_calls(msg.get("tool_calls") or []),
            prompt_tokens=response.get("prompt_eval_count"),
            eval_tokens=response.get("eval_count"),
            done_reason=response.get("done_reason"),
        )

    def context_length(self) -> int | None:
        """Return the model's native context window size, or None if unavailable."""
        try:
            info = self._client.request_json("POST", "/api/show", {"model": self.model})
            for key, value in (info.get("model_info") or {}).items():
                if "context_length" in key and isinstance(value, int):
                    return value
        except Exception:
            pass
        return None

    def loaded_models(self) -> list[str]:
        """The models Ollama holds in memory (/api/ps)."""
        try:
            models = self._client.request_json("GET", "/api/ps").get("models") or []
            return [m.get("model") or m.get("name") for m in models
                    if isinstance(m, dict) and (m.get("model") or m.get("name"))]
        except Exception:
            return []

    def server_load(self, in_box: bool = False) -> dict | None:
        """/api/ps: each model in memory with its size, the part in VRAM and
        when Ollama unloads it."""
        try:
            models = self._client.request_json("GET", "/api/ps").get("models") or []
        except Exception:
            return None
        rows = []
        for m in models[:20]:
            if not isinstance(m, dict):
                continue
            num = lambda k: m.get(k) if isinstance(m.get(k), int) else None  # noqa: E731
            rows.append({"name": str(m.get("model") or m.get("name") or "")[:200],
                         "size": num("size"), "vram": num("size_vram"),
                         "context": num("context_length"),
                         "expires": str(m.get("expires_at") or "")[:40]})
        return {"kind": "ollama", "models": rows}

    def list_models(self) -> list[str]:
        """Return the available model names, or an empty list if the host is
        unreachable.  The caller (/model) reports the failure — an error string
        must never leak into the list and be shown as a selectable model."""
        try:
            models = self._client.request_json("GET", "/api/tags").get("models") or []
            return sorted(m.get("model") or m.get("name") for m in models
                          if isinstance(m, dict) and (m.get("model") or m.get("name")))
        except Exception:
            return []

from __future__ import annotations

import base64
import json
import re

from .base import (DEFAULT_EFFORTS, EFFORT_LEVELS, ChatResponse, LLMClient, ThinkingCaps,
                   ToolCall, parse_tool_args)
from .http import HTTPClient, normalize_base_url


def _template_efforts(template: str) -> tuple[str, ...]:
    """The effort words a chat template checks reasoning_effort against, least
    to most; () when it names fewer than two (gpt-oss only names its default).
    Qwen3.8 lists them in a `not in ('xhigh', 'medium', 'low')` guard and
    raises on anything else, so an allow-list like that wins over every word
    the template happens to mention (it also maps 'high' to 'xhigh')."""
    words = "|".join(EFFORT_LEVELS)
    found: set[str] = set()
    for m in re.finditer(r"\bin\s*[\(\[]([^\)\]]*)[\)\]]", template):
        listed = set(re.findall(rf"['\"]({words})['\"]", m.group(1)))
        if len(listed) >= 2:
            found = listed
            break
    else:
        for line in template.splitlines():
            if "effort" in line:
                found |= set(re.findall(rf"['\"]({words})['\"]", line))
    return tuple(lv for lv in EFFORT_LEVELS if lv in found) if len(found) >= 2 else ()


def _prompt_cost(usage: dict, timings: dict) -> dict:
    """ChatResponse's cached_tokens / prompt_ms: the OpenAI-style usage detail
    when the server sends it, else llama.cpp's own `timings`."""
    cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
    if not isinstance(cached, int):
        cached = timings.get("cache_n")
    ms = timings.get("prompt_ms")
    return {"cached_tokens": cached if isinstance(cached, int) else None,
            "prompt_ms": float(ms) if isinstance(ms, (int, float)) else None}


def _image_mime(b64: str) -> str:
    """The MIME type of a base64 image, from its first bytes."""
    try:
        head = base64.b64decode(b64[:24])
    except ValueError:
        return "image/png"
    if head.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if head.startswith(b"GIF8"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


def _with_images(msg: dict, images: list[str]) -> dict:
    """An OpenAI message whose content is text plus image_url parts (base64 data
    URLs, which llama-server decodes for a model started with --mmproj)."""
    text = msg.get("content") or ""
    parts: list[dict] = [{"type": "text", "text": text}] if text else []
    parts += [{"type": "image_url", "image_url": {"url": f"data:{_image_mime(b)};base64,{b}"}}
              for b in images]
    return {**msg, "content": parts}


class LlamaCppClient(LLMClient):
    """Adapter for a running llama.cpp server via its OpenAI-compatible API.

    Talks to `{host}/v1/chat/completions` for chat, `{host}/props` for the
    server's context size, and `{host}/v1/models` for the loaded model list.

    Note: tool calling needs the server's Jinja chat templates. Current builds
    enable them by default; older builds need `--jinja`, and `--no-jinja`
    breaks tool calls. `reasoning_content` is populated under the default
    `--reasoning-format auto`; with `none`, thinking is recovered from <think>
    tags downstream."""

    provider_name = "llama.cpp"
    # A llama.cpp server serves the single model it was launched with; the
    # request's `model` field is ignored, so runtime switching is unsupported.
    can_switch_model = False

    def __init__(self, host: str, model: str, auth_token: str | None = None):
        super().__init__(host=host, model=model, auth_token=auth_token)
        self._client = self._make_client()

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self._auth_token}"} if self._auth_token else {}

    def _make_client(self, host: str | None = None) -> HTTPClient:
        # Streams have no read timeout (generation can take a long time); abort()
        # closes the client to interrupt an in-flight request instead.
        return HTTPClient(normalize_base_url(self.host if host is None else host, 8080),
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
    def _to_openai_messages(messages: list[dict]) -> list[dict]:
        """Translate the harness's canonical (Ollama-minimal) history into the
        strict OpenAI shape llama.cpp's endpoint requires:

        - assistant tool calls need an `id` and `type: "function"`, and their
          `arguments` must be a JSON *string* (not a dict);
        - each following `tool` result needs a `tool_call_id` linking it back to
          the call it answers;
        - reasoning the harness sends back (`reasoning`) goes in
          `reasoning_content`, where the chat template looks for it;
        - `images` (base64, Ollama's field) become image_url content parts.

        The harness emits an assistant turn's tool calls followed immediately by
        their results in order, so a FIFO of generated ids pairs them up."""
        out: list[dict] = []
        pending_ids: list[str] = []   # call ids awaiting their tool results
        counter = 0
        for m in messages:
            role = m.get("role")
            if role == "assistant" and m.get("tool_calls"):
                new_calls = []
                for tc in m["tool_calls"]:
                    fn = tc.get("function", {})
                    args = fn.get("arguments", {})
                    if not isinstance(args, str):
                        args = json.dumps(args)
                    cid = f"call_{counter}"
                    counter += 1
                    pending_ids.append(cid)
                    new_calls.append({
                        "id": cid,
                        "type": "function",
                        "function": {"name": fn.get("name", ""), "arguments": args},
                    })
                out.append({"role": "assistant",
                            "content": m.get("content"),
                            "tool_calls": new_calls}
                           | ({"reasoning_content": m["reasoning"]} if m.get("reasoning") else {}))
            elif role == "tool":
                if pending_ids:
                    cid = pending_ids.pop(0)
                else:
                    cid = f"call_{counter}"
                    counter += 1
                msg = {"role": "tool", "tool_call_id": cid, "content": m.get("content", "")}
                out.append(_with_images(msg, m["images"]) if m.get("images") else msg)
            elif role == "assistant" and "reasoning" in m:
                out.append({k: v for k, v in m.items() if k != "reasoning"}
                           | ({"reasoning_content": m["reasoning"]} if m["reasoning"] else {}))
            elif m.get("images"):
                out.append(_with_images({k: v for k, v in m.items() if k != "images"}, m["images"]))
            else:
                out.append(m)
        return out

    def _props(self) -> dict:
        """GET /props, reused for 5 s: the thinking and vision probes run
        back to back (refresh_backend) and need one answer, not two."""
        import time
        now = time.monotonic()
        cached = self.__dict__.get("_probe_cache")
        if cached and now - cached[0] < 5 and cached[1] == self.host:
            return cached[2]
        props = self._client.request_json("GET", "/props")
        self._probe_cache = (now, self.host, props)
        return props

    def _probe_thinking(self) -> ThinkingCaps:
        """/props: the template's `enable_thinking` switch (Qwen3-style) and
        the server's own `supports_reasoning_effort` (gpt-oss, Qwen3.8), with
        the effort words read from the template itself."""
        try:
            props = self._props()
        except Exception:
            return ThinkingCaps()
        template = props.get("chat_template") or ""
        if not template:
            return ThinkingCaps()      # an older server that doesn't say
        caps = props.get("chat_template_caps") or {}
        levels = ()
        if caps.get("supports_reasoning_effort") or "reasoning_effort" in template:
            levels = _template_efforts(template) or DEFAULT_EFFORTS
        toggle = "enable_thinking" in template
        return ThinkingCaps(toggle=toggle, levels=levels, can_disable=toggle, known=True)

    def _probe_vision(self) -> bool | None:
        """/props: `modalities.vision` is true when the server was started with
        a multimodal projector (--mmproj)."""
        try:
            modalities = self._props().get("modalities")
        except Exception:
            return None
        return bool(modalities.get("vision")) if isinstance(modalities, dict) else None

    def chat(self, messages: list[dict], tools: list[dict],
             think=None, num_ctx: int | None = None,
             on_delta=None) -> ChatResponse:
        payload: dict = {
            "model": self.model,
            "messages": self._to_openai_messages(messages),
            "stream": False,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        # llama.cpp fixes the context window at server launch, so num_ctx is not
        # applicable and is intentionally ignored here.
        # Both go to the chat template: Qwen3-style templates read
        # enable_thinking, gpt-oss-style ones reasoning_effort.
        think = self.wire_think(think)
        toggle = self.thinking_caps().toggle or not self.thinking_caps().known
        if isinstance(think, bool):
            if toggle:   # True without a switch: the template's default is thinking
                payload["chat_template_kwargs"] = {"enable_thinking": think}
        elif think:
            payload["chat_template_kwargs"] = ({"enable_thinking": True} if toggle else {}) \
                | {"reasoning_effort": think}
        if self.preserve_thinking is not None:
            payload.setdefault("chat_template_kwargs", {})["preserve_thinking"] = self.preserve_thinking
        if self.max_output_tokens:
            payload["max_tokens"] = self.max_output_tokens

        client = self._client   # abort() swaps in a fresh one; keep reading this one
        if on_delta is None:
            return self._normalize(client.request_json("POST", "/v1/chat/completions",
                                                       payload, timeout=None))

        payload["stream"] = True
        payload["stream_options"] = {"include_usage": True}
        return self._consume_stream(client.stream_lines("POST", "/v1/chat/completions", payload),
                                    on_delta)

    @staticmethod
    def _consume_stream(lines, on_delta) -> ChatResponse:
        """Parse an OpenAI-style SSE stream: content / reasoning deltas, tool calls
        whose `arguments` arrive in fragments (merged by index), and final usage."""
        content: list[str] = []
        reasoning: list[str] = []
        calls: dict[int, dict] = {}
        finish = None
        usage: dict = {}
        timings: dict = {}
        for line in lines:
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except ValueError:
                continue
            if chunk.get("usage"):
                usage = chunk["usage"]
            if chunk.get("timings"):
                timings = chunk["timings"]
            for choice in chunk.get("choices") or []:
                delta = choice.get("delta") or {}
                if (t := delta.get("reasoning_content")):
                    reasoning.append(t)
                    on_delta("thinking", t)
                if (t := delta.get("content")):
                    content.append(t)
                    on_delta("content", t)
                for tc in delta.get("tool_calls") or []:
                    slot = calls.setdefault(tc.get("index", len(calls)), {"name": "", "args": ""})
                    fn = tc.get("function") or {}
                    if fn.get("name") and not slot["name"]:
                        slot["name"] = fn["name"]
                    if fn.get("arguments"):
                        slot["args"] += fn["arguments"]
                if choice.get("finish_reason"):
                    finish = choice["finish_reason"]
        tool_calls = []
        for _, slot in sorted(calls.items()):
            args, err = parse_tool_args(slot["args"])
            tool_calls.append(ToolCall(name=slot["name"], arguments=args, args_error=err))
        return ChatResponse(
            content="".join(content),
            thinking="".join(reasoning),
            tool_calls=tool_calls,
            prompt_tokens=usage.get("prompt_tokens"),
            eval_tokens=usage.get("completion_tokens"),
            done_reason=finish,
            **_prompt_cost(usage, timings),
        )

    @staticmethod
    def _normalize(data: dict) -> ChatResponse:
        choices = data.get("choices") or [{}]
        choice = choices[0] or {}
        msg = choice.get("message") or {}

        calls: list[ToolCall] = []
        for tc in (msg.get("tool_calls") or []):
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments")
            if isinstance(raw_args, str):
                args, err = parse_tool_args(raw_args)
            else:
                args, err = (raw_args if isinstance(raw_args, dict) else {}), ""
            calls.append(ToolCall(name=fn.get("name", ""), arguments=args, args_error=err))

        usage = data.get("usage") or {}
        return ChatResponse(
            content=msg.get("content") or "",
            thinking=msg.get("reasoning_content") or "",
            tool_calls=calls,
            prompt_tokens=usage.get("prompt_tokens"),
            eval_tokens=usage.get("completion_tokens"),
            done_reason=choice.get("finish_reason"),
            **_prompt_cost(usage, data.get("timings") or {}),
        )

    def context_length(self) -> int | None:
        """Read the server's context window from /props."""
        try:
            props = self._client.request_json("GET", "/props")
            gen = props.get("default_generation_settings") or {}
            for source in (gen, props):
                n = source.get("n_ctx")
                if isinstance(n, int) and n > 0:
                    return n
        except Exception:
            pass
        return None

    def server_load(self, in_box: bool = False) -> dict | None:
        """/slots: how many of the server's slots are generating.  Not asked
        from inside a momo-box: /slots can show other clients' prompts on a
        shared server, so the box's gateway does not pass it."""
        if in_box:
            return {"kind": "llama.cpp", "slots": None,
                    "note": "not available inside a box (the gateway passes inference only)"}
        try:
            slots = self._client.request_json("GET", "/slots")
        except Exception:
            return {"kind": "llama.cpp", "slots": None,
                    "note": "the server's /slots endpoint is off (llama-server --slots turns it on)"}
        if not isinstance(slots, list):
            return None
        busy = sum(1 for s in slots if isinstance(s, dict)
                   and (s.get("is_processing") or s.get("state") == 1))
        return {"kind": "llama.cpp", "slots": len(slots), "busy": busy}

    def count_tokens(self, texts: list[str]) -> list[int] | None:
        """/tokenize, one request per text; None on any failure."""
        try:
            counts = []
            for t in texts:
                toks = self._client.request_json("POST", "/tokenize",
                                                 {"content": t, "add_special": False})["tokens"]
                counts.append(len(toks))
            return counts
        except Exception:
            return None

    def loaded_models(self) -> list[str]:
        return self.list_models()        # a llama.cpp server holds exactly what it serves

    def list_models(self) -> list[str]:
        """Return the loaded model id(s), or an empty list if unreachable."""
        try:
            data = self._client.request_json("GET", "/v1/models").get("data") or []
            return sorted(m["id"] for m in data if isinstance(m, dict) and m.get("id"))
        except Exception:
            return []

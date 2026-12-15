from __future__ import annotations

import json
import re
import queue
import shlex
import threading
import time
from datetime import datetime
from pathlib import Path

from . import session as session_mod
from .companion import MAX_RECAP_LINES, fit_bubble
from .diff import build_diff_body
from .events import EventBus, BusyEvent, DeltaEvent, StreamEndEvent
from .llm import make_client
from .logger import Logger
from .compaction import (CompactionMixin, _paired_calls, calls_tokens, content_text, format_for_summary,
                         new_summary_state, text_tokens)
from .plan import Plan
from .plan_runner import TDD_MAX_REFUSALS, PlanRunnerMixin, keeps_green
from .story_runner import DEFAULT_STORIES_CAP, STORY_NUDGES, StoryRunnerMixin
from .plan_runner import PLAN_MAX_RESTARTS
from .mcp_mixin import MCPMixin
from .explorer import ExploreMixin
from .tools import (DIFF_TOOLS, INDEX_REPLACES, INDEX_TOOL_NAMES, INDEX_TOOLS, LOCKED_TOOLS,
                    NET_TOOL_NAMES, RUN_STORE_TOOLS, ToolContext, ToolRunContext, dispatch,
                    registry, render_tool_reference)
from .tools import custom as custom_mod
from .tools import discover as discover_mod
from .tools import workspace as workspace_mod
from . import tdd as tdd_mod
from .editing import EDIT_FEATURES
from . import run_store as run_store_mod
from . import checkpoints as checkpoints_mod
from . import net as net_mod
from . import setup_view as setup_mod
from . import search as search_mod
from . import tools as tools_mod
from .syntax_watch import SyntaxWatch
from .loop_guard import MAX_RESETS as DEFAULT_LOOP_RESETS, THRESHOLD as DEFAULT_LOOP_GUARD, Hit, LoopGuard
from . import transcript as transcript_mod
from . import think_trim
from . import think_watch
from .tools.dispatcher import written_paths
from . import code_index, code_nav, ignore_rules
from .events import (AskUserEvent, ChatEvent, DiffEvent, DoneEvent, ErrorEvent, ImageEvent,  # noqa: F401
                     StatusEvent, ThinkEvent, ToolCallEvent, ToolResultEvent)
from .prompts import (_index_banner, MODES,
                      _PLAN_EXECUTION_RULES, _PLAN_STORIES_RULES, _PLAN_TDD_EXECUTION_RULES,
                      _PLAN_TDD_RULES, _STORY_EXECUTION_RULES,
                      _ROLE_LOADERS, _coding_prompt, _environment,
                      _cavecat_rules, _load_role, _nav_rules, _net_rules, _story_writer_prompt,
                      _story_verifier_prompt, _explorer_prompt,
                      planner_for_tdd)
from .toolcall_text import (_derive_write_path, _extract_and_strip_thinking,
                            _extract_text_tool_calls, _has_write_intent, _strip_text_tool_calls,
                            recover_text_calls, template_leak,
                            _strip_turn_markers, announces_next_step, partial_text_call)
from . import settle
from . import attachments as attach_mod

# DIFF_TOOLS (Tool.diff): tools whose result a frontend may receive as
# DiffEvents instead of a ToolResultEvent; served to the web UI.  The harness
# snapshots the target before and after each to build the DiffEvent: the "path"
# argument ("move_file" uses src/dst and is handled separately), except
# edit_files, which changes several files and gets one diff each.
_MUTATING_TOOLS = DIFF_TOOLS - {"edit_files"}

# What a turn's output tokens went to (DoneEvent): reasoning, text alongside
# tool calls, the calls themselves, and text without calls (the reply).
_OUTPUT_PARTS = ("think", "preamble", "args", "reply")

_SKILLS_DIR = Path(__file__).parent.parent / "skills"


def _run_key(command: str) -> tuple | str:
    """A run_command as the re-run check compares it: without a trailing view
    pipe or verbosity flags, since the earlier log answers those too."""
    base = tools_mod.split_view_pipe(command)[0]
    try:
        return tuple(t for t in shlex.split(base) if t not in tdd_mod.VERBOSITY_FLAGS)
    except ValueError:
        return base


# Per-role tool choices (/tools <name> on|off): the pickers group tools by
# Tool.group, and the locked tools (Tool.locked) can't be turned off because
# plan mode stops working without them.
_LOCKED_TOOLS = LOCKED_TOOLS

# The pickers' section order (sorted() is stable, so tools keep their schema order within one).
_GROUP_ORDER = ("files", "code nav", "index", "edit & shell", "net", "ask & plan", "custom",
                "workspace")


def _tool_group(name: str) -> str:
    if name.startswith("mcp__"):          # mcp__<server>__<tool>: one section per server
        return "mcp · " + name[5:].split("__", 1)[0]
    if name.startswith("mcp_"):
        return "mcp"
    tool = registry.get(name)
    return tool.group if tool is not None else "edit & shell"


def _group_rank(group: str) -> tuple[int, str]:
    """Picker section order: _GROUP_ORDER, then the MCP sections by name."""
    if group in _GROUP_ORDER:
        return _GROUP_ORDER.index(group), ""
    return len(_GROUP_ORDER), group

# Project guide files for coding agents, read from the workdir root (matched
# case-insensitively) when /guides is on, in this order.
_GUIDE_FILES = ("AGENTS.md", "CLAUDE.md", "MOMO.md", "GEMINI.md",
                ".github/copilot-instructions.md", ".cursorrules")
_GUIDE_MAX_CHARS = 24_000   # all guides together; also capped at context_limit chars (~1/4)


def _context_fetch_chars(context_limit: int) -> int:
    """The context-derived ceiling on one fetch_url window, in characters:
    20% of the compaction threshold at ~3.5 chars/token, at least 3,000."""
    return max(3000, int(context_limit * 3.5 * 0.2))


def _mask_tool_args(name: str, args: dict) -> dict:
    """Blank out secret request-header values in a fetch_url call.

    Applied to what is displayed, logged and saved — never to the in-memory
    history, so the model can still repeat its own call.  Tool arguments are
    otherwise stored verbatim in the session JSON and the NDJSON log, which is
    how an Authorization header would end up on disk in cleartext.
    """
    if name != "fetch_url" or not isinstance(args.get("headers"), dict):
        return args
    headers = {k: ("***" if net_mod.is_secret_header(k) else v)
               for k, v in args["headers"].items()}
    return {**args, "headers": headers}


def _mask_messages(messages: list[dict]) -> list[dict]:
    """A copy of `messages` with secret header values masked, for session files."""
    out = []
    for m in messages:
        calls = m.get("tool_calls")
        if not calls:
            out.append(m)
            continue
        out.append({**m, "tool_calls": [
            {**c, "function": {**c["function"],
                               "arguments": _mask_tool_args(c["function"]["name"],
                                                            c["function"].get("arguments") or {})}}
            if c.get("function") else c
            for c in calls
        ]})
    return out


# ── context budget ────────────────────────────────────────────────────────────

# Pictures go to the model with the last IMAGE_KEEP_TURNS to 2*IMAGE_KEEP_TURNS-1
# user messages (and the view_image results since then); older ones become a
# one-line stub, so they stop costing context and upload time on every request.
# The window moves in steps of IMAGE_KEEP_TURNS: each move changes an early
# message, which makes the server process the prompt again from there (and
# encode the remaining images again), so it should not happen every turn.
IMAGE_KEEP_TURNS = 3
_READ_RESERVE = 10             # % of the context window a read_file must leave free
_READ_FLOOR_TOKENS = 1000      # a read may always use this much, so a nearly full
                               # context (compaction runs only past the limit) never
                               # blocks every read


# Context breakdown categories, in display order: (key, label, sent to the model).
_CTX_CATEGORIES = (
    ("system", "System prompt", True),
    ("guides", "Project guides", True),
    ("tools", "Tools", True),
    ("user", "User", True),
    ("assistant", "Assistant", True),
    ("tool_calls", "Tool calls", True),
    ("tool_results", "Tool results", True),
    ("reasoning", "Reasoning sent back", True),
    ("generating", "Generating", True),
    ("thinking", "Thinking (not sent)", False),
)

# /think-history: which of the model's own past reasoning goes back to it.
# "turn": since the last user message (the current tool loop), as Qwen3.5 and
# Gemma 4 templates render it; "all": every turn still in history (Qwen3.8's
# default); "off": none.
THINK_HISTORY = ("off", "turn", "all")
# /max-output-tokens: the most tokens one model reply may take (0 = no cap).
DEFAULT_MAX_OUTPUT_TOKENS = 25_000
MIN_MAX_OUTPUT_TOKENS = 256
# /undo-max: file checkpoints kept before the oldest is dropped (0 = no cap).
DEFAULT_UNDO_MAX = checkpoints_mod.DEFAULT_MAX_TURNS


def clean_title(reply: str) -> str:
    """The first line of a model's title reply, without reasoning, markdown,
    quotes, a "Title:" label or a trailing period; capped at _TITLE_MAX_LEN."""
    text, _ = _extract_and_strip_thinking(reply or "")
    line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    line = " ".join(line.lstrip("#*->• ").split())
    if line.lower().startswith("title:"):
        line = line[6:].strip()
    line = line.strip("*_`\"'“”‘’ ").rstrip(".").strip()
    if len(line) > _TITLE_MAX_LEN:
        line = line[:_TITLE_MAX_LEN - 1].rstrip() + "…"
    return line


# ── harness ───────────────────────────────────────────────────────────────────

_DEFAULT_CONTEXT = 32768  # fallback when the model does not report its context size
_RECAP_NUM_CTX = 4096     # idle recap: context window of the recap call
_RECAP_REPLY_TOKENS = 384 # ... tokens kept free for momo's reply
_RECAP_LINE_LEN = "20-36" # ... asked-for characters per line (bubble fits 38 after "< ")
_RECAP_SHORT = 15         # ... a reply whose lines are all shorter gets one "longer" retry
_RECAP_MAX_TURNS = 4      # ... never looks back further than this many user turns
_TITLE_MAX_LEN = 60       # session title: longest title kept
_TITLE_REPLY_TOKENS = 48  # ... tokens kept free for the title reply
_MOMO_LINES_MAX = 30      # remembered recap lines per session


# Put on the answer queue to wake a worker blocked in _ask_user when the user
# interrupts instead of answering.
_CANCELLED = object()

# Headless runs (`momo -p`, Harness.unattended): what _ask_user answers when no
# person is there, by the kind of question asked.  The ask_user tool's answer is a
# tool result, where a hint reaches the model best.
NO_USER_ANSWER = ("No user is available — this is a non-interactive run. Don't ask again: "
                  "make the most reasonable choice, state the assumption in your answer, "
                  "and finish the task.")
NO_USER_CHOICE = ("No user is available (non-interactive run): pick the option you judge "
                  "best, say which, and continue.")
ASK_KINDS = ("question", "confirm", "approve", "guidance")

# The one retry prompt after an empty reply: (why it was empty, whose turn).
_RETRY_TEXT = {
    ('cut_off', 'design'):
        "Your previous response was cut off. Do NOT output any reasoning or thinking. Call write_file with both 'path' (the file path to write) and 'content' (the complete document). Or call ask_user if you need information.",
    ('cut_off', 'investigating'):
        'Your previous response was cut off. Do NOT output any reasoning or thinking. Call a tool to continue investigating, ask_choice about an open decision, or create_plan once the decisions are settled with the user.',
    ('cut_off', 'other'):
        'Your previous response was cut off. Do NOT output any reasoning or thinking. Call a tool directly or write a brief response.',
    # Cut off with nothing to show and no reasoning: the server dropped a tool
    # call it never finished, so the retry must make it smaller, not the same.
    ('cut_off_call', 'design'):
        "Your previous response was cut off before it was complete, so nothing was run or written. If you were writing the document, write it in parts: write_file with the first part, then append_to_file for each next part. Or call ask_user if you need information.",
    ('cut_off_call', 'investigating'):
        'Your previous response was cut off before it was complete, so nothing was run. Make the next tool call smaller, or call create_plan once your investigation is complete and the decisions are settled with the user.',
    ('cut_off_call', 'other'):
        'Your previous response was cut off before it was complete, so nothing was run or written. Do not repeat the same call at the same size: split a large write_file into write_file plus append_to_file parts, and a large edit into smaller edits.',
    ('thinking_only', 'design'):
        "You produced reasoning but no response or tool call. Based on your analysis, call write_file now with both 'path' (the file path to write) and 'content' (the complete document). Or call ask_user if you need more information.",
    ('thinking_only', 'investigating'):
        'You produced reasoning but no response or tool call. Based on your analysis, call a tool to keep investigating, ask_choice about an open decision, or create_plan once the decisions are settled with the user.',
    ('thinking_only', 'other'):
        'You produced reasoning but no response or tool call. Based on your analysis, call a tool to continue or write your conclusion.',
    ('empty', 'design'):
        "Please respond. If you are ready to write the design, call write_file now with both 'path' (the file path to write) and 'content' (the full document).",
    ('empty', 'investigating'):
        'Please respond. Call a tool to continue investigating, ask_choice about an open decision, or create_plan once the decisions are settled with the user.',
    ('empty', 'other'):
        'Please respond with your current analysis or next step.',
}


# ask_choice: the user added information instead of picking an option, and the
# model rewrites the question with it in view.
_CHOICE_MAX_ROUNDS = 3   # refinements before the user's words go back to the model as-is
_CHOICE_REFINE_PROMPT = (
    "Do not call any tool. You asked the user this multiple-choice question:\n\n"
    "{question}\n{options}\n\n"
    "Instead of picking an option, the user added this information:\n\n{notes}\n\n"
    "Rewrite the question and its options with that information in mind: drop options "
    "it rules out, add any it suggests, keep 2-6 short, distinct options. Reply with "
    "only JSON, no other text: {{\"question\": \"...\", \"options\": [\"...\", \"...\"]}}")


def _choice_options(options) -> list[str] | None:
    """ask_choice's options, stripped; None unless they are 2-6 non-empty strings."""
    if not isinstance(options, list) or not 2 <= len(options) <= 6:
        return None
    if not all(isinstance(o, str) and o.strip() for o in options):
        return None
    return [o.strip() for o in options]


def _match_choice(answer: str, options: list[str]) -> int | None:
    """The index of the option an answer picks — its number or its exact text."""
    text = answer.strip().rstrip(".").strip()
    if text.isdigit() and 1 <= int(text) <= len(options):
        return int(text) - 1
    lowered = [o.lower() for o in options]
    return lowered.index(text.lower()) if text.lower() in lowered else None


def _numbered(options: list[str]) -> str:
    return "\n".join(f"  {i}. {o}" for i, o in enumerate(options, 1))


# A loop reset (_break_loop): the request for the model's own analysis of the
# loop, sent with the loop still in view, and the nudge that replaces the loop.
_LOOP_ANALYSIS_PROMPT = (
    "STOP. You are stuck in a loop: {what} — {count} times{between}. Do not call any tool. Those steps will be removed from the conversation "
    "and replaced by what you write now, so write down everything worth keeping, "
    "under these headings:\n\n"
    "## What I was trying to do\n"
    "## What I repeated\n({repeated})\n"
    "## Why it is not working\n(the actual cause — not just \"it failed\")\n"
    "## What I know now\n(facts learned, and every file I changed)\n"
    "## A different approach\n(concrete next steps that do not repeat that call and stay "
    "within what the user asked for and allowed — if there is none, say what to ask the "
    "user)\n\n"
    "Be brief and specific.")
# Marked as the harness's: a 9B read an unmarked nudge as the user's word, and
# "files they changed are still changed" as news that the file it polled had
# changed.  So the nudge names what the loop changed, or says it changed nothing.
_LOOP_NUDGE = (
    "[Note from the harness, not the user] {removed}{changes}Do not repeat {what}. "
    "Continue with the different approach from your analysis; if it found none that "
    "fits what the user asked, stop and tell the user what is blocking you.")
# A server error during a request (_run_loop): "transient" ones (busy, restarting,
# dropped connection) are retried after these delays; "overflow" (the server
# rejected the prompt as too long) compacts once and sends again.
_SERVER_RETRY_DELAYS = (2, 4, 8)
_RETRY_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
_RX_OVERFLOW = re.compile(r"exceeds? the (?:available )?context|context (?:length|size|window) "
                          r"(?:exceeded|of)|n_ctx|prompt is too long|maximum context length|"
                          r"too many tokens|input is too long", re.I)
_RX_TRANSIENT = re.compile(r"connection (?:refused|reset|aborted)|remote end closed|broken pipe|"
                           r"stream interrupted|timed out|temporarily unavailable|"
                           r"loading model|model is loading", re.I)


def _server_error_kind(e: Exception) -> str:
    """"overflow", "transient" or "" (report it) for an error from client.chat."""
    text = str(e)
    if _RX_OVERFLOW.search(text):
        return "overflow"
    status = getattr(e, "status", None)
    if status in _RETRY_STATUSES or (status is None and _RX_TRANSIENT.search(text)):
        return "transient"
    return ""


# An error that names an image (llama.cpp: "Failed to load image or audio
# file"; Ollama: "image: unknown format", "failed to decode image").
_RX_IMAGE_ERROR = re.compile(r"\bimage|mmproj|multimodal|vision", re.I)
_IMAGE_RETRIES = 3     # resends per turn after leaving out an image the server rejected


def _clip_error(e: Exception) -> str:
    text = " ".join(str(e).split())
    return text if len(text) <= 120 else text[:117] + "…"


def _cut_off_line(name: str, cause: str) -> str:
    """The chat line for a call the cut-off left unfinished."""
    if cause == settle.LOOP_CAUSE:
        return (f"Reply cut off while writing {name}: it was repeating itself — not run; "
                "asked the model to call the tool directly.")
    return f"Reply cut off while writing {name} — not run; asked the model to split it."


# The round cap (_run_loop): one request with no tools for a summary the user can act on.
_WRAP_UP_PROMPT = (
    "[Note from the harness, not the user] Do not call any tool. This turn has used its round "
    "limit, so it stops here. Tell the user briefly: what is done (and every file you changed), "
    "what is left, and the next step.")
# A final reply in coding/momo mode that only announces its next step (see _run_loop).
_NEXT_STEP_NOTES = 2   # announced-next-step notes per turn (a 26B announced twice in a row)
_NEXT_STEP_NOTE = (
    "[Note from the harness, not the user] Your reply describes a next step but takes no "
    "action, and a reply without a tool call ends your turn. Continue now: call the tool for "
    "that step. If the work is done, give your final summary; if you need the user, ask with "
    "ask_user.")
# /think-budget: a reply whose reasoning the watch stopped (think_watch.py).  Its
# reasoning is not sent back, so the note carries where it had got to.
_THINK_NOTE = (
    "[Note from the harness, not the user] {what}, so that reply was dropped and nothing "
    "was run. Do not start the analysis over; decide from what you already know. {act}"
    "{tail}")
_THINK_REPEAT_TAIL = "\n\nThe line it kept coming back to:\n\n> {line}"
_THINK_BUDGET_TAIL = "\n\nWhere your reasoning had got to:\n\n{gist}"
# A reply whose text looped (/think-budget reply-repeat): its text is not kept.
_REPLY_REPEAT_TAIL = ("\n\nNever write code or tool calls out as text in your reply: put them only "
                      "in the tool call. The line it kept coming back to:\n\n> {line}")
# /progress-note: tool calls in a row that changed nothing (no write, no question
# to the user, no plan or story tool) before a note asks the model to act, per
# role; a second note at twice that, then none.  The tool-only-turns nudge below
# misses this: any text alongside a call resets it, and coder.md asks for text
# with every call, while some edit-suite runs used up the time cap without
# making an edit (evals/README.md, multipart round 4).
_IDLE_AFTER = {"coding": 15, "plan-exec": 15, "story-exec": 15, "momo": 12, "chat": 15,
               "design": 15, "plan": 25, "story-writer": 25, "story-verifier": 15, "explorer": 20}
_IDLE_NOTES = 2
# Calls that move the work on even though they write no file.
_PROGRESS_TOOLS = frozenset({"ask_user", "ask_choice", "create_plan", "revise_plan",
                             "complete_step", "plan_stories", "write_story", "finish_stories",
                             "complete_story", "report_defect", "save_acceptance_test",
                             "finish_verification", "write_phase", "finish_plan", "explore"})
_IDLE_NOTE = "[Note from the harness, not the user] {n} tool calls in a row without {since}. {act}"
_IDLE_ACT = {
    "coding": ("a change", "If the user asked a question, answer it now. If they asked for a "
               "change and you know enough, make it now. Otherwise work out the one fact you "
               "still need and get it in one call; if you are blocked, ask with ask_user."),
    "momo": ("a change", "If you have what the user asked for, answer or make the change now; "
             "otherwise get the one thing you still need in one call."),
    "chat": ("a reply", "Answer now from what you have found; put any doubt in your answer "
             "instead of searching further."),
    "design": ("a question to the user", "Ask your next question with ask_user, or write the "
               "design with write_file once the must-settle topics are settled."),
    "plan": ("a question or a plan", "If you know what the change touches, ask the user about "
             "the open decisions with ask_choice, your recommendation first; once they are "
             "settled, call create_plan. Otherwise get the one thing you still need in one call."),
    "plan-exec": ("a change", "Make the step's change now if you know enough, or get the one "
                  "fact you still need in one call. Once the step is done and verified, call "
                  "complete_step."),
    "explorer": ("a report", "Reply with your report now, from what you found; name in it "
                 "anything you did not get to check."),
    "story-exec": ("a change", "Make the story's change now if you know enough, or get the one "
                   "fact you still need in one call. Once it is built and its examples give "
                   "what they expect, call complete_story."),
    "story-verifier": ("a saved test", "Write the test for the next expectation now, run it and "
                       "save it with save_acceptance_test; once every expectation has one, call "
                       "finish_verification."),
}
# What the analysis lists under "What I repeated", per kind of loop.
_LOOP_REPEATED = {
    "call": "the exact call, and what it returned each time",
    "error": "the calls that failed, and the error each returned",
    "churn": "each change I made to that code, and how the check failed after it",
}
# Edit churn's first warning (a Hit with severity "nudge"): the history stays.
# Patching a failing check line by line is how a 9B looped on a WebSocket frame
# encoder for a whole plan step, so it asks for the expected output first.
_CHURN_NUDGE = (
    "[Note from the harness, not the user] You have changed {owner} {count} times and the "
    "check still fails (last: \"{error}\"). Stop patching. Before the next edit, write "
    "down the exact output the code should produce for one concrete input — from the "
    "spec, the docs or a known example, not from the code — then compare the code with "
    "it line by line. If you cannot tell what the right output is, ask the user.")


def _files(n: int) -> str:
    return f"{n} file{'s' if n != 1 else ''}"


def _checkpoint_name(t: dict) -> str:
    """How /undo names a checkpoint: 'turn 7' or 'turn 7, step 2/5'."""
    return f"turn {t['turn']}" + (f", {t['step']}" if t.get("step") else "")


# Notes the harness injects into the conversation go as role "user" (the turn
# format has no other slot) but carry this key, so /retry, message editing and
# the replayed transcript never mistake one for what the user typed.  The key is
# stripped before a request (_api_messages).
NOTE_KEY = "harness"
NOTE_PREFIX = "[Note from the harness, not the user]"


def note_message(text: str) -> dict:
    return {"role": "user", "content": text, NOTE_KEY: True}


def is_note(m: dict) -> bool:
    """A harness-injected user message (also in sessions saved before the key)."""
    if m.get("role") != "user":
        return False
    return bool(m.get(NOTE_KEY)) or str(m.get("content") or "").startswith(NOTE_PREFIX)


def _has_model(available: list[str], name: str) -> bool:
    """Ollama lists an untagged name with its implicit :latest tag."""
    return name in available or f"{name}:latest" in available


class Harness(CompactionMixin, PlanRunnerMixin, StoryRunnerMixin, MCPMixin, ExploreMixin):
    def __init__(self, host: str, model: str, workdir: Path, provider: str = "ollama"):
        self.workdir = workdir.resolve()
        self.mode = "design"
        self.context_limit = _DEFAULT_CONTEXT
        self._ts = session_mod.new_timestamp()
        self.logger = Logger(self._ts)
        self.provider = provider
        self.client = make_client(provider, host=host, model=model)
        self.event_queue = EventBus()  # fan-out to every frontend (TUI, web)
        self._user_input_queue: queue.Queue = queue.Queue()   # answers, or _CANCELLED
        self.awaiting_input: bool = False  # True while the worker blocks in _ask_user
        self.max_tool_result = 0   # chars; 0 = unlimited; configurable via /tool-result or --max-tool-result
        # /think, --think, prefs "think": off | on | low | medium | high.  What is
        # actually sent depends on the model (effective_think / thinking_caps).
        self.think_level: str = "on"
        self.think_history: str = "turn"    # /think-history, see THINK_HISTORY
        self.cavecat: str = "off"           # /cavecat, see prompts.CAVECAT_LEVELS
        self.think_keep: str = "off"        # /think-keep, see think_trim.KEEP_LEVELS
        self._trim_cache: dict[tuple, str] = {}
        self.max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS   # /max-output-tokens, 0 = off
        # /think-budget: reasoning tokens per reply before the watch stops it (0 =
        # off), and /think-budget repeat: stop reasoning that repeats itself.
        self.think_budget: int = think_watch.DEFAULT_BUDGET
        self.think_repeat: bool = True
        self.reply_repeat: bool = True      # /think-budget reply-repeat: watch reply text for loops
        self.progress_note: bool = True     # /progress-note, see _IDLE_AFTER
        # Messages typed while a turn runs (steer): added before the model's next
        # request, or run as one more turn when the turn ended first (Controller).
        self._steer: list[str] = []
        self._steer_lock = threading.Lock()
        self.stream: bool = True   # stream replies to the frontends as they are generated; --no-stream
        self.tools_enabled: bool = True
        # Per-role tool choices: mode -> names the user turned off (/tools <name>
        # on|off, the web Tools menu, the TUI picker).  Saved with the session.
        self.disabled_tools: dict[str, set[str]] = {}
        # /tools discover (registry.DISCOVER_MODES): the on-demand tools (custom,
        # workspace and "discover"-exposure MCP tools; with "all" also the built-ins
        # marked discoverable) are listed in the prompt's catalog and declared only
        # once loaded (find_tools, a result naming one, /tools load).  A pref; the
        # loaded set is saved with the session and never shrinks by itself, since
        # every change to the tool list costs a full prompt re-read.
        self.tools_discover: str = registry.DEFAULT_DISCOVER
        self.loaded_tools: set[str] = set()
        self.run_confirm: bool = False  # when True, prompt y/N before each run_command; toggle via /run-confirm or Shift+P
        # Headless (`momo -p`): None = a person answers questions; "decline" =
        # nobody does, confirms answer no; "yes" = confirms answer yes (--yes).
        # Session-only, never saved: see _unattended_answer.
        self.unattended: str | None = None
        # Session-only, from the command line (momo-box sets both): extra lines for
        # the system prompt's environment block, and a file rewritten after every
        # finished turn so a watcher outside the process knows when to look.
        self.environment_notes: list[str] = []
        self.turn_marker: Path | None = None
        # The web UI's Setup panel (setup_view.py): inside a momo-box, the
        # read-only folder the host writes the box's status to (--box-status);
        # the main chat calls' speed; the model server's latency and load.
        self.box_status_dir: Path | None = None
        self._box_status: setup_mod.BoxStatus | None = None
        self.perf = setup_mod.PerfRing()
        self.box_activity = setup_mod.ActivityLog()   # the box gateway's decisions, merged
        self.latency = setup_mod.Latency()
        self._load_cache = setup_mod.Cached(setup_mod.LOAD_TTL)
        self._git_cache = setup_mod.Cached(5.0)
        self._prepare_cache = setup_mod.Cached(30.0)
        self._first_delta_at: float | None = None
        self.mem_ring = setup_mod.MemRing()       # the Setup panel's memory sparkline
        self._machine_mem = setup_mod.Cached(3600.0)
        self.cgroup_root = setup_mod.CGROUP        # a box's own cgroup (tests point it elsewhere)
        # /run-mode: "new" saves run_command output to a log and returns a view of
        # it (tail / grep / head+tail) plus command_output; "classic" returns it all.
        self.run_mode: str = "new"
        # What the edit tools add to a plain edit (editing.EDIT_FEATURES); a set
        # for A/B evals (evals/run_evals.py --edit-features), not a user setting.
        self.edit_features: frozenset[str] = EDIT_FEATURES
        self.run_output_limit: int = run_store_mod.DEFAULT_LIMIT   # /run-output-limit
        self._run_store: run_store_mod.RunStore | None = None
        # File checkpoints for /undo, /keep and the Changes menu (checkpoints.py).
        self.undo_max: int = DEFAULT_UNDO_MAX     # /undo-max, 0 = no cap
        # /loop-guard: repeats that make a loop (0 = off), and resets per turn
        # before the turn is stopped.
        self.loop_guard: int = DEFAULT_LOOP_GUARD
        self.loop_resets: int = DEFAULT_LOOP_RESETS
        self._checkpoints: checkpoints_mod.CheckpointStore | None = None
        self._reverted: list[str] = []   # files the user put back: told to the model with the next message
        # Internet access for fetch_url: "off" | "on" (public hosts only) |
        # "local" (also loopback/LAN).  Off by default and never persisted --
        # this is the only tool that sends data off the machine.  /net
        self.net_access: str = "off"
        # When True, POST/PUT/PATCH/DELETE ask y/N first.  /net-confirm
        self.net_confirm: bool = True
        # Ceiling on a single fetch_url download.  /net-max-bytes
        self.net_max_bytes: int = net_mod.DEFAULT_MAX_BYTES
        # Text returned per fetch_url call (the rest is paged with offset=/find=).
        # /net-max-chars
        self.net_max_chars: int = net_mod.DEFAULT_MAX_CHARS
        # web_search sources: shipped, the user's, and any the model added this
        # session with add_search_source.  /search-sources
        self.search_sources = search_mod.SourceRegistry()
        self.active_skills: list[str] = []
        self.input_history: list[str] = []
        # Files queued with /attach ([{name, text}] or images): the next message takes them.
        self.pending_attachments: list[dict] = []
        # Scale, turn upright and convert images before storing them (the web UI
        # does it in the browser, momo with Pillow).  /image-prep
        self.image_prep: bool = True
        # Images the model server rejected (left out of requests), those it read,
        # and those the last request carried (refs; names for the warning).
        self._bad_images: set[str] = set()
        self._ok_images: set[str] = set()
        self._sent_images: set[str] = set()
        self._sent_names: dict[str, str] = {}
        # Idle recap: when on, momo recaps the last turns in its speech bubble after
        # the user has been idle for idle_recap_secs (driven by the Controller).
        self.idle_recap: bool = False
        self.idle_recap_secs: int = 90
        self.momo_lines: list[str] = []   # remembered recap lines, newest last
        self._momo_recap_turn: int = 0    # user_turns() at the last recap attempt
        # Session title: generated by the model while idle (Controller), refreshed
        # every TITLE_EVERY turns; a title set with /title is locked.
        self.session_titles: bool = True
        self.title: str = ""
        self.title_locked: bool = False
        self._title_turn: int = 0         # user_turns() at the last title attempt
        self._turn_count: int = 0         # user turns sent; monotonic (compaction can drop messages)
        self.model_max_ctx: int | None = None  # model's real reported context window; used as num_ctx
        self.context_pct: int | None = None  # user-set % of model max; None = use default 50%
        # An absolute limit the user set (/context <n>, --context): kept across
        # sessions.  Otherwise the limit follows the model's window.
        self.context_fixed: bool = False
        # Plan mode state: phase is "investigating" → "awaiting_approval" (plan kept
        # for later) → "executing" (approved; paused if not currently running).
        self.plan: Plan | None = None
        self.plan_phase: str = "investigating"
        # The type of the next plan create_plan makes: "normal" | "tdd" | "stories"
        # (/plan tdd, /plan stories).  A plan that exists keeps its own kind (plan.kind).
        self.plan_kind: str = "normal"
        # /plan questions: a first create_plan made before any question to the user
        # is refused once (PlanRunnerMixin._handle_create_plan).  _plan_asked counts
        # the questions answered while investigating; both reset with the plan.
        self.plan_questions: bool = True
        self._plan_asked = 0
        self._plan_gate_refused = False
        # The message that started planning (Plan.request): the run 3 planner
        # asked its questions in text and planned two answers later, and the
        # plan's request was the last answer.
        self._plan_first_request = ""
        # A stories plan written phase by phase (create_plan outline, write_phase,
        # finish_plan): its frame, outline and the phases written so far; and
        # after a refused plan call the reasons that restart the planner from a
        # summary (_restart_planning), how many restarts, and the questions
        # answered so far (they outlive the cleared context).
        self._plan_draft: dict | None = None
        self._plan_restart = ""
        self._plan_restarts = 0
        self._plan_refused = 0        # refused plan calls in a row: the second restarts
        self._plan_heuristics: dict = {}   # PlanRunnerMixin's per-plan one-time checks
        self._plan_qa: list[tuple[str, str]] = []
        # The user's message that resumed a paused stories plan: the next story
        # writer's or story's brief takes it (_take_resume_note).
        self._resume_note = ""
        # A stories plan's phase at work: "story-writer" while its stories are
        # written, "story-exec" while one runs; None otherwise.  It replaces the
        # role (tools and prompt) for that while.
        self.story_role: str | None = None
        # /plan stories approve each|auto, /plan stories cap N
        self.stories_approve: str = "each"
        self.stories_cap: int = DEFAULT_STORIES_CAP
        self._writing: dict | None = None    # a story-writing pass: its phase and mode
        self._verifying: dict | None = None  # a verifier pass: the story, its expectations, tests
        # An explore call at work (explorer.py): its question, start time and
        # calls.  Its sub-agent replaces the role (tools and prompt) for that while.
        self._explore: dict | None = None
        self._story: dict | None = None      # the story running: phase, id, refusals, …
        self._story_failure: str = ""
        # A running TDD stage: test files as the stage started (audited at the
        # gate), gate refusals in a row, and whether the user paused the plan.
        self._tdd_snapshot: dict[str, str] | None = None
        self._tdd_refusals = 0
        self._tdd_pause = False
        # The model's own run of the plan's test command just passed and nothing
        # was written since: the gate takes it instead of running the suite again.
        self._tdd_green = False
        self._last_run_exit: int | None = None
        # The last run_command (its compare key, its log) while nothing has written
        # since, and the last call that failed: _annotate_result notes a repeat.
        self._last_run: tuple | None = None
        self._last_failed_call: tuple[str, str] | None = None
        self._syntax_watch = SyntaxWatch()   # files this turn's writes left unparseable
        self._tool_ref = ""
        # Tool calls recovered from reply text (the model bypassed the tool API):
        # what the prompt's tool reference is for.  Counted for the evals.
        self.text_tool_calls = 0
        self._catalog_text = ""       # the prompt's "More tools" section (/tools discover)
        # How the prompt's tool reference is rendered: "full" (every description
        # and parameter table), "compact" (one line per tool) or "minimal" (only
        # how to write a call; the native schemas carry the tools — the default
        # since the tool-definition A/B in evals/README.md).  /tool-ref
        self.tool_ref: str = "minimal"
        # Project guides: when on, the workdir's AGENTS.md / CLAUDE.md / ... are
        # appended to the system prompt; re-read on new/loaded session, /clear,
        # compaction and a workdir change (reload_guides).  /guides
        self.guides: bool = False
        self._guides: list[tuple[str, str]] = []   # (relpath, text) as last read
        self._guides_text = ""                     # the rendered prompt block
        # Code index: when on, a ProjectIndex for the workdir is kept current in
        # the background and the index_* tools replace find_references /
        # file_dependencies.  /index, /index-max-mem, /index-max-files, /index-workers,
        # /index-persist
        self.index_enabled: bool = False
        self.index_max_bytes: int = code_index.DEFAULT_MAX_BYTES
        self.index_max_files: int = code_index.DEFAULT_MAX_FILES
        self.index_workers: int = 0            # 0 = auto (code_index.auto_workers)
        self.index_persist: bool = True
        self.index_route: bool = True      # /index-route: grep/find answered from the index
        self.index: code_index.ProjectIndex | None = None
        self._index_saved_version = -1
        self._schema_cache: tuple = (None, 0)
        self._turn_user: dict | None = None  # the user message the running turn answers
        self._start_turn_stats()             # what the running turn cost (DoneEvent)
        self._init_mcp()                     # before the first prompt: it lists MCP tools
        # Custom tools (~/.momo-harness/tools/) and the workspace's approved tools
        # (.momo/tools/): loaded before the first prompt too.
        self.custom_tools = custom_mod.load_custom_tools()
        self.workspace_tools = workspace_mod.load_workspace_tools(self.workdir)
        self.messages: list[dict] = [
            {"role": "system", "content": self._build_system_prompt()}
        ]
        # What compaction took out of `messages`, for the full export (transcript.py).
        self.compacted: list[dict] = []
        # The parts of the compaction summary (compaction.new_summary_state).
        self.summary_state: dict = new_summary_state()
        self._token_estimate = 0
        self._stream_chars = 0      # chars of the reply currently streaming in
        self._measured_tokens: int | None = None  # last prompt+eval the server reported
        # Server-counted prompt tokens per estimated token, from the last reply
        # (_note_estimate_ratio): chars/4 undercounts code and digits ~2.5x, and
        # compaction must start before the server rejects the prompt, not after.
        self._est_ratio: float = 1.0
        self._cancel = threading.Event()
        self._backend_lock = threading.Lock()   # refresh_backend: idle poll vs send()
        # Whether the server answered the last check (None: not checked yet).  While
        # it is False the model and context shown are the last known, unverified.
        self.backend_reachable: bool | None = None
        # What the saved prefs / session asked for; check_backend reports how the
        # server's answer differs from it.
        self._expected_backend: tuple[str, int | None] = (self.client.model, None)
        # For a fixed-model backend, adopt the server's actually-loaded model before
        # reading its context window.  check_backend() reports the result at startup.
        self._reconcile_fixed_model()
        self._sync_context_limit(emit=False)

    # ── public properties ─────────────────────────────────────────────────────

    @property
    def model(self) -> str:
        return self.client.model if hasattr(self, "client") else self._model

    @model.setter
    def model(self, value: str):
        self._model = value
        if hasattr(self, "client"):
            self.client.set_model(value)

    def provide_user_input(self, text: str):
        """Called from a frontend thread when the user answers a mid-task question."""
        self.awaiting_input = False
        self._note_unseen_images(text)
        self._user_input_queue.put(text)

    def _tool_run_ctx(self, name: str) -> ToolRunContext | None:
        """The harness services for a tool that asks for them (inject "ctx"):
        asking the user, and a note in the chat."""
        tool = registry.get(name)
        if tool is None or "ctx" not in tool.inject:
            return None
        return ToolRunContext(self.workdir, self._cancel, ask_user=self._ask_user,
                              note=lambda text: self.event_queue.put(ChatEvent("system", str(text))))

    def _confirm(self, question: str) -> bool:
        """A y/N question through the ask_user plumbing; only y / yes allows."""
        return self._ask_as("confirm", question).strip().lower() in ("y", "yes")

    def _unattended_answer(self, kind: str) -> str:
        """The answer a headless run gives in place of a person."""
        if kind == "confirm":
            return "y" if self.unattended == "yes" else "n"
        if kind == "approve":       # the run was asked to do the task: run its plan
            return "y"
        if kind == "guidance":      # nobody can help past the TDD gate: stop the plan
            return "pause"
        return NO_USER_ANSWER

    def _answer_unattended(self, question: str, options: list[str] | None, kind: str) -> str:
        """No person to ask: answer at once.  The question and the answer still go
        to the event bus, so the headless output and the session log show them."""
        if self._cancel.is_set():
            return ""
        answer = self._unattended_answer(kind)
        self.event_queue.put(AskUserEvent(question, list(options or [])))
        self.event_queue.put(ChatEvent("system", f"(no user) answered: {answer}"))
        return answer

    def _ask_as(self, kind: str, question: str) -> str:
        """_ask_user for a question that wants a particular kind of answer
        (ASK_KINDS); the kind only matters when `unattended` is set."""
        if self.unattended:
            return self._answer_unattended(question, None, kind)
        return self._ask_user(question)

    def _ask_user(self, question: str, options: list[str] | None = None) -> str:
        """Emit an AskUserEvent and block the worker thread until a frontend
        answers.  Interrupted (Esc while waiting, cancel_question) it returns ""
        with _cancel set, which ends the turn at the loop's next check.
        Unattended (headless) it answers a "question" at once instead."""
        if self.unattended:
            return self._answer_unattended(question, options, "question")
        # A cancel sentinel left from an earlier question is stale; an answer
        # already queued (typed ahead, or a test's) still answers this one.
        kept = []
        while True:
            try:
                item = self._user_input_queue.get_nowait()
            except queue.Empty:
                break
            if item is not _CANCELLED:
                kept.append(item)
        for item in kept:
            self._user_input_queue.put(item)
        if self._cancel.is_set():
            return ""
        self.awaiting_input = True
        self.event_queue.put(AskUserEvent(question, list(options or [])))
        # Only ever called from a worker thread, so the harness is busy by definition.
        self.event_queue.put(BusyEvent(busy=True, waiting=True))
        try:
            answer = self._user_input_queue.get()
        finally:
            self.awaiting_input = False
        return "" if answer is _CANCELLED else answer

    def cancel_question(self) -> None:
        """Interrupt a turn that is waiting for the user's answer."""
        self._cancel.set()
        self._user_input_queue.put(_CANCELLED)

    def _fetch_chars(self) -> int:
        """Text budget for one fetch_url result: /net-max-chars, but never above
        /tool-result, which fetch_url is exempt from because it windows itself,
        nor above ~20% of the context — the 24k default is most of an 8k window,
        and the model pages on with offset=/find= anyway."""
        n = self.net_max_chars
        if self.max_tool_result > 0:
            n = min(n, self.max_tool_result)
        return min(n, _context_fetch_chars(self.context_limit))

    def _net_confirm_prompt(self, args: dict) -> str | None:
        """The y/N question to ask before a fetch_url write, or None to just run it.

        GET and HEAD never ask.  Writes ask whenever net_confirm is on — and also
        when the target is not a public address, *even with net_confirm off*.
        That carve-out matters: the harness's own web API is on 127.0.0.1 and its
        same-origin check passes any request with no Origin header (which a
        non-browser client never sends), so "/net local" plus unattended writes
        would otherwise let a fetched page drive this harness through
        POST /api/submit.
        """
        method = str(args.get("method") or "GET").upper()
        if method in ("GET", "HEAD"):
            return None
        url = str(args.get("url") or "")
        private = net_mod.is_private_target(url)
        # Model-supplied text headed for the curses screen: no escape sequences.
        shown_url = net_mod.safe_line(url, 500)
        if not self.net_confirm and not private:
            return None
        why = ("\nThis is a local/private address, so it is confirmed even though "
               "write confirmation is off." if private and not self.net_confirm else "")
        body = net_mod.CONTROL_CHARS.sub("", str(args.get("body") or ""))
        shown = body if len(body) <= 500 else body[:500] + f"… (+{len(body) - 500} chars)"
        return (f"Send this request? Reply 'y' to allow, anything else to decline.{why}\n"
                f"  {net_mod.safe_line(method, 20)} {shown_url}"
                + (f"\n  body: {shown}" if shown else ""))

    def _add_search_source(self, args: dict) -> str:
        """add_search_source: the tool validates, dry-runs and registers the
        source for the session; persisting it (save=true) is decided here and
        ALWAYS asks — a saved source outlives the session, and a project file
        could have prompt-injected the proposal."""
        self.search_sources.last_added = None
        result = self._dispatch("add_search_source", args)
        save = args.get("save") in (True, "true", "True", 1)
        name = self.search_sources.last_added
        if not save or name is None or result.startswith("ERROR"):
            return result
        if self._confirm(self.search_sources.save_prompt(name)):
            return result + "\n\n" + self.search_sources.save(name)
        return (result + "\n\nNot saved: the user declined. The source still works for this "
                "session; do not ask again.")

    # ── file-edit diffs ─────────────────────────────────────────────────────────

    def _read_text_safe(self, rel_path: str) -> tuple[str, bool]:
        """Read the text of a workdir-relative path. Returns (text, existed).
        Missing files, directories, paths outside the workdir and read errors
        all yield ("", False)."""
        got = tools_mod.read_text(rel_path, self.workdir)
        return ("", False) if isinstance(got, str) else (got[1], True)

    def _emit_diff(self, name: str, args: dict, result: str,
                   old_text: str | None, existed: bool) -> bool:
        """Emit a DiffEvent for a successful mutating tool call.

        Returns True if a diff was emitted (so the caller skips the plain
        ToolResultEvent), False otherwise (errors, no-op edits, non-mutating tools).
        """
        if name not in _MUTATING_TOOLS or result.startswith("ERROR:"):
            return False
        if name == "move_file":
            self.event_queue.put(DiffEvent(
                op="move", path=args.get("src", ""), dst=args.get("dst", ""),
                added=0, removed=0, body=[]))
            return True
        path = args.get("path", "")
        new_text = "" if name == "delete_file" else self._read_text_safe(path)[0]
        body, added, removed = build_diff_body(old_text or "", new_text)
        if not body:
            return False  # no visible change — fall back to the plain result line
        op_map = {
            "edit_file": "edit", "replace_symbol": "edit",
            "append_to_file": "append", "write_file": "write",
            "delete_file": "delete",
        }
        self.event_queue.put(DiffEvent(
            op=op_map.get(name, "edit"), path=path,
            added=added, removed=removed, body=body,
            is_new=(name == "write_file" and not existed)))
        return True

    def _sync_context_limit(self, emit: bool = False) -> int | None:
        """Query the model's native context window and, unless the user set an
        absolute limit (context_fixed), compute the compaction limit from it.
        Returns the reported window (None when the server doesn't say)."""
        reported = self.client.context_length()
        # The model's real window is used as num_ctx so the full context is
        # available; context_limit is only the compaction threshold (the point
        # at which we start dropping old history to leave room for the reply).
        self.model_max_ctx = reported or None
        if reported and not self.context_fixed:
            pct = self.context_pct if self.context_pct is not None else 50
            self.context_limit = max(256, int(reported * pct / 100))
        if emit:
            self.event_queue.put(ChatEvent("system", self.context_note()))
        return reported or None

    def context_note(self) -> str:
        """The compaction threshold and where it comes from, as last read."""
        reported, model = self.model_max_ctx, self.client.model
        if self.context_fixed:
            return (f"Model context: {self.context_limit:,} tokens compaction threshold (set by you"
                    + (f", {reported:,} max" if reported else "") + f", {model})")
        if reported:
            pct = self.context_pct if self.context_pct is not None else 50
            return (f"Model context: {self.context_limit:,} tokens compaction threshold "
                    f"({pct}% of {reported:,} max, {model})")
        return f"Model context: unknown — using default {self.context_limit:,} tokens ({model})"

    def _fit_fixed_limit(self, reported: int | None) -> bool:
        """A limit the user set above the model's window can't be honoured: fall
        back to the percentage of the window.  True when it did."""
        if self.context_fixed and reported and self.context_limit > reported:
            self.context_fixed = False
            self._sync_context_limit()
            return True
        return False

    def _reconcile_fixed_model(self):
        """For a backend that can't switch models at runtime (llama.cpp serves the
        single model it was launched with and ignores the request's `model` field),
        the *server* — not a saved label from CLI args, prefs, or a restored session
        — is the source of truth for what is loaded. Query it and adopt the real id
        so the UI never shows a stale name after the server was relaunched with a
        different model. No-op for switchable backends (Ollama) and when the server
        is unreachable (list_models() returns [])."""
        if self.client.can_switch_model:
            return
        loaded = self.client.list_models()
        if loaded and loaded[0] != self.client.model:
            self.client.set_model(loaded[0])

    def check_backend(self) -> str:
        """Startup check against the server: which model it serves (or has) and
        its real context window, since the saved session and prefs may be stale.
        Adopts what it finds and returns the notice to show."""
        c = self.client
        want_model, want_limit = self._expected_backend
        where = f"{c.provider_name} at {c.host}"
        available = c.list_models()
        self.backend_reachable = bool(available)
        if not available:
            self.emit_status()
            return (f"Model: {c.model} — {where} is not reachable, so the model and its "
                    f"context size are unchecked (compaction at {self.context_limit:,} tokens). "
                    f"/model lists the server's models once it is up.")
        changes = []
        if not c.can_switch_model:
            self._reconcile_fixed_model()
        elif not _has_model(available, c.model):
            loaded = [m for m in c.loaded_models() if _has_model(available, m)]
            if loaded:
                c.set_model(loaded[0])
            else:
                changes.append(f"WARNING: {c.model} is not on the server — pick one with /model "
                               f"({len(available)} available)")
        if c.model != want_model:
            why = ("the server's loaded model" if not c.can_switch_model
                   else f"{want_model} is not on the server; {c.model} is loaded")
            changes.append(f"model {want_model} → {c.model} ({why})")
        reported = self._sync_context_limit()
        fixed_limit = self.context_limit
        if self._fit_fixed_limit(reported):
            changes.append(f"your {fixed_limit:,}-token context limit is over the "
                           f"model's {reported:,}-token window; now its default half")
        if want_limit is not None and want_limit != self.context_limit:
            changes.append(f"context limit {want_limit:,} → {self.context_limit:,} tokens")
        if reported:
            how = ("set by you" if self.context_fixed
                   else f"{self.context_pct if self.context_pct is not None else 50}%")
            ctx = (f"context window {reported:,} tokens, compaction at "
                   f"{self.context_limit:,} ({how})")
        else:
            ctx = (f"context window not reported, compaction at {self.context_limit:,} tokens "
                   f"({'set by you' if self.context_fixed else 'default'})")
        c.forget_thinking_caps()
        caps = c.thinking_caps()
        if caps.known:
            ctx += ("; thinking: " + ("/".join(caps.choices()) if caps.choices()
                                      else "not settable for this model"))
        if c.model != want_model:
            session_mod.save_prefs(model=c.model, provider=self.provider)
        self.emit_status()
        msg = f"Model: {c.model} ({where}) — {ctx}."
        if changes:
            msg += "\nUpdated from the saved settings: " + "; ".join(changes) + "."
        if (note := self.think_note()):
            msg += "\n" + note
        return msg

    def switch_backend(self, provider: str, host: str, model: str):
        """Point the harness at a backend, rebuilding the client when the provider
        changes, then re-read the served model and its context window."""
        self._expected_backend = (model, None)     # asked for now, not the saved one
        if provider != self.provider:
            self.client = make_client(provider, host=host, model=model,
                                      auth_token=self.client.auth_token)
            self.provider = provider
        else:
            self.client.set_host(host)
            self.client.set_model(model)
        self._est_ratio = 1.0          # another model, another tokenizer
        self._reconcile_fixed_model()
        self._sync_context_limit()
        self.client.forget_thinking_caps()
        self.emit_status()

    def set_model(self, model: str):
        """Switch model and re-sync context limit from the new model's capabilities."""
        self._est_ratio = 1.0          # another model, another tokenizer
        self.client.set_model(model)
        self._sync_context_limit(emit=True)
        self.client.forget_thinking_caps()
        if (note := self.think_note()):
            self.event_queue.put(ChatEvent("system", note))
        self.emit_status()

    # ── thinking level ────────────────────────────────────────────────────────

    @property
    def think(self) -> bool:
        """Whether thinking is asked for at all (old bool view of think_level)."""
        return self.think_level != "off"

    @think.setter
    def think(self, value: bool | str):
        self.think_level = value if isinstance(value, str) else ("on" if value else "off")

    def _think_arg(self):
        """think_level as chat() takes it; the adapter maps it onto the model."""
        return {"off": False, "on": True}.get(self.think_level, self.think_level)

    def effective_think(self) -> str:
        """What the current model is actually sent for think_level:
        off | on | low | medium | high, or n/a when it can't be set."""
        sent = self.client.wire_think(self._think_arg())
        return "n/a" if sent is None else ("on" if sent else "off") if isinstance(sent, bool) else sent

    def think_choices(self) -> list[str]:
        """The /think values the current model honours (all when unknown)."""
        caps = self.client.thinking_caps()
        return caps.choices() if caps.known else ["off", "on"]

    def think_note(self) -> str:
        """Why the model gets something other than think_level; "" when it doesn't."""
        eff = self.effective_think()
        if eff == self.think_level:
            return ""
        model = self.client.model
        if eff == "n/a":
            return (f"Thinking: {self.think_level} is kept, but {model} "
                    f"doesn't take a thinking setting — nothing is sent.")
        caps = self.client.thinking_caps()
        why = ("the server doesn't say which levels it takes" if not caps.known
               else "can't turn thinking off" if self.think_level == "off"
               else "takes on/off only" if not caps.levels
               else "takes " + "/".join(caps.levels))
        return f"Thinking: {self.think_level} → {eff} ({model} {why})."

    def refresh_backend(self) -> bool:
        """Re-read what the server serves: a llama.cpp server may have been
        relaunched with another model or context size (-c), or was still loading
        at startup.  Adopts the model, its context window and thinking caps, and
        notes a model/window change in the chat.  True when anything the status
        bar shows changed.  An unreachable (or still loading) server only flips
        backend_reachable, so the last-known values survive a restart."""
        with self._backend_lock:
            c = self.client
            before = (c.model, self.model_max_ctx, self.context_limit, c.thinking_caps(),
                      self.backend_reachable, c.supports_vision())
            if not c.list_models():
                was, self.backend_reachable = self.backend_reachable, False
                return was is not False
            self.backend_reachable = True
            self._reconcile_fixed_model()
            self._fit_fixed_limit(self._sync_context_limit())
            caps = c.refresh_thinking_caps()
            after = (c.model, self.model_max_ctx, self.context_limit, caps, True,
                     c.supports_vision())
            old_model, old_window = before[:2]
            changes = []
            if c.model != old_model:
                changes.append(f"model {old_model} → {c.model}")
                session_mod.save_prefs(model=c.model, provider=self.provider)
            if self.model_max_ctx != old_window:
                fmt = lambda n: f"{n:,}" if n else "unknown"
                changes.append(f"context window {fmt(old_window)} → "
                               f"{fmt(self.model_max_ctx)} tokens")
            if changes:
                self.event_queue.put(ChatEvent(
                    "system", "Server changed: " + "; ".join(changes)
                    + f" (compaction at {self.context_limit:,} tokens)."))
            return after != before

    # ── tool sets ─────────────────────────────────────────────────────────────

    def _tool_ctx(self) -> ToolContext:
        """What decides the tool set: the role (an executing plan is its own),
        the run mode, edit features, code index, internet and a TDD plan."""
        executing = self._plan_executing()
        stories = self.mode == "plan" and self.plan_kind == "stories"
        if self._explore is not None:
            role, tdd, stories = "explorer", False, False
        elif self.story_role:
            role, tdd, stories = self.story_role, False, True
        elif executing:
            role, tdd = "plan-exec", self.plan.tdd
        else:
            role = self.mode if self.mode in MODES else "coding"
            tdd = self.mode == "plan" and self.plan_kind == "tdd"
        return ToolContext(role=role, run_mode=self.run_mode, edit_features=self.edit_features,
                           index_on=self.index is not None, net_on=self.net_access != "off",
                           tdd=tdd, stories=stories, search_sources=self.search_sources,
                           discover=self.tools_discover, loaded=frozenset(self.loaded_tools),
                           vision=self._vision())

    def _current_tools(self) -> list[dict]:
        """Tool set for the current mode (and, in plan mode, the current phase):
        the registry's tools for this context (tools/registry.py), then the MCP
        tools, less the ones the user turned off for this role.

        fetch_url is offered only while internet access is on, so a model that
        cannot use it never sees it in the schema or in the generated reference.
        """
        tools = registry.offered(self._tool_ctx()) + self._mcp_tools()
        off = self.disabled_tools.get(self.mode, set()) - _LOCKED_TOOLS
        if off:
            tools = [t for t in tools if t["function"]["name"] not in off]
        if self.tools_discover != "off" and not self._tool_catalog():
            # Nothing left to load in this role: find_tools would only cost tokens.
            tools = [t for t in tools if t["function"]["name"] != discover_mod.FIND_TOOLS]
        return tools

    # ── loading tools on demand (/tools discover) ─────────────────────────────

    def _tool_catalog(self) -> list[dict]:
        """The tools the prompt's "More tools" catalog lists for this role,
        loaded or not, less the ones the user turned off; [] with discovery off."""
        if self.tools_discover == "off":
            return []
        cat = registry.catalog(self._tool_ctx()) + self._mcp_catalog()
        off = self.disabled_tools.get(self.mode, set())
        return [t for t in cat if t["function"]["name"] not in off]

    def load_tools(self, names, source: str) -> list[str]:
        """Load catalog tools so the next request declares them; returns the
        names newly loaded.  Names not in this role's catalog are skipped (the
        callers check them first when the model needs to hear why)."""
        catalog = {t["function"]["name"] for t in self._tool_catalog()}
        new = [n for n in dict.fromkeys(names) if n in catalog and n not in self.loaded_tools]
        if new:
            self.loaded_tools.update(new)
            self.event_queue.put(ChatEvent("system", f"Loaded {', '.join(new)} ({source})."))
        return new

    def _load_suggested(self, name: str, result: str) -> None:
        """A result that names a tool its tool may point at (Tool.suggests: a
        background run_command names stop_command) loads it, so the model can
        follow the pointer without a find_tools call first."""
        if self.tools_discover == "off":
            return
        tool = registry.get(name)
        if tool is None or not tool.suggests:
            return
        named = discover_mod.mentioned(result, set(tool.suggests) - self.loaded_tools)
        if named:
            self.load_tools(sorted(named), f"named in {name}'s result")

    def unload_tools(self, names) -> list[str]:
        """/tools unload: drop loaded tools; returns the ones that were loaded."""
        gone = [n for n in dict.fromkeys(names) if n in self.loaded_tools]
        self.loaded_tools.difference_update(gone)
        return gone

    def _find_tools(self, args: dict) -> str:
        """The find_tools call: load by exact names, else the best matches for
        a query, and give back what the model needs to call them."""
        catalog = self._tool_catalog()
        by_name = {t["function"]["name"]: t for t in catalog}
        names = args.get("names") or []
        if isinstance(names, str):
            names = [n.strip() for n in names.replace(",", " ").split()]
        names = [str(n).strip() for n in names if str(n).strip()]
        query = str(args.get("query") or "").strip()
        listing = ", ".join(by_name) or "(none)"
        if not names and not query:
            return f"ERROR: pass names (from the More tools list) or a query. Loadable: {listing}"
        if names:
            off = self.disabled_tools.get(self.mode, set())
            turned_off = [n for n in names if n in off]
            unknown = [n for n in names if n not in by_name and n not in off]
            if turned_off:
                return f"ERROR: {', '.join(turned_off)} turned off for this role by the user."
            if unknown:
                declared = {t["function"]["name"] for t in self._current_tools()}
                have = [n for n in unknown if n in declared]
                if have and len(have) == len(unknown):
                    return f"{', '.join(have)} already available — call it directly."
                return (f"ERROR: no loadable tool named {', '.join(unknown)}. "
                        f"Loadable: {listing}")
            if len(names) > discover_mod.MAX_LOAD:
                return f"ERROR: load at most {discover_mod.MAX_LOAD} tools per call."
        else:
            names = discover_mod.rank(query, catalog)
            if not names:
                return f"No loadable tool matches \"{query}\". Loadable: {listing}"
        new = self.load_tools(names, "find_tools")
        head = (f"Loaded {', '.join(new)}. Call these directly from now on:" if new
                else "Already loaded. Call these directly:")
        return head + "\n" + discover_mod.render_loaded([by_name[n] for n in names])

    # ── per-role tool choices ─────────────────────────────────────────────────

    def _role_universe(self) -> list[dict]:
        """Every tool the current role can be offered, whatever the toggles
        (loaded or not, with /tools discover on)."""
        mcp = self._mcp_tools()
        declared = {t["function"]["name"] for t in mcp}
        out = (registry.universe(self._tool_ctx()) + mcp
               + [t for t in self._mcp_catalog() if t["function"]["name"] not in declared])
        if not self._tool_catalog():     # nothing on demand: find_tools is not offered
            out = [t for t in out if t["function"]["name"] != discover_mod.FIND_TOOLS]
        return out

    def tool_choices(self) -> list[dict]:
        """The current role's tools for the frontends' pickers:
        [{name, group, enabled, locked, note, state, desc, params}], where params is
        [(name, description, required)] from the schema and state is "core", or
        "on demand" / "loaded" for a catalog tool (/tools discover)."""
        off = self.disabled_tools.get(self.mode, set())
        catalog = {t["function"]["name"] for t in self._tool_catalog()}
        out = []
        universe = sorted(self._role_universe(),
                          key=lambda t: _group_rank(_tool_group(t["function"]["name"])))
        for t in universe:
            name = t["function"]["name"]
            if name == "web_search":   # its description lists the loaded sources
                t = search_mod.web_search_tool(t, self.search_sources)
            group = _tool_group(name)
            locked, note = False, ""
            if name == discover_mod.FIND_TOOLS:
                locked, note = True, "loads the others while /tools discover is on"
            elif name in _LOCKED_TOOLS:
                locked, note = True, ("plan mode needs it" if self.mode == "plan"
                                      else "the running plan needs it")
            elif self.index is not None and name in INDEX_REPLACES:
                locked, note = True, "replaced by the code index"
            if group == "net" and self.net_access == "off":
                note = "internet access is off"
            elif group == "index" and not self.index_enabled:
                note = "code index is off"
            on = (name not in off and not (group == "net" and self.net_access == "off")
                  and not (group == "index" and not self.index_enabled)
                  and not (name in INDEX_REPLACES and self.index is not None))
            schema = t["function"].get("parameters") or {}
            required = set(schema.get("required") or ())
            params = [(p, spec.get("description", ""), p in required)
                      for p, spec in (schema.get("properties") or {}).items()]
            state = ("core" if name not in catalog else
                     "loaded" if name in self.loaded_tools else "on demand")
            out.append({"name": name, "group": group, "enabled": on,
                        "locked": locked, "note": note, "state": state,
                        "desc": t["function"].get("description", ""), "params": params})
        return out

    def reload_custom_tools(self) -> str:
        """/tools reload: read ~/.momo-harness/tools/ and .momo/tools/ again
        (tools/custom.py, tools/workspace.py)."""
        self.custom_tools = custom_mod.load_custom_tools()
        note = self.reload_workspace_tools()
        return "\n".join(n for n in (self.custom_tools.summary(), note) if n) or (
            f"Custom tools: none in {self.custom_tools.folder}; no workspace tools in .momo/tools/")

    def start_workspace_venv(self, update: bool) -> str:
        """/tools venv: build .momo/tools/.venv on a thread (pip can take a while),
        streaming its output to the chat; the tools are reloaded when it is done."""
        def work():
            emit = lambda line: self.event_queue.put(ChatEvent("system", line))
            try:
                result = workspace_mod.build_venv(self.workdir, update, emit)
            except Exception as e:           # a thread must report, not vanish
                result = f"ERROR: /tools venv failed: {type(e).__name__}: {e}"
            emit(result)
            if (note := self.reload_workspace_tools()):
                emit(note)
        threading.Thread(target=work, name="workspace-venv", daemon=True).start()
        return "Setting up .momo/tools/.venv — its output follows."

    def reload_workspace_tools(self) -> str:
        """The workspace's tools again: after an approval or a settings change,
        and when the workdir changes.  Returns the notice ('' when quiet)."""
        self.workspace_tools = workspace_mod.load_workspace_tools(self.workdir)
        self.rebuild_system_prompt()
        self.emit_status()
        return self.workspace_tools.summary()

    def check_workspace_tools(self) -> bool:
        """Reload the workspace's tools if their files, tools.json or the
        approvals changed since the last load (the model wrote a tool, the user
        edited one): the status then shows tools waiting for approval."""
        if (not self.workdir.is_dir()
                or workspace_mod.signature(self.workdir) == self.workspace_tools.signature):
            return False
        if (note := self.reload_workspace_tools()):
            self.event_queue.put(ChatEvent("system", note))
        return True

    def workspace_choices(self) -> list[dict]:
        """Every tool in .momo/tools/ with its approval state, for the web
        tools popover: [{name, status, hint, category, roles, path, desc}]."""
        out = []
        for t in self.workspace_tools.tools:
            try:
                rel = t.path.resolve().relative_to(self.workdir.resolve()).as_posix()
            except ValueError:
                rel = str(t.path)
            out.append({"name": t.name, "status": t.status,
                        "hint": "" if t.status == "loaded" else workspace_mod.status_hint(t),
                        "category": t.category, "roles": sorted(t.roles), "path": rel,
                        "desc": t.meta.get("description", "")})
        return out

    def set_tool_enabled(self, name: str, on: bool) -> str:
        """Turn one tool on or off for the current role; returns a notice.
        Turning on a net or index tool while its toggle is off turns the toggle
        on too, with only that tool of its group on for this role."""
        choice = next((c for c in self.tool_choices() if c["name"] == name), None)
        if choice is None:
            return f"ERROR: no tool '{name}' in {self.mode} mode (see /tools list)"
        if choice["locked"]:
            return f"ERROR: {name} can't be turned off ({choice['note']})"
        group = choice["group"]
        notes, others = [], set()
        # Turning the toggle on clears this group's choices first, so the set
        # is looked up only afterwards.
        if on and group == "net" and self.net_access == "off":
            self.set_net_access("on")
            others = NET_TOOL_NAMES - {name}
            notes.append("Internet access: on")
        elif on and group == "index" and not self.index_enabled:
            notes.append(self.set_index(True))
            others = INDEX_TOOL_NAMES - {name}
        off = self.disabled_tools.setdefault(self.mode, set())
        off |= others
        if on:
            off.discard(name)
        else:
            off.add(name)
        if not off:
            del self.disabled_tools[self.mode]
        self.rebuild_system_prompt()
        self.emit_status()
        if len(self.messages) > 1:
            self._autosave()
        notes.append(f"{name}: {'on' if on else 'off'} in {self.mode} mode")
        return "\n".join(notes)

    def _clear_choices(self, names: set[str]) -> None:
        """A toggle turned on: its tools are on again in every role."""
        for mode in list(self.disabled_tools):
            self.disabled_tools[mode] -= names
            if not self.disabled_tools[mode]:
                del self.disabled_tools[mode]

    def set_tools_discover(self, mode: str) -> str:
        """/tools discover off|extensions|all (a pref): which tools are listed in
        the prompt and declared only once loaded."""
        self.tools_discover = mode
        session_mod.save_prefs(tools_discover=mode)
        self.rebuild_system_prompt()
        self.emit_status()
        return self.discover_summary()

    def discover_summary(self) -> str:
        """One line on /tools discover: the mode and what it lists now."""
        what = {"off": "every tool is declared to the model",
                "extensions": "custom, workspace and MCP tools load on demand; built-ins "
                              "stay declared",
                "all": "custom, workspace and MCP tools and the rarely needed built-ins "
                       "load on demand"}[self.tools_discover]
        line = f"Load tools on demand: {self.tools_discover} — {what}"
        if self.tools_discover != "off":
            n = len(self._tool_catalog())
            line += (f" ({n} on demand in {self.mode} mode, {len(self.loaded_tools)} loaded)"
                     if n else " (none in this mode now)")
        return line

    def set_net_access(self, access: str) -> None:
        """/net off|on|local.  Turning it on turns every net tool on in every role."""
        if self.net_access == "off" and access != "off":
            self._clear_choices(set(NET_TOOL_NAMES))
        self.net_access = access
        # fetch_url enters/leaves the tool set, so the generated tool reference
        # in the system prompt has to be re-rendered.
        self.rebuild_system_prompt()
        self.emit_status()

    # ── code index ────────────────────────────────────────────────────────────

    def set_index(self, enabled: bool, clear_choices: bool = True) -> str:
        """Turn the code index on or off; returns a notice.  Turning it on turns
        every index tool on in every role, unless clear_choices is False (startup,
        where a restored session's choices stand).  Without any tree-sitter
        package there is nothing to index: the index stays off, with a warning."""
        if enabled and not code_nav.any_grammar():
            self._stop_index()
            self.index_enabled = False
            self.rebuild_system_prompt()
            self.emit_status()
            return ("WARNING: Code index: no tree-sitter packages are installed, so indexing "
                    "is off. Install them (pip install -r requirements.txt), then /index on.")
        if enabled and not self.index_enabled and clear_choices:
            self._clear_choices(INDEX_TOOL_NAMES)
        self.index_enabled = enabled
        if enabled and self.index is None:
            self._start_index()
            note = (f"Code index: on — indexing {self.workdir} in the background "
                    f"(budget {net_mod.format_size(self.index_max_bytes)}"
                    + (", loading the saved index first" if self.index_persist else "") + ").")
        elif not enabled and self.index is not None:
            note = "Code index: off" + self._stop_index()
        else:
            note = f"Code index: {'on' if enabled else 'off'}"
        self.rebuild_system_prompt()
        self.emit_status()
        return note

    def _start_index(self) -> None:
        idx = code_index.ProjectIndex(self.workdir, self.index_max_bytes,
                                      on_change=self._on_index_change,
                                      max_files=self.index_max_files,
                                      workers=self.index_workers,
                                      on_wait=self._on_index_wait)
        self.index = idx
        self._index_saved_version = -1
        code_nav.set_index_provider(idx.provide, idx.paths_under)
        idx.start(load_pickle=self.index_persist)

    def _stop_index(self, save: bool = True) -> str:
        """Stop the index (saving it first when persistence is on).  Returns
        a notice suffix, '' when there is nothing to say."""
        idx, self.index = self.index, None
        if idx is None:
            return ""
        note = ""
        if save and self.index_persist and idx.is_fresh():
            note = "\n" + idx.save()
        idx.stop()
        code_nav.set_index_provider(None)
        return note

    def restart_index(self) -> str:
        """The workdir changed: index the new one instead."""
        if not self.index_enabled:
            return ""
        note = self._stop_index()
        self._start_index()
        self.rebuild_system_prompt()
        self.emit_status()
        return f"Code index: re-indexing {self.workdir}" + note

    def shutdown_index(self) -> None:
        """On exit: save when persistence is on, then stop the thread."""
        self._stop_index()

    def _on_index_change(self, idx: "code_index.ProjectIndex") -> None:
        # Called from the indexer thread.
        if idx is not self.index:
            return
        for note in idx.pop_notices():
            self.event_queue.put(ChatEvent("system", note))
        if (self.index_persist and idx.state == "idle" and self._index_saved_version < 0
                and idx.is_fresh()):
            # Save once after the first complete build; exit and workdir changes save again.
            self._index_saved_version = idx.version
            threading.Thread(target=self._save_index_quietly, args=(idx,), daemon=True).start()
        self.emit_status()

    def index_filter(self) -> tuple[str, str]:
        """(filter text, its path).  Reading it seeds it when it doesn't exist yet."""
        idx = self.index
        text = idx.filter_text if idx is not None and not idx.filter_pending \
            else code_index.load_filter(self.workdir)[0]
        return text, str(code_index.filter_path(self.workdir))

    def set_index_filter(self, text: str) -> str:
        """Save the index filter and apply it to a running index.  Returns a notice."""
        err = code_index.save_filter(self.workdir, text)
        if err:
            return err
        n = len(ignore_rules.Rules.parse(text))
        if self.index is not None:
            self.index.set_filter(text)
            return f"Code index filter saved: {n} rules; re-listing files."
        return f"Code index filter saved: {n} rules (applies when the index is on)."

    def reset_index_filter(self) -> str:
        """Re-seed the filter from the project's current .gitignore files."""
        return self.set_index_filter(ignore_rules.seed_text(self.workdir))

    def index_breakdown(self) -> dict:
        """The index's memory composition (/index, web INDEX popover)."""
        idx = self.index
        if idx is None:
            return {"enabled": False, "limit": self.index_max_bytes,
                    "max_files": self.index_max_files, "workers": self.index_workers,
                    "workers_used": self.index_workers or code_index.auto_workers(),
                    "persist": self.index_persist,
                    "route": self.index_route,
                    "unavailable": not code_nav.any_grammar()}
        return {**code_index.breakdown(idx), "persist": self.index_persist,
                "route": self.index_route}

    def _save_index_quietly(self, idx) -> None:
        msg = idx.save()
        if msg.startswith("ERROR"):
            self.event_queue.put(ChatEvent("system", msg))

    def _wait_index(self, name: str) -> str | None:
        """Block an index-backed tool until the index is current.  Returns an
        ERROR string when cancelled, else None."""
        idx = self.index
        if idx is None or name not in code_index.WAIT_TOOLS:
            return None
        return idx.wait_fresh(self._cancel)

    def _on_index_wait(self, done: int, total: int) -> None:
        # Any query that blocks on the index — also a routed grep or an edit hint.
        prog = f" ({done}/{total} files)" if total else ""
        self.event_queue.put(ChatEvent("system", f"Waiting for the code index{prog}…"))

    def _dispatch(self, name: str, args: dict) -> str:
        err = (self._wait_index(name) or template_leak(name, args)
               or (ExploreMixin._sub_role(self) == "story-verifier"
                   and self._verifier_guard(name, args))
               or (name == "run_command" and hasattr(self, "_read_only_shell_guard")
                   and self._read_only_shell_guard(name, args)))
        if err:
            return err
        # A tool that raises must still produce a result: the assistant turn with
        # this call is already in the history, and an unanswered call breaks the
        # next request (and an escaped traceback would land on the curses screen).
        run_exit: dict = {}
        try:
            return dispatch(name, args, self.workdir, self.net_access, self.net_max_bytes,
                            self._fetch_chars(), index=self.index, cancel=self._cancel,
                            ctx=self._tool_run_ctx(name),
                            index_route=self.index_route, read_budget=self._read_budget(),
                            run_mode=self.run_mode,
                            # made on first use: it creates .momo/runs/ in the workdir
                            run_store=self.run_store if name in RUN_STORE_TOOLS else None,
                            run_output_limit=self.run_output_limit,
                            search_sources=self.search_sources,
                            edit_features=self.edit_features, run_exit=run_exit,
                            run_compact=self.cavecat != "off", image_prep=self.image_prep,
                            attached_images=self._attached_names() if name == "view_image" else (),
                            # a story leaves no server behind for the next one (run 6:
                            # 17 "Address already in use" from `python3 server.py &`)
                            run_reap=ExploreMixin._sub_role(self) is not None,
                            checkpoints=self.checkpoints)
        except Exception as e:
            return f"ERROR: {name} failed: {type(e).__name__}: {e}"
        finally:
            # The real exit code of a run_command (None: stopped, or not one).
            self._last_run_exit = run_exit.get("code")

    def _read_only_shell_guard(self, name: str, args: dict) -> str:
        """Planning, writing stories and verifying change no project files, and
        run_command must not do it for them through the shell: the scratch
        folder (and, for the verifier, its acceptance tests) only."""
        role = ExploreMixin._sub_role(self)
        planning = getattr(self, "mode", "") == "plan" and not role and not self._plan_executing()
        if name != "run_command" or not isinstance(args, dict) or not (
                planning or role in ("story-writer", "story-verifier", "explorer")):
            return ""
        from .tools.shell import shell_writes
        allowed = (".momo/scratch/", "$MOMO_SCRATCH", "/tmp/", "/private/tmp/", "/dev/") + (
            ("tests/acceptance/",) if role == "story-verifier" else ())
        bad = [p for p in shell_writes(str(args.get("command") or ""))
               if not p.lstrip("./").startswith(tuple(a.lstrip("./") for a in allowed))]
        if not bad:
            return ""
        what = {"story-writer": "while writing stories", "story-verifier": "while verifying"}.get(
            role, "while planning")
        return (f"ERROR: not run: it writes {', '.join(bad[:4])}, and {what} you change no project "
                "files — the stories do that once the plan is approved. Put drafts and notes in "
                "the scratch folder (scratch_write)."
                + (" The verifier writes only its tests in tests/acceptance/." if role == "story-verifier" else ""))

    @property
    def run_store(self) -> "run_store_mod.RunStore":
        """This session's saved command output (/run-mode new), made on first use
        in <workdir>/.momo/runs/<session>.  A workdir change keeps the store until
        the session changes: its background commands and rN logs stay reachable."""
        store = self._run_store
        if store is None or store.root.name != self._ts:
            root = run_store_mod.session_root(self.workdir, self._ts)
            self._run_store = store = run_store_mod.RunStore(root)
            run_store_mod.prune_stale(current=root, root=root.parent)
            if root.parent != run_store_mod.runs_root():
                run_store_mod.prune_stale()       # logs from before .momo/ empty themselves
        return store

    @property
    def checkpoints(self) -> "checkpoints_mod.CheckpointStore":
        """This session's file checkpoints in this workdir (/undo, the Changes
        menu).  Reads what an earlier run saved; writes nothing until a tool writes."""
        store = self._checkpoints
        if store is None or store.session != self._ts or store.workdir != self.workdir.resolve():
            store = checkpoints_mod.CheckpointStore(self.workdir, self._ts, self.undo_max)
            store.note = lambda text: self.event_queue.put(ChatEvent("system", text))
            self._checkpoints = store
        return store

    def changes_summary(self) -> dict:
        """The Changes menu's badge: checkpoints and distinct files in the stack."""
        store = self.checkpoints
        return {"undo_count": store.count(), "changes_files": store.files_changed()}

    def undo_files(self, checkpoint: int | None = None, force: bool = False) -> str:
        """Put back what checkpoint and every later one changed (None: the newest
        one); the report, which the model also gets with the next message."""
        store = self.checkpoints
        turns = {t["id"]: t for t in store.turns()}
        r = store.undo_to(checkpoint, force)
        if not (r["restored"] or r["skipped"] or r["failed"]):
            return "Nothing to undo — no file changes since the last /keep."
        self._after_revert(r["restored"])
        taken = [turns[i] for i in r["ids"] if i in turns]
        # A rename that went back is one change: "docs/notes.md → notes.txt".
        done = set(r["restored"])
        pairs = {f["rel"]: f["from"] for t in turns.values() for f in t["files"]
                 if f.get("from") and f["rel"] in done and f["from"] in done}
        shown = [f"{rel} → {pairs[rel]}" if rel in pairs else rel
                 for rel in r["restored"] if rel not in pairs.values()]
        lines = []
        if r["restored"]:
            where = (f" (back to before {_checkpoint_name(taken[-1])})" if taken else "")
            lines.append(f"Reverted {_files(len(shown))}{where}: " + ", ".join(shown))
        if r["skipped"]:
            lines.append("Skipped, changed since momo wrote them (/undo force overwrites): "
                         + ", ".join(r["skipped"]))
        for rel, why in r["failed"]:
            lines.append(f"Could not restore {rel}: {why}")
        if (reset := self._reset_plan_progress([t.get("plan") for t in taken])):
            lines.append(reset)
        left = store.count()
        lines.append(f"{left} checkpoint{'s' if left != 1 else ''} left." if left
                     else "Nothing left to undo.")
        self.emit_status()
        return "\n".join(lines)

    def revert_file(self, path: str, force: bool = False) -> str:
        """Put one file back as it was at the last /keep."""
        store = self.checkpoints
        rel = next((f["rel"] for t in store.turns() for f in t["files"] if f["path"] == path),
                   None) or next((r["rel"] for r in store.cumulative() if r["path"] == path), path)
        err = store.revert_file(path, force)
        if err:
            return f"Could not revert {rel}: {err}"
        self._after_revert([rel])
        self.emit_status()
        return f"Reverted {rel} to how it was at the last /keep."

    def keep_files(self) -> str:
        """Accept every file change: the checkpoints are forgotten (/keep)."""
        n, files = self.checkpoints.keep()
        self.emit_status()
        if not n:
            return "Nothing to keep — no file changes since the last /keep."
        return (f"Kept {_files(files)} from {n} checkpoint{'s' if n != 1 else ''}; "
                f"/undo can't go back past this point.")

    def set_undo_max(self, n: int) -> int:
        """Set /undo-max; returns how many checkpoints that dropped now."""
        self.undo_max = n
        dropped = self.checkpoints.set_max_turns(n)
        self.emit_status()
        return dropped

    def _after_revert(self, rels: list[str]) -> None:
        """Files went back behind the model's back: forget what it read of
        them, and tell it with the next message."""
        if not rels:
            return
        if self.index is not None:
            self.index.invalidate([str(self.workdir / r) for r in rels])
        self._last_run = self._last_failed_call = None
        self._reverted = list(dict.fromkeys(self._reverted + rels))

    def _take_file_note(self, text: str) -> str:
        if not self._reverted:
            return text
        names, self._reverted = ", ".join(self._reverted), []
        return (f"[momo: the user reverted these files to an earlier version since your last "
                f"reply — read them again before relying on what you saw: {names}]\n\n{text}")

    def drop_run_logs(self) -> None:
        """Delete the saved command output: the conversation that could refer to
        it is gone (/clear, /new, a loaded session)."""
        self._last_run = None
        if self._run_store is not None:
            self._run_store.clear()
            self._run_store = None

    def _build_system_prompt(self) -> str:
        return "".join(sec["sep"] + sec["text"] for sec in self.system_prompt_sections())

    def system_prompt_sections(self) -> list[dict]:
        """The system prompt in its parts, in order: [{key, label, text, sep}],
        where sep is what joins the part to the one before it.  Joining sep+text
        gives exactly the prompt (_build_system_prompt); /system-prompt and the
        web UI's System prompt drawer show the parts."""
        secs: list[dict] = []

        def add(key: str, label: str, text: str, sep: str = "\n\n---\n\n"):
            secs.append({"key": key, "label": label, "text": text,
                         "sep": sep if secs else ""})

        tools = self._current_tools()
        # /tools discover: the catalog lists the loadable tools, loaded or not,
        # and the reference and rules cover only the others, so the prompt never
        # depends on what was loaded and a load leaves it (and the server's
        # cached prefix up to the tool list) as it was.
        catalog = self._tool_catalog()
        listed = {t["function"]["name"] for t in catalog}
        if listed:
            tools = [t for t in tools if t["function"]["name"] not in listed]
        names = {t["function"]["name"] for t in tools}
        index_on = self.index is not None and "index_text" in names
        if index_on:
            # First and last (the navigation section), where a small model
            # weighs it most.
            add("index", "Code index banner", _index_banner(names))
        if self._explore is not None:
            role = _explorer_prompt(str(self.workdir))
            label = "Role: explorer"
        elif self.story_role == "story-writer":
            role = _story_writer_prompt(str(self.workdir))
            label = "Role: story writer"
        elif self.story_role == "story-verifier":
            role = _story_verifier_prompt(str(self.workdir))
            label = "Role: story verifier"
        elif self.story_role == "story-exec":
            # One story runs with the coding agent's prompt; the story itself is
            # the first user message of its fresh context.
            role = (_coding_prompt(str(self.workdir)) + "\n\n---\n\n" + _STORY_EXECUTION_RULES)
            label = "Role: coding (story)"
        elif self._plan_executing():
            # Execution runs with exactly the coding agent's prompt plus the plan.
            tdd = ("\n\n" + _PLAN_TDD_EXECUTION_RULES) if self.plan.tdd else ""
            role = (_coding_prompt(str(self.workdir)) + "\n\n---\n\n" + _PLAN_EXECUTION_RULES
                    + tdd + "\n\n### Current plan state\n\n" + self.plan.render_for_prompt())
            label = "Role: coding (executing plan)"
        else:
            loader = _ROLE_LOADERS.get(self.mode, _ROLE_LOADERS["coding"])
            role = loader(str(self.workdir))
            label = f"Role: {self.mode}"
            if self.mode == "plan" and self.plan_kind == "tdd":
                role = planner_for_tdd(role) + "\n\n---\n\n" + _PLAN_TDD_RULES
            if self.mode == "plan" and self.plan_kind == "stories":
                role += "\n\n---\n\n" + _PLAN_STORIES_RULES
            if self.mode == "plan" and self.plan is not None and self.plan_phase == "executing":
                role += ("\n\n---\n\n## Plan in progress\n\nThe user approved this plan and it is "
                         f"paused at step {self.plan.progress()}. If the user wants it changed, "
                         "investigate and call create_plan with the complete new plan for the "
                         "remaining work; it replaces this one.\n\n"
                         + self.plan.render_for_prompt())
            elif self.mode == "plan" and self.plan is not None:
                role += ("\n\n---\n\n## Current draft plan\n\nYou already submitted this plan; "
                         "it was not approved yet. Revise it according to the user's feedback and "
                         "call create_plan again with the complete plan.\n\n"
                         + self.plan.render_for_prompt())
        add("role", label, role, sep="\n\n")
        role_name = self._loop_role()
        # Next to the role, so a small model weighs it; nav keeps the last slot.
        if (cave := _cavecat_rules(self.cavecat, role_name)):
            add("cavecat", "Cavecat", cave)
        # The user's own instructions sit next to the role they refine, not
        # behind the (large) tool reference.
        self._guides_text = ""
        if self._guides:
            self._guides_text = (
                "## Project guides\n\nInstructions from this project's own guide files. Follow "
                "them: they refine the role above for this project (conventions, commands, "
                "style). The loop and tool rules still apply.\n\n"
                + "\n\n".join(f"### {name}\n\n{text}" for name, text in self._guides))
            add("guides", f"Project guides ({len(self._guides)})", self._guides_text)
        for name in self.active_skills:
            p = _SKILLS_DIR / f"{name}.md"
            if p.exists():
                add(f"skill:{name}", f"Skill: {name}", p.read_text(encoding="utf-8").strip())
        # The tool reference is generated from the schemas for exactly this
        # mode's tool set, so it is always in sync with the real tools (the role
        # .md files carry no tool tables).  Kept so the context breakdown can
        # attribute it to tools without re-rendering.
        if (mcp := self._mcp_prompt_section(names | listed)):
            add("mcp", "MCP servers", mcp)
        self._tool_ref = render_tool_reference(tools, self.tool_ref)
        add("tools", f"Tool reference ({len(tools)} tools, {self.tool_ref})", self._tool_ref)
        self._catalog_text = discover_mod.render_catalog(catalog) if catalog else ""
        if catalog:
            add("discover", f"More tools ({len(catalog)}, load with find_tools)",
                self._catalog_text)
        net = _net_rules(role_name, names, set(self.search_sources.sources))
        if net:
            add("net", "Using the internet", net)
        # The parts that change with the directory and the day (working directory,
        # date, git state) come after everything that doesn't, so a server that
        # reuses any shared prefix keeps the role, rules and tool reference cached
        # across projects and days.  (A recurrent or hybrid model, e.g. Ornith or
        # Qwen3.5, only resumes from checkpoints at earlier prompt ends: no gain or
        # loss there.)  Nav keeps the last slot.
        add("env", "Environment",
            _environment(self.workdir, names, self.net_access, bool(self.unattended),
                         self.environment_notes))
        add("nav", "Navigating code" + (" (code index)" if index_on else ""),
            _nav_rules(role_name, names, index_on))
        return secs

    def system_prompt_view(self) -> dict:
        """/system-prompt and GET /api/system-prompt: the prompt's parts with token
        estimates, plus the tool schemas the API sends alongside it."""
        secs = self.system_prompt_sections()
        tools = self._current_tools() if self.tools_enabled else []
        return {
            "mode": self.mode,
            "text": "".join(s["sep"] + s["text"] for s in secs),
            "total_tokens": sum(text_tokens(s["sep"] + s["text"]) for s in secs),
            "sections": [{"key": s["key"], "label": s["label"], "text": s["text"],
                          "tokens": text_tokens(s["text"])} for s in secs],
            "schemas": {"label": f"Tool schemas ({len(tools)} tools, sent alongside the prompt)",
                        "tokens": self._schema_tokens(),
                        "text": json.dumps(tools, indent=2, ensure_ascii=False)},
        }

    def set_mode(self, mode: str):
        changed = mode != self.mode
        self.mode = mode
        self.rebuild_system_prompt()
        self.emit_status()
        if changed:
            # Remember the switch now, not at the next turn's autosave: the
            # session keeps its mode on restore, prefs seed a fresh start.
            session_mod.save_prefs(mode=mode)
            if len(self.messages) > 1:
                self._autosave()

    def rebuild_system_prompt(self):
        """Re-render the system prompt in place.

        The prompt embeds a tool reference generated from the current tool set,
        so anything that changes which tools are offered mid-session has to call
        this or the reference goes stale — which matters for the small models
        that emit text-format tool calls by copying that reference.
        """
        prompt = {"role": "system", "content": self._build_system_prompt()}
        if self.messages and self.messages[0].get("role") == "system":
            self.messages[0] = prompt
        else:                       # a session file without one (hand-edited, damaged)
            self.messages.insert(0, prompt)

    def _read_guides(self) -> list[tuple[str, str]]:
        """The workdir's guide files as (relpath, text), capped in total size."""
        budget = min(_GUIDE_MAX_CHARS, self.context_limit)
        found, seen = [], set()
        for rel in _GUIDE_FILES:
            parent = (self.workdir / rel).parent
            try:
                path = next((p for p in sorted(parent.iterdir())
                             if p.name.lower() == Path(rel).name.lower() and p.is_file()), None)
            except OSError:
                continue
            if path is None:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            if not text or text in seen:
                continue
            seen.add(text)
            name = str(path.relative_to(self.workdir))
            if budget <= 0:
                found.append((name, f"[… omitted: {name} is {len(text):,} chars, over the guide size cap]"))
                continue
            if len(text) > budget:
                text = text[:budget] + f"\n\n[… truncated: {name} is {len(text):,} chars]"
            budget -= len(text)
            found.append((name, text))
        return found

    def reload_guides(self) -> str:
        """Re-read the project guide files (or drop them when /guides is off) and
        rebuild the system prompt.  Returns a notice, '' when the toggle is off."""
        self._guides = self._read_guides() if self.guides else []
        if self.messages:
            self.rebuild_system_prompt()
        return self.guides_summary()

    def guides_summary(self) -> str:
        """What the last reload_guides() loaded, as a notice; '' when /guides is off."""
        if not self.guides:
            return ""
        if not self._guides:
            return f"No project guide files found in {self.workdir}"
        names = ", ".join(name for name, _ in self._guides)
        return f"Project guides loaded: {names} (~{text_tokens(self._guides_text):,} tokens)"

    # ── context management ────────────────────────────────────────────────────

    @property
    def _stream_tokens(self) -> int:
        return self._stream_chars // 4

    def _ctx_pct(self) -> int:
        used = self._token_estimate + self._stream_tokens
        return min(100, int(used / self.context_limit * 100))

    def _context_categories(self) -> dict[str, int]:
        """Estimated tokens per context category (chars/4, see text_tokens).
        Thinking is kept in the transcript; what /think-history sends back counts
        as "reasoning", the rest as "thinking" (reported, never sent)."""
        cats = {key: 0 for key, _, _ in _CTX_CATEGORIES}
        sent = self._sent_reasoning()
        # Kept apart as well as counted under "tools", so _estimate can leave it out.
        cats["schemas"] = self._schema_tokens()
        cats["tools"] += cats["schemas"]
        images = self._image_tokens()
        for m in list(self.messages):
            role = m.get("role")
            text = content_text(m)
            if id(m) in images:
                cats["user" if role == "user" else "tool_results"] += images[id(m)]
            if role == "system":
                # The generated tool reference is part of the system prompt text,
                # but it is spent on tools, so it is attributed to them.
                for ref in (self._tool_ref, self._catalog_text):
                    if ref and ref in text:
                        cats["tools"] += text_tokens(ref)
                        text = text.replace(ref, "", 1)
                guides = self._guides_text
                if guides and guides in text:
                    cats["guides"] += text_tokens(guides)
                    text = text.replace(guides, "", 1)
                cats["system"] += text_tokens(text)
            elif role == "user":
                cats["user"] += text_tokens(text)
            elif role == "assistant":
                cats["assistant"] += text_tokens(text)
                cats["tool_calls"] += calls_tokens(m)
            elif role == "tool":
                cats["tool_results"] += text_tokens(text)
            elif role == "thinking":
                part = text_tokens(sent[id(m)]) if id(m) in sent else 0
                cats["reasoning"] += part
                cats["thinking"] += text_tokens(text) - part
        cats["generating"] = self._stream_tokens
        return cats

    def _schema_tokens(self) -> int:
        """Estimated tokens of the tool schemas sent with each request, cached per
        tool set (serialising them is the expensive part of an estimate)."""
        tools = self._current_tools() if self.tools_enabled else []
        key = tuple(t["function"]["name"] for t in tools)
        if self._schema_cache[0] != key:
            n = text_tokens(json.dumps(tools, separators=(",", ":"))) if tools else 0
            self._schema_cache = (key, n)
        return self._schema_cache[1]

    def context_breakdown(self) -> dict:
        """Where the context is spent, per category — backs /context and the web
        UI's context popover.  ``used`` is the status-bar figure (the server's
        measured count after a reply, the estimate before one) plus whatever is
        streaming in; the categories are always estimates."""
        cats = self._context_categories()
        return {
            "limit": self.context_limit,
            "model_max": self.model_max_ctx,
            "used": self._token_estimate + self._stream_tokens,
            "estimated": sum(cats[k] for k, _, sent in _CTX_CATEGORIES if sent),
            "measured": self._measured_tokens,
            "pct": self._ctx_pct(),
            "streaming": self._stream_tokens > 0,
            "categories": [{"key": k, "label": label, "tokens": cats[k], "sent": sent}
                           for k, label, sent in _CTX_CATEGORIES],
        }

    def _ctx_color(self, pct: int) -> str:
        if pct >= 90:
            return "red"
        if pct >= 75:
            return "yellow"
        return "normal"

    def user_turns(self) -> int:
        return self._turn_count

    def mark_turn(self):
        """Rewrite --turn-marker (if set) after a finished turn: momo-box's host-side
        syncer polls it to land the workspace as a git branch.  Never raises."""
        if self.turn_marker is None:
            return
        try:
            self._turn_marks = getattr(self, "_turn_marks", 0) + 1
            session_mod.atomic_write(self.turn_marker, json.dumps({
                "turn": self.user_turns(), "seq": self._turn_marks,
                "session": str(self._ts), "ts": time.time()}))
        except Exception as e:
            try:
                self.logger.log_error("turn marker", e)
            except Exception:
                pass

    def _recap_context(self, turns: int, budget_tokens: int) -> str:
        """The conversation since the last recap: the last `turns` user turns (capped at
        _RECAP_MAX_TURNS), dropping the oldest messages until it fits budget_tokens."""
        body = self.messages[1:]
        turns = max(1, min(turns, _RECAP_MAX_TURNS))
        start, seen = 0, 0
        for i in range(len(body) - 1, -1, -1):
            if body[i].get("role") == "user":
                seen += 1
                if seen == turns:
                    start = i
                    break
        parts: list[str] = []
        used = 0
        for m in reversed(body[start:]):          # newest first, so the oldest get dropped
            text = format_for_summary([m])
            if not text:
                continue
            cost = len(text) // 4 + 1              # same estimate as text_tokens
            if used + cost > budget_tokens:
                if not parts:                      # always keep the end of the newest message
                    parts.append(text[-budget_tokens * 4:])
                break
            parts.append(text)
            used += cost
        return "\n".join(reversed(parts))

    def momo_recap(self, client, turns: int = 1) -> list[str]:
        """Recap the `turns` user turns since the last recap as several short lines in
        momo's voice (up to MAX_RECAP_LINES), each sized to fit the companion speech
        bubble ("< "-prefixed). The context is trimmed to fit the recap call's window.
        Uses `client` (not self.client) so the caller can abort it independently.
        Returns [] on failure."""
        system = _load_role("momo-companion") or (
            f"You are Momo, a playful cat. Reply with 1-5 lines of {_RECAP_LINE_LEN} characters.")
        num_ctx = min(_RECAP_NUM_CTX, self.model_max_ctx or _RECAP_NUM_CTX)
        # Budget for the conversation: the window minus the system prompt, the
        # instruction wrapped around it (~64 tokens) and room for the reply.
        budget = num_ctx - len(system) // 4 - 64 - _RECAP_REPLY_TOKENS
        if budget <= 0:
            return []
        conversation = self._recap_context(turns, budget)
        if not conversation.strip():
            return []
        want = min(MAX_RECAP_LINES, 2 + turns)   # more happened → more to recap
        msgs = [
            {"role": "system", "content": system},
            {"role": "user", "content": f"What we did since your last recap:\n{conversation}\n\n"
                                        f"Write up to {want} speech-bubble lines, "
                                        f"{_RECAP_LINE_LEN} characters each, each about a "
                                        "different moment."},
        ]
        try:
            client.max_output_tokens = self.max_output_tokens or None
            reply = client.chat(msgs, [], think=False, num_ctx=num_ctx).content or ""
        except Exception:
            return []
        lines = fit_bubble(reply)
        # One retry within this attempt when the reply missed the length: nothing
        # fit (or every line had to be cut), or every line is a tiny fragment.
        note = None
        if not lines or all(line.endswith("…") for line in lines):
            note = f"too long! {_RECAP_LINE_LEN} characters per line"
        elif all(len(line) < _RECAP_SHORT for line in lines):
            note = (f"a bit longer please: {_RECAP_LINE_LEN} characters per line, "
                    "full little sentences")
        if note:
            msgs += [{"role": "assistant", "content": reply},
                     {"role": "user", "content": note}]
            try:
                retry = fit_bubble(client.chat(msgs, [], think=False, num_ctx=num_ctx).content)
            except Exception:
                retry = []
            # Keep whichever gives momo more to say (ties keep the first reply).
            if sum(map(len, retry)) > sum(map(len, lines)):
                lines = retry
        return [f"< {line}" for line in lines]

    def session_title(self, client, turns: int = _RECAP_MAX_TURNS) -> str:
        """A short title for this conversation: the first question plus the last
        `turns` user turns.  Uses `client` (not self.client) so the caller can abort
        it independently.  Returns "" on failure."""
        num_ctx = min(_RECAP_NUM_CTX, self.model_max_ctx or _RECAP_NUM_CTX)
        first = next((m.get("content") or "" for m in self.messages
                      if m.get("role") == "user"), "")
        first = str(first)[:1200]
        budget = num_ctx - len(first) // 4 - 128 - _TITLE_REPLY_TOKENS
        recent = self._recap_context(turns, budget) if budget > 0 else ""
        if not (first.strip() or recent.strip()):
            return ""
        msgs = [
            {"role": "system", "content": "You name conversations. Reply with the title only."},
            {"role": "user", "content": f"First message:\n{first}\n\nRecent conversation:\n"
                                        f"{recent}\n\nGive this conversation a short title "
                                        "(at most 6 words). Reply with the title only."},
        ]
        try:
            client.max_output_tokens = self.max_output_tokens or None
            reply = client.chat(msgs, [], think=False, num_ctx=num_ctx).content or ""
        except Exception:
            return ""
        return clean_title(reply)

    def remember_momo_lines(self, lines: list[str]):
        for line in lines:
            if line in self.momo_lines:
                self.momo_lines.remove(line)
            self.momo_lines.append(line)
        del self.momo_lines[:-_MOMO_LINES_MAX]

    def _sent_thinking(self) -> set[int]:
        """ids of the stored thinking messages the next request sends back: each
        goes with the assistant message right after it (reasoning that ended a
        reply on its own has none), within the /think-history window, unless it
        is marked unsent (cut off, shown as the answer, or dropped by compaction)."""
        if self.think_history == "off":
            return set()
        msgs = self.messages
        start = 0
        if self.think_history == "turn":
            start = next((i for i in range(len(msgs) - 1, -1, -1)
                          if msgs[i].get("role") == "user"), 0)
        return {id(m) for m, nxt in zip(msgs[start:], msgs[start + 1:])
                if m.get("role") == "thinking" and not m.get("unsent")
                and nxt.get("role") == "assistant"}

    def _trims_thinking(self) -> bool:
        """Send back only the decision of earlier reasoning (think_trim):
        unless /think-keep is off."""
        return self.think_keep != "off"

    def _sent_reasoning(self) -> dict[int, str]:
        """id of each stored thinking message the next request sends back ->
        the text it sends: the whole reasoning, or with /think-keep its trim.
        Trims are cached: the inputs of an earlier step never change."""
        sent = self._sent_thinking()
        if not sent:
            return {}
        trims = self._trims_thinking()
        out = {}
        for m, nxt in zip(self.messages, self.messages[1:]):
            if id(m) not in sent:
                continue
            text = m.get("content") or ""
            if trims:
                key = (id(m), len(text), id(nxt), self.think_keep)
                if key not in self._trim_cache:
                    if len(self._trim_cache) > 256:
                        self._trim_cache.clear()
                    self._trim_cache[key] = think_trim.trim(text, nxt, self.think_keep)
                text = self._trim_cache[key]
            out[id(m)] = text
        return out

    def _api_messages(self) -> list[dict]:
        """The history as the next request sends it: role="thinking" is harness-
        internal, so it is dropped, and what /think-history sends back rides on
        the following assistant message as `reasoning` (on a copy — the stored
        history is unchanged).  The adapters map `reasoning` onto their wire
        field (llama.cpp reasoning_content, Ollama thinking)."""
        sent = self._sent_reasoning()
        out, reasoning = [], None
        for m in self.messages:
            if m.get("role") == "thinking":
                reasoning = sent.get(id(m))
                continue
            if reasoning and m.get("role") == "assistant":
                m = {**m, "reasoning": reasoning}
            elif NOTE_KEY in m:
                m = {k: v for k, v in m.items() if k != NOTE_KEY}
            reasoning = None
            out.append(m)
        return self._with_images(out)

    def _vision(self) -> bool | None:
        """Whether the served model reads images (None: the server doesn't say)."""
        try:
            return self.client.supports_vision()
        except Exception:
            return None

    def _image_cut(self, messages: list[dict]) -> int:
        """Index of the first message whose images are still sent.  User
        messages are counted in blocks of IMAGE_KEEP_TURNS; the window starts at
        the block boundary that leaves at least IMAGE_KEEP_TURNS of them in it,
        so it keeps 3-5 messages and moves only every third message."""
        users = [i for i, m in enumerate(messages)
                 if m.get("role") == "user" and not is_note(m)]
        k = IMAGE_KEEP_TURNS
        first = max(0, (len(users) - k) // k * k)
        return users[first] if users else 0

    @staticmethod
    def _carries_images(m: dict) -> bool:
        """User messages and view_image results may hold image markers (other
        tool results are file contents, where a marker is just text)."""
        role = m.get("role")
        return role == "user" or (role == "tool" and m.get("name") == "view_image")

    def _with_images(self, messages: list[dict]) -> list[dict]:
        """Image markers turned into the request's `images` field (base64, as
        Ollama takes them; the llama.cpp adapter makes content parts of them):
        only in recent messages, and only for a model that reads images.  The
        rest become "[image: name — why]" lines.  Works on copies."""
        vision = self._vision()
        cut = self._image_cut(messages)
        out = []
        sent: set[tuple[str, str]] = set()   # (ref, name) of the images this request carries
        for i, m in enumerate(messages):
            content = m.get("content")
            if not (self._carries_images(m) and isinstance(content, str) and "<image " in content):
                out.append(m)
                continue
            send = vision is not False and i >= cut
            why = (f"not shown: {self.model} can't read images" if vision is False
                   else "no longer shown")
            text, images = attach_mod.expand(content, send, why, skip=self._bad_images)
            m = {**m, "content": text}
            if images:
                m["images"] = [img["data"] for img in images]
                sent.update((img["ref"], img["name"]) for img in images)
            out.append(m)
        self._sent_images = {ref for ref, _ in sent}
        self._sent_names = dict(sent)
        return out

    def _reject_images(self, e: Exception) -> list[str]:
        """After a failed request that sent images and names one in its error:
        mark the images the server never read before as unreadable (all of
        them, if it had read each one already), so later requests leave them
        out.  Returns their names; [] when the error is not about images."""
        if not self._sent_images or not _RX_IMAGE_ERROR.search(str(e)):
            return []
        bad = (self._sent_images - self._ok_images) or set(self._sent_images)
        self._bad_images |= bad
        return sorted({self._sent_names.get(r, r) for r in bad})

    def _image_tokens(self) -> dict[int, int]:
        """Estimated tokens of the images the next request sends, by message id."""
        if self._vision() is False:
            return {}
        cut = self._image_cut(self.messages)
        out = {}
        for i, m in enumerate(self.messages[cut:], cut):
            content = m.get("content")
            if self._carries_images(m) and isinstance(content, str) and "<image " in content:
                n = sum(attach_mod.image_tokens(img["width"], img["height"])
                        for img in attach_mod.images_in(content)
                        if attach_mod.sendable(img) and img["ref"] not in self._bad_images)
                if n:
                    out[id(m)] = n
        return out

    def _preserve_thinking(self) -> bool | None:
        """chat_template_kwargs.preserve_thinking for the setting: templates that
        take it (Qwen3.8, Gemma 4) otherwise render old turns their own way."""
        return {"turn": False, "all": True}.get(self.think_history)

    def _estimate(self, schemas: bool = False) -> int:
        """Estimated tokens of the messages the next request sends (stored thinking
        counts only where /think-history sends it back).  With ``schemas`` the tool schemas are included too — the
        full request, as the status bar shows it.  Compaction measures without
        them: they are fixed per mode, so compacting cannot shrink them."""
        cats = self._context_categories()
        total = sum(cats[k] for k, _, sent in _CTX_CATEGORIES if sent and k != "generating")
        return total if schemas else total - cats["schemas"]

    def _compact_limit(self) -> int:
        """The compaction limit in the estimate's units: context_limit scaled by
        how far the estimate fell short of the server's count last time."""
        return max(1, int(self.context_limit / self._est_ratio))

    def _note_estimate_ratio(self, estimated: int, prompt_tokens: int | None) -> None:
        """Learn the estimate's shortfall from a reply the server counted:
        clamped to 1-4 (never relaxes compaction below the plain estimate)."""
        if prompt_tokens and estimated > 0:
            self._est_ratio = min(4.0, max(1.0, prompt_tokens / estimated))

    def _read_budget(self) -> int:
        """Characters one read_file may return: the context the next request
        leaves free, less _READ_RESERVE % of the window (tokens as the harness
        estimates them, 4 characters each)."""
        limit = self._compact_limit()
        left = limit - self._estimate(schemas=True) - limit * _READ_RESERVE // 100
        return max(left, _READ_FLOOR_TOKENS) * 4

    def _answer_from_thinking(self, thinking: str) -> None:
        """End a turn whose reply came only as reasoning by showing that
        reasoning as the answer, instead of ending with nothing."""
        text = thinking.strip()
        # It is the answer now; sending it back as reasoning too would double it.
        last = next((m for m in reversed(self.messages) if m.get("role") == "thinking"), None)
        if last is not None:
            last["unsent"] = True
        self.messages.append({"role": "assistant", "content": text})
        self.event_queue.put(ChatEvent("system",
            "The model replied only in its reasoning; showing that as its answer."))
        self._emit_reply(text)

    def cancel(self):
        """Interrupt the running LLM call immediately."""
        self._cancel.set()
        self.client.abort()

    # ── send ──────────────────────────────────────────────────────────────────

    def _start_turn_stats(self) -> None:
        self._turn_stats = {"t0": time.monotonic(), "prompt": 0, "prompt_total": 0,
                            "prompt_cached": 0, "prompt_ms": 0.0, "eval": 0, "calls": 0,
                            "text": {k: [] for k in _OUTPUT_PARTS}}

    def _done_event(self, changes: bool = False) -> DoneEvent:
        """The DoneEvent ending a model turn, with what the turn cost.  changes:
        also the checkpoint it wrote into (one user turn; a plan run spans many)."""
        self.check_workspace_tools()         # it may have written one
        st = self._turn_stats
        cp = None
        if changes:
            try:
                cp = self.checkpoints.open_summary()
            except Exception:                # the footer must never break a turn
                cp = None
            if cp and cp["step"]:            # the turn approved a plan and ran it: no one checkpoint
                cp = None
        return DoneEvent(secs=round(time.monotonic() - st["t0"], 1), prompt_tokens=st["prompt"],
                         prompt_total=st["prompt_total"], prompt_cached=st["prompt_cached"],
                         prompt_secs=round(st["prompt_ms"] / 1000, 1), eval_tokens=st["eval"],
                         tool_calls=st["calls"], checkpoint=cp["id"] if cp else 0,
                         files_changed=cp["files"] if cp else 0, **self._output_split(st["text"]))

    def _output_split(self, text: dict[str, list[str]]) -> dict:
        """DoneEvent's think/preamble/args/reply_tokens: the server's tokenizer
        when it has one, else the usual estimate."""
        joined = ["".join(text[k]) for k in _OUTPUT_PARTS]
        counts = None
        if any(joined):
            try:
                counts = self.client.count_tokens(joined)
            except Exception:
                counts = None
        exact = counts is not None and len(counts) == len(joined)
        if not exact:
            counts = [text_tokens(t) for t in joined]
        return {f"{k}_tokens": n for k, n in zip(_OUTPUT_PARTS, counts)} | {"split_exact": exact}

    def send(self, text: str):
        """Called from the harness worker thread."""
        self._cancel.clear()
        self._turn_count += 1
        self._start_turn_stats()
        text = self._take_file_note(text)
        self.checkpoints.begin_turn(self._turn_count, (text.strip().splitlines() or [""])[0])
        try:
            self._mcp_before_turn()
            if self._plan_executing():
                # A paused plan: the user's message is extra context for the step
                # being resumed, and execution continues where it stopped.  Story
                # roles start from a fresh context, so a stories plan hands it to
                # the next story writer or story instead (run 6's "remove that
                # test" never reached anyone, and the writer did the opposite).
                if self.plan.stories:
                    self._resume_note = text.strip()
                else:
                    self._append_user(text)
                self._execute_plan()
                return
            if self.mode == "plan" and self.plan is None:
                self._note_planning_message(text)
            # An earlier turn that errored or was interrupted can leave a user or
            # tool message last; _append_user keeps the turn order valid.
            self._append_user(text)
            if self.refresh_backend():
                self.emit_status()
                if (note := self.think_note()):
                    self.event_queue.put(ChatEvent("system", note))
            self._note_unseen_images(text)     # vision as the server says now
            tools = [] if not self.tools_enabled else self._current_tools()
            outcome = self._run_loop(tools, 40 if self.mode == "design" else 100)
            if outcome == "plan_approved":
                self._execute_plan()
        finally:
            if self._cancel.is_set() and (dropped := self.take_steer()):
                self.event_queue.put(ChatEvent("system",
                    f"Interrupted: {len(dropped)} queued message{'s' if len(dropped) != 1 else ''} "
                    "not sent (↑ brings it back)."))
            self.emit_status()
            self._autosave()
            self.event_queue.put(self._done_event(changes=True))

    def _note_unseen_images(self, text: str) -> None:
        """Tell the user when the pictures in their message won't reach the model."""
        imgs = attach_mod.images_in(text)
        if not imgs or self._vision() is not False:
            return
        names = ", ".join(i["name"] for i in imgs)
        self.event_queue.put(ChatEvent("system",
            f"WARNING: {self.model} can't read images, so it gets only the name of {names}. "
            "Switch to a vision model (Ollama: one listing the vision capability, e.g. "
            "qwen2.5vl or gemma3; llama.cpp: a server started with --mmproj) to send pictures."))

    def report_crash(self, where: str, exc: BaseException) -> None:
        """A worker run raised (a bug, not a tool error — those become results):
        log the traceback, give every call left without a result one so the next
        request is well-formed, save, and tell the frontends."""
        try:
            self.logger.log_error(where, exc)
        except Exception:
            pass
        self._settle_unanswered()
        try:
            self._autosave()
        except Exception:
            pass
        self.event_queue.put(ErrorEvent(
            f"Internal error ({where}): {type(exc).__name__}: {exc} — the turn stopped; "
            f"the traceback is in {self.logger.path.name}."))

    def _settle_unanswered(self) -> None:
        """Results for the newest batch's calls that have none (a crash between
        appending the assistant turn and running its calls)."""
        msgs = self.messages
        i = next((k for k in range(len(msgs) - 1, 0, -1)
                  if msgs[k].get("role") == "assistant" and msgs[k].get("tool_calls")), None)
        if i is None or any(m.get("role") in ("user", "assistant") for m in msgs[i + 1:]):
            return
        answered = sum(1 for m in msgs[i + 1:] if m.get("role") == "tool")
        for call in msgs[i]["tool_calls"][answered:]:
            name = (call.get("function") or {}).get("name", "")
            msgs.append({"role": "tool", "name": name,
                         "content": settle.settled_result("interrupted", name)})

    def _append_user(self, text: str):
        """Append a user turn, keeping the history well-formed: bridge a tool→user
        gap with an empty assistant turn (Qwen3's template requires it) and merge
        into a trailing user turn rather than creating consecutive user messages."""
        last = self.messages[-1]["role"] if self.messages else ""
        if last == "user":
            # Merged into a note the model has not answered yet: the message
            # now holds the user's words, so it no longer counts as a note.
            self.messages[-1].pop(NOTE_KEY, None)
            self.messages[-1]["content"] = f"{self.messages[-1].get('content') or ''}\n\n{text}".strip()
        else:
            if last == "tool":
                self.messages.append({"role": "assistant", "content": None})
            self.messages.append({"role": "user", "content": text})
        self._turn_user = self.messages[-1]

    def _run_loop(self, tools: list[dict], max_iterations: int) -> str:
        """Run the model/tool loop on the current history until the model gives a
        text-only reply.  Returns the outcome: "done", "empty" (no usable reply),
        "cancelled", "error", "limit" (iteration cap), or "plan_approved" (the
        user approved a create_plan), "gate" (a TDD step paused) or "loop" (the model
        kept looping after /loop-guard's resets).  The caller emits DoneEvent and
        autosaves."""
        _MAX_ITERATIONS = max_iterations
        # Consecutive tool-only turns before injecting a respond prompt.  /cavecat
        # asks for no text between calls, so there it only catches a runaway.
        _NUDGE_AFTER = 10 if self.cavecat == "off" else 20
        quiet = self.cavecat != "off"
        investigating = self._plan_investigating()
        executing = self._plan_executing()
        plan_approved = False
        self._step_summary = None  # set by complete_step; ends the loop after this batch
        self._last_run = self._last_failed_call = None  # the user may have changed files
        self._syntax_watch.reset()
        guard = LoopGuard(self.loop_guard)
        loop_resets = 0

        iteration = 0
        tool_only_turns = 0
        last_tool: str | None = None
        empty_retried = False
        retry_msg: dict | None = None   # the injected empty-reply retry prompt
        _suppress_think_next = False  # disable thinking for one turn after cutoff or thinking-only retry
        _nudged = False
        _write_nudged = False  # one write-intent recovery nudge per send()
        cut_notes = 0          # notes for a text call the cut-off left unfinished, at most 2
        think_stops = 0        # replies the reasoning watch stopped, at most STOPS_PER_TURN
        server_retries = 0     # retries of a transient server error in a row
        overflow_compacted = False   # one compaction per turn after "prompt too long"
        image_retries = 0      # resends after leaving out an image the server could not read
        idle_calls = 0         # tool calls in a row that changed nothing (/progress-note)
        idle_notes = 0         # notes about them, at most _IDLE_NOTES
        loop_role = self._loop_role()
        next_notes = 0         # "you announced a step but took none" notes, at most _NEXT_STEP_NOTES
        compact_notice = ""    # last auto-compaction notice, to not repeat a no-op one
        while True:
            if self._cancel.is_set():
                self.event_queue.put(ChatEvent("system", "Interrupted."))
                return "cancelled"
            if iteration >= _MAX_ITERATIONS:
                self._wrap_up(_MAX_ITERATIONS)
                return "limit"
            iteration += 1
            # Messages the user typed while this turn ran (steer): before the next
            # request, as their own message (pi's steering, crush's queue).
            # An explorer leaves them for the turn that called it.
            if self._explore is None and (queued := self.take_steer()):
                for text in queued:
                    self._append_user(text)
                guard.bump()                 # the user said something: a new epoch
                idle_calls = 0
            if self._plan_draft is not None and self._explore is None:
                self._plan_draft["turns"] = iteration     # write_phase: one phase per turn
            if self._story or self._writing or self._verifying:
                self._story_tick(iteration)     # the plan view counts turns
            elif executing and self.plan is not None and not self.plan.stories:
                self._step_tick()
            # auto-compact if needed
            self._stream_chars = 0
            self._token_estimate = self._estimate(schemas=True)
            if self._estimate() > self._compact_limit():
                changed, notice = self._compact()
                # A compaction that could not help is reported once, not every iteration.
                if changed:
                    guard.bump()       # what was read before may be gone: reading it again is fine
                if changed or notice != compact_notice:
                    self.event_queue.put(ChatEvent("system", notice))
                    self.emit_status()
                compact_notice = notice
                if self._cancel.is_set():
                    # Esc during the summary: abort() already swapped in a fresh
                    # client, so going on would send a whole new request.
                    self.event_queue.put(ChatEvent("system", "Interrupted."))
                    return "cancelled"

            self.logger.log_request(
                self.mode, self.client.model,
                len(self.messages),
                self._token_estimate,
            )
            estimated_prompt = self._token_estimate

            try:
                # role="thinking" is a harness-internal representation; strip it
                # before handing the canonical history to the provider adapter.
                # Provider-specific outbound transforms (e.g. Ollama's Qwen XML
                # escaping) happen inside the adapter's chat().
                api_messages = self._api_messages()
                self.client.preserve_thinking = self._preserve_thinking()
                self.client.max_output_tokens = self.max_output_tokens or None
                think_this_turn = False if _suppress_think_next else self._think_arg()
                _suppress_think_next = False
                # num_ctx is the model's real window when known, so the model can
                # use its full context; context_limit governs compaction separately.
                num_ctx = self.model_max_ctx or self.context_limit
                watch = think_watch.ThinkWatch(self.think_budget, self.think_repeat)
                reply_watch = think_watch.ThinkWatch(0, self.reply_repeat, stream="reply")
                if think_stops >= think_watch.STOPS_PER_TURN:
                    watch = reply_watch = None
                if watch is not None and not watch.active:
                    watch = None
                if reply_watch is not None and not reply_watch.active:
                    reply_watch = None
                stream_kw = ({"on_delta": self._delta_sink(watch, reply_watch)}
                             if self.stream else {})
                try:
                    self._first_delta_at = None
                    began = time.monotonic()
                    response = self.client.chat(api_messages, tools,
                                                think=think_this_turn,
                                                num_ctx=num_ctx, **stream_kw)
                    self.perf.record(began, self._first_delta_at, time.monotonic(),
                                     getattr(response, "eval_tokens", None))
                finally:
                    if stream_kw:
                        stream_kw["on_delta"].flush()
                        self.event_queue.put(StreamEndEvent())
                    self._stream_chars = 0
            except think_watch.Overrun as over:
                think_stops += 1
                self._think_overrun(over, investigating)
                _suppress_think_next = True
                continue
            except Exception as e:
                if self._cancel.is_set():
                    self.event_queue.put(ChatEvent("system", "Interrupted."))
                    return "cancelled"
                kind = _server_error_kind(e)
                if (kind != "overflow" and image_retries < _IMAGE_RETRIES
                        and (bad := self._reject_images(e))):
                    # The server could not decode a picture.  Left in, it would
                    # fail every request while it is in the image window.
                    image_retries += 1
                    which = bad[0] if len(bad) == 1 else "one of " + ", ".join(bad)
                    self.event_queue.put(ChatEvent("system",
                        f"WARNING: the model server could not read {which} ({_clip_error(e)}). "
                        f"{'It is' if len(bad) == 1 else 'They are'} left out; sending again."))
                    iteration -= 1
                    continue
                if kind == "overflow" and not overflow_compacted:
                    # The server rejected the prompt as too long (the estimate was
                    # low, or a tool result was huge): compact once and send again.
                    overflow_compacted = True
                    changed, notice = self._compact()
                    if changed and not self._cancel.is_set():
                        guard.bump()
                        self.event_queue.put(ChatEvent("system",
                            f"The server said the prompt is too long. {notice}"))
                        self.emit_status()
                        iteration -= 1
                        continue
                if kind == "transient" and server_retries < len(_SERVER_RETRY_DELAYS):
                    delay = _SERVER_RETRY_DELAYS[server_retries]
                    server_retries += 1
                    self.event_queue.put(ChatEvent("system",
                        f"Server error ({_clip_error(e)}); retrying in {delay} s "
                        f"({server_retries}/{len(_SERVER_RETRY_DELAYS)})."))
                    if self._cancel.wait(delay):
                        self.event_queue.put(ChatEvent("system", "Interrupted."))
                        return "cancelled"
                    iteration -= 1       # a retry is not a round of the model's
                    continue
                self.event_queue.put(ErrorEvent(f"{self.client.provider_name} error: {e}"))
                return "error"
            server_retries = 0
            self._ok_images |= self._sent_images   # the server read these

            # response is a normalized ChatResponse — the adapter has already mapped
            # its provider's wire format onto this shape.
            prompt_tokens = response.prompt_tokens
            eval_tokens = response.eval_tokens
            done_reason = response.done_reason  # "stop" | "length" | None
            self._turn_stats["prompt"] = prompt_tokens or self._turn_stats["prompt"]
            self._turn_stats["prompt_total"] += prompt_tokens or 0
            self._turn_stats["prompt_cached"] += response.cached_tokens or 0
            self._turn_stats["prompt_ms"] += response.prompt_ms or 0.0
            self._turn_stats["eval"] += eval_tokens or 0

            if prompt_tokens is not None:
                self._note_estimate_ratio(estimated_prompt, prompt_tokens)
                self._token_estimate = (prompt_tokens or 0) + (eval_tokens or 0)
                self._measured_tokens = self._token_estimate
            else:
                # No server count: fold the streamed reply into the estimate so the
                # bar does not fall back when the stream preview ends.
                self._token_estimate += text_tokens((response.content or "") + (response.thinking or ""))

            # Extract thinking tokens from two sources:
            # 1. response.thinking — the adapter's reasoning field (Ollama's msg.thinking,
            #    llama.cpp's reasoning_content) when reasoning is enabled.
            # 2. <think>…</think> tags — Qwen3/Qwen3.5 embed them even when think=False.
            # Neither must re-enter the context (stored as role="thinking", filtered at API call).
            raw_thinking = response.thinking
            content, thinking_from_content = _extract_and_strip_thinking(response.content)
            if thinking_from_content and not raw_thinking:
                raw_thinking = thinking_from_content

            if raw_thinking:
                thought = {"role": "thinking", "content": raw_thinking}
                if done_reason == "length":
                    thought["unsent"] = True    # cut off mid-thought: never send it back
                self.messages.append(thought)
                self.event_queue.put(ThinkEvent(raw_thinking))

            # Native tool calls the adapter parsed from the API response.
            _calls: list[tuple[str, dict]] = [(tc.name, tc.arguments) for tc in response.tool_calls]
            # Per call, why its arguments did not parse ("": they did).
            arg_errors: list[str] = [tc.args_error for tc in response.tool_calls]

            # Recover tool calls embedded as text when the model bypassed the
            # tool API.  The call markup goes; what the model said around it stays
            # as the call's preamble, as with a native call (coder.md asks for that
            # line, and the history without it lost the model's plan).
            if not _calls and content:
                # The catalog too: a text call to a tool not loaded yet loads it.
                recovered, rest = recover_text_calls(content, tools + self._tool_catalog())
                if recovered:
                    self.text_tool_calls += len(recovered)
                    _calls = [(r["name"], r["arguments"]) for r in recovered]
                    arg_errors = [""] * len(_calls)
                    content = rest
            # After recovery, so the arguments of a text call keep the markers.
            content = _strip_turn_markers(content)
            if _calls:
                think_stops = 0     # progress: the watch's stops count again from here
            # A text call the cut-off left unfinished: nothing recovers it, so it
            # would end the turn as the reply.  Keep the text before it only (the
            # half markup breaks Qwen3's template when sent back).
            cut_call = None
            if not _calls and content and done_reason == "length" and cut_notes < 2:
                cut_call = partial_text_call(content, tools + self._tool_catalog())
                if cut_call is not None:
                    content = content[:cut_call[1]].rstrip()
            # A reply the cap cut off without a call is often a loop (a story-mud
            # story kept 61k characters of one repeated sentence, and the next
            # reply picked it up): keep only its head in the history.
            if not _calls and content and done_reason == "length":
                content = settle.trim_capped_reply(content)

            self.logger.log_response(
                self.mode, self.client.model,
                prompt_tokens, eval_tokens,
                bool(_calls),
            )
            parts = self._turn_stats["text"]
            parts["think"].append(raw_thinking or "")
            parts["preamble" if _calls else "reply"].append(content or "")
            parts["args"] += [json.dumps({"name": n, "arguments": a}, default=str) for n, a in _calls]

            # Model produced something — reset the empty-retry window so a later
            # empty response gets one fresh retry rather than failing immediately.
            if content or _calls:
                empty_retried = False

            # Emit preamble text before tool events so it appears above tool output
            # in the TUI. Deferring it until after tools run places it below the
            # result, making the response look cut off.
            if content:
                tool_only_turns = 0
                self._emit_reply(content)

            if not _calls:
                if cut_call is not None:
                    cut_notes += 1
                    name = cut_call[0]
                    cause = settle.cut_off_cause(self.max_output_tokens, eval_tokens,
                                                 response.content or "")
                    self.event_queue.put(ChatEvent("system", _cut_off_line(name, cause)))
                    if raw_thinking:
                        _suppress_think_next = True   # thinking shares the output budget
                    names = {t["function"]["name"] for t in tools}
                    self.messages.append({"role": "assistant", "content": content or None})
                    self.messages.append(note_message(settle.cut_off_text_note(name, names, cause)))
                    continue
                if not content:
                    if last_tool == "write_file" and self.mode == "design":
                        # After write_file the model sometimes returns nothing — the
                        # write already happened so this is a clean terminal state.
                        # Design mode only: there the written spec is the end.  In
                        # coding a write is a step, and a reasoning-only reply after
                        # one ("Next I must also update b.py…") ended the turn.
                        # Its answer may sit in the reasoning (seen: a summary of
                        # test failures after writing them to a file).
                        if raw_thinking and raw_thinking.strip():
                            self._answer_from_thinking(raw_thinking)
                        else:
                            self.event_queue.put(ChatEvent("system", "File written."))
                    elif not empty_retried:
                        # Retry once with an explicit prompt. Only inject a user message
                        # if the last turn is not already a user turn — consecutive user
                        # messages are not valid in Ollama's turn format.
                        empty_retried = True
                        if self.messages[-1]["role"] != "user":
                            if done_reason == "length":
                                # Generation cut off by context window — thinking consumed all tokens.
                                # Disable thinking for the retry so it has budget to respond.
                                _suppress_think_next = True
                                if raw_thinking or not tools:
                                    self.event_queue.put(ChatEvent("system",
                                        "Response cut off (context or /max-output-tokens limit). "
                                        "Retrying without thinking."))
                                    reason = "cut_off"
                                else:
                                    # Nothing to show and no reasoning: the server
                                    # dropped a tool call it never finished.
                                    self.event_queue.put(ChatEvent("system",
                                        "Response cut off before it was complete (context or "
                                        "/max-output-tokens limit). Asking for a smaller call."))
                                    reason = "cut_off_call"
                            elif raw_thinking:
                                # Model reasoned but produced no output or tool call.
                                # Disable thinking for the retry — passing think=True on a
                                # retry after a thinking-only turn causes Ollama's Qwen3
                                # XML template to generate malformed tool definitions (500).
                                _suppress_think_next = True
                                reason = "thinking_only"
                            else:
                                reason = "empty"
                            role = ("design" if self.mode == "design" and self._explore is None
                                    else "investigating" if investigating else "other")
                            retry_text = _RETRY_TEXT[reason, role]
                            # Bridge a tool→user gap: Qwen3 expects an assistant turn
                            # between tool results and the next user turn. Without it
                            # the template may produce malformed XML for tool definitions.
                            if self.messages[-1]["role"] == "tool":
                                self.messages.append({"role": "assistant", "content": None})
                            retry_msg = note_message(retry_text)
                            self.messages.append(retry_msg)
                        tool_only_turns = 0
                        continue
                    else:
                        # Second consecutive empty. Remove the injected retry message
                        # so history does not keep the harness's prompt — by identity:
                        # the reasoning stored after it means it is not always last.
                        for i, m in enumerate(self.messages):
                            if m is retry_msg:
                                del self.messages[i]
                                break
                        if raw_thinking and raw_thinking.strip():
                            # A small model often "answers" in its reasoning: show
                            # that rather than nothing.
                            self._answer_from_thinking(raw_thinking)
                            return "done"
                        self.event_queue.put(ChatEvent("system",
                            "No response. Please rephrase or add more detail and try again."))
                        return "empty"
                    return "done"
                # Design mode: model announced it would write but produced no tool call.
                # Inject one targeted nudge and continue the loop so it can comply.
                if (self.mode == "design" and self._explore is None
                        and _has_write_intent(content)
                        and not _write_nudged):
                    _write_nudged = True
                    self.messages.append({"role": "assistant", "content": content or None})
                    self.messages.append(note_message(
                        "You said you would write the design but did not call write_file. "
                        "Call write_file now with both 'path' (the file path to write) and 'content' (the complete document)."))
                    continue
                # A story or a story-writing pass ends only with its own tool, so a
                # reply without a tool call gets a note instead of ending it, up to
                # STORY_NUDGES (Gemma described an edit in text; another time it wrote
                # write_stories as Python source with a stray quote; in the story-mud
                # run a looping reply used up the only note, and the story's next
                # text reply failed it).
                run = self._story or self._writing or self._verifying
                if (run is not None and run.get("nudges", 0) < STORY_NUDGES
                        and (content or "").strip()):
                    run["nudges"] = run.get("nudges", 0) + 1
                    self.messages.append({"role": "assistant", "content": content})
                    self.messages.append(note_message(self._story_nudge(content, tools)))
                    continue
                # A stories plan written phase by phase: a reply without a tool call
                # between the outline and finish_plan ends nothing (run 7's planner
                # stored the outline, then wrote "I'm ready to start with Phase 1"
                # and the turn ended).  A question to the user still ends the turn.
                draft = getattr(self, "_plan_draft", None)
                if (draft is not None and self.mode == "plan" and self.plan is None
                        and self._explore is None and draft.get("nudges", 0) < STORY_NUDGES
                        and (content or "").strip() and not content.rstrip().endswith("?")):
                    draft["nudges"] = draft.get("nudges", 0) + 1
                    self.event_queue.put(ChatEvent(
                        "system", "The plan is not finished — asked the planner to go on."))
                    self.messages.append({"role": "assistant", "content": content})
                    self.messages.append(note_message(
                        "[Note from the harness, not the user] The plan is not finished, and a "
                        "reply without a tool call does nothing. " + self._plan_next()))
                    continue
                # Coding and momo: a reply without a tool call ends the turn, so one
                # that only announces its next step gets a note and the loop goes on
                # (a 26B stopped this way in 10 of 12 failed multi-part runs;
                # evals/multipart_bench.py).
                if ((content or "").strip() and self._ends_turn_checked()
                        and not self._cancel.is_set() and next_notes < _NEXT_STEP_NOTES
                        and announces_next_step(content)):
                    next_notes += 1
                    self.event_queue.put(ChatEvent(
                        "system", "The reply announced a next step — asked the model to continue."))
                    self.messages.append({"role": "assistant", "content": content})
                    self.messages.append(note_message(_NEXT_STEP_NOTE))
                    continue
                self.messages.append({"role": "assistant", "content": content or None})
                break

            # track consecutive tool-only turns
            if not content:
                tool_only_turns += 1

            # Append the assistant turn.  Use the minimal tool_calls format:
            # {"function": {"name": ..., "arguments": ...}} with no id or type
            # fields — Ollama's template engine rejects those in message history.
            # _calls holds both native (adapter-parsed) and text-recovered calls;
            # _strip_text_tool_calls scrubs any raw tool markup left in content so
            # tagged/XML formats don't corrupt Qwen3's prompt on the next turn.
            # Arguments are stored verbatim, write_file content included.  Replacing
            # it with a placeholder made the model doubt its write landed: it
            # rewrote the same file in a loop and eventually copied the placeholder
            # itself, overwriting the file.  Ollama's Qwen3 template is protected
            # by the adapter's XML escaping instead.
            batch_msg = {
                "role": "assistant",
                "content": _strip_text_tool_calls(content) or None,
                "tool_calls": [
                    {"function": {"name": n, "arguments": a}}
                    for n, a in _calls
                ],
            }
            self.messages.append(batch_msg)

            self._turn_stats["calls"] += len(_calls)
            loaded_before = set(self.loaded_tools)
            hit: Hit | None = None    # the first loop the guard saw in this batch
            for (name, args), args_error in zip(_calls, arg_errors):
                # Esc while an earlier call in this batch ran: the rest are not run,
                # but each gets a result so the call/result pairing holds.
                if self._cancel.is_set():
                    self.event_queue.put(ToolResultEvent(name, "not run — interrupted"))
                    self.messages.append({"role": "tool", "name": name,
                                          "content": settle.settled_result("interrupted", name)})
                    continue
                # Arguments that did not parse: running the call with {} told the model
                # an argument was missing (or ran a tool on its defaults).
                if args_error:
                    if done_reason == "length":
                        cause = settle.cut_off_cause(self.max_output_tokens, eval_tokens,
                                                     (response.content or "") + (raw_thinking or ""))
                        result = settle.settled_result(
                            "truncated", name, {t["function"]["name"] for t in tools}, cause=cause)
                        self.event_queue.put(ChatEvent("system", _cut_off_line(name, cause)))
                        if raw_thinking:
                            _suppress_think_next = True   # thinking shares the output budget
                    else:
                        result = settle.settled_result("malformed", name, error=args_error)
                    self.event_queue.put(ToolCallEvent(name, args))
                    self.event_queue.put(ToolResultEvent(name, result))
                    self.logger.log_tool_call(self.mode, self.client.model, name, args)
                    self.logger.log_tool_result(self.mode, self.client.model, name, len(result))
                    self.messages.append({"role": "tool", "name": name, "content": result})
                    # The same cut-off made again is a repeat like any failed call.
                    if hit is None or hit.severity == "nudge":
                        found = guard.record(name, args, result, batch_msg, False)
                        if found is not None and (hit is None or found.severity == "rewind"):
                            hit = found
                    if last_tool != "write_file":
                        last_tool = name
                    continue
                # complete_step ends the step: calls after it in the same batch are not
                # run, but each still gets a result so the call/result pairing holds.
                if self._step_summary is not None:
                    self.event_queue.put(ToolResultEvent(name, "not run — step already completed"))
                    self.messages.append({"role": "tool", "name": name, "content":
                        "Not run: complete_step was called earlier in this turn, which ended the step."})
                    continue

                # Rescue a file write that arrived with content but no path (some
                # models drop the trailing 'path' after a large 'content' value):
                # infer a filename instead of failing the required-argument check.
                if (name in ("write_file", "append_to_file")
                        and isinstance(args, dict)
                        and args.get("content") and not args.get("path")
                        and (inferred := _derive_write_path(args["content"], self.mode))):
                    args = {**args, "path": inferred}
                    self.event_queue.put(ChatEvent("system",
                        f"write_file was missing 'path' — inferred '{inferred}' from the content."))

                shown = _mask_tool_args(name, args)
                self.event_queue.put(ToolCallEvent(name, shown))
                self.logger.log_tool_call(self.mode, self.client.model, name, shown)

                # Snapshot the target file before a mutating tool runs so the
                # post-edit diff can be built against its previous contents.
                diff_old: str | None = None
                diff_existed = False
                # edit_files changes several files: one diff each.
                multi_snaps = ({pth: self._read_text_safe(pth)
                                for pth in tools_mod.edit_paths(args)}
                               if name == "edit_files" and isinstance(args, dict) else None)
                if name in _MUTATING_TOOLS:
                    snap_path = args.get("src") if name == "move_file" else args.get("path")
                    if snap_path:
                        diff_old, diff_existed = self._read_text_safe(snap_path)

                # A catalog tool called before it was loaded (a text call, or a
                # server that let an undeclared name through): load it and run it.
                if self.tools_discover != "off" and name not in self.loaded_tools:
                    self.load_tools([name], "called directly")

                tool = registry.get(name)
                leak = (template_leak(name, args, deep=True)
                        if tool is not None and tool.harness and isinstance(args, dict) else "")
                if name in self.disabled_tools.get(self.mode, ()):
                    # Offered no schema, but a text-recovered call or an older
                    # context can still name it.
                    result = f"ERROR: {name} is turned off for this role by the user."
                elif self._explore is not None and name not in {t["function"]["name"] for t in tools}:
                    # A text-recovered call can name any tool: the explorer only reads.
                    result = (f"ERROR: {name} is not available to the explorer, which changes "
                              "nothing. Use the tools you were given, then reply with your report.")
                elif leak:
                    # the harness's own tools never reach _dispatch, which checks the rest
                    result = leak
                elif name == discover_mod.FIND_TOOLS:
                    result = self._find_tools(args if isinstance(args, dict) else {})
                elif name == "ask_user":
                    # Block the worker thread until the TUI routes the user's answer back.
                    # The TUI detects AskUserEvent, switches to waiting-for-input state,
                    # and calls provide_user_input() when the user submits a response.
                    answer = self._ask_user(args.get("question", ""))
                    result = ("ERROR: not answered — the user interrupted the turn."
                              if self._cancel.is_set() else f"User answered: {answer}")
                    guard.bump()
                    self._plan_asked += investigating
                elif name == "ask_choice":
                    result = self._ask_choice(args if isinstance(args, dict) else {})
                    guard.bump()
                    self._plan_asked += investigating and not result.startswith("ERROR")
                elif name == "create_plan":
                    result = self._handle_create_plan(args)
                    if self.plan_phase == "executing":
                        plan_approved = True
                elif name == "write_phase":
                    result = self._handle_write_phase(args if isinstance(args, dict) else {})
                elif name == "finish_plan":
                    result = self._handle_finish_plan(args if isinstance(args, dict) else {})
                    if self.plan_phase == "executing":
                        plan_approved = True
                elif name == "revise_plan":
                    result = self._handle_revise_plan(args)
                elif name == "complete_step":
                    if executing and self.plan.tdd:
                        passed, report = self._tdd_gate()
                        if passed:
                            self._step_summary = str(args.get("summary") or "").strip()
                            # The output is in the tdd_gate result the user sees;
                            # a pass needs nothing more from the model.
                            result = "Step marked complete. Tests pass."
                        else:
                            result = ("ERROR: step not complete — the TDD gate failed.\n" + report
                                      + "\nFix this, then call complete_step again.")
                            self._tdd_refusals += 1
                            if self._tdd_refusals >= TDD_MAX_REFUSALS:
                                result += self._tdd_ask_user(report)
                    elif executing:
                        self._step_summary = str(args.get("summary") or "").strip()
                        result = "Step marked complete."
                    else:
                        result = "ERROR: complete_step is only available while executing an approved plan."
                elif name == "plan_stories":
                    result = self._handle_plan_stories(args if isinstance(args, dict) else {})
                elif name == "write_story":
                    result = self._handle_write_story(args if isinstance(args, dict) else {})
                elif name == "finish_stories":
                    result = self._handle_finish_stories(args if isinstance(args, dict) else {})
                elif name == "complete_story":
                    result = self._handle_complete_story(args if isinstance(args, dict) else {})
                elif name == "report_defect":
                    result = self._handle_report_defect(args if isinstance(args, dict) else {})
                elif name == "save_acceptance_test":
                    result = self._handle_save_acceptance_test(args if isinstance(args, dict) else {})
                elif name == "finish_verification":
                    result = self._handle_finish_verification(args if isinstance(args, dict) else {})
                elif name == "explore":
                    result = self._handle_explore(args if isinstance(args, dict) else {})
                    guard.bump()       # the explorer's reads are not this context's
                else:
                    # run_command confirmation: when enabled, block on a y/N prompt
                    # (reusing the ask_user input plumbing) before executing.
                    if name == "run_command" and self.run_confirm:
                        cmd = args.get("command", "")
                        if self._confirm(
                                f"Run this command? Reply 'y' to allow, anything else to decline.\n  $ {cmd}"):
                            result = self._dispatch(name, args)
                        else:
                            result = "ERROR: command declined by user"
                    elif name == "fetch_url" and (q := self._net_confirm_prompt(args)):
                        if self._confirm(q):
                            result = self._dispatch(name, args)
                        else:
                            result = ("ERROR: the user declined this request, so it was "
                                      "never sent. The server was not contacted and nothing "
                                      "is wrong with it. Do not retry — ask the user what "
                                      "they would like to do instead.")
                    elif name == "add_search_source":
                        result = self._add_search_source(args)
                    elif self._is_mcp_tool(name):
                        result = self._mcp_call(name, args)
                    elif (tool := registry.get(name)) is not None and tool.confirm:
                        # A custom tool that asked for approval of each call.
                        shown_args = json.dumps(args, ensure_ascii=False)[:500]
                        if self._confirm(f"Run the tool {name}? Reply 'y' to allow, anything "
                                         f"else to decline.\n  {shown_args}"):
                            result = self._dispatch(name, args)
                        else:
                            result = ("ERROR: the user declined this call, so it was not run. "
                                      "Do not retry — ask the user what they would like to do "
                                      "instead.")
                    else:
                        result = self._dispatch(name, args)
                    # A tool that windows its own output (Tool.windows_itself:
                    # fetch_url pages by net_max_chars behind an untrusted-content
                    # fence; new-mode run_command and friends return a view of a
                    # log) must not be cut here; nor MCP results (fenced too).
                    tool = registry.get(name)
                    if (self.max_tool_result > 0 and len(result) > self.max_tool_result
                            and not self._is_mcp_tool(name)
                            and not (tool is not None and tool.windows_itself is not None
                                     and tool.windows_itself(self._tool_ctx()))):
                        total = len(result)
                        cutoff = result.rfind("\n", 0, self.max_tool_result)
                        if cutoff < self.max_tool_result // 2:
                            cutoff = self.max_tool_result
                        how = ("use read_file with start_line/end_line for specific sections"
                               if name == "read_file" else
                               "ask for less: a narrower path, pattern or range")
                        result = result[:cutoff] + f"\n... (truncated after {cutoff} chars of {total} — {how})"
                result = self._annotate_result(name, args, result)
                result += self._watch_syntax(name, args, diff_old, diff_existed, multi_snaps)

                # For mutating tools, show a diff of what changed on disk instead
                # of the terse "OK" result. Falls back to ToolResultEvent on errors
                # or no-op edits so failures stay visible.
                shown = False
                if multi_snaps is not None:
                    if not result.startswith("ERROR"):
                        for pth, (old_text, existed) in multi_snaps.items():
                            shown = self._emit_diff("edit_file", {"path": pth}, result,
                                                    old_text, existed) or shown
                else:
                    shown = self._emit_diff(name, args, result, diff_old, diff_existed)
                if not shown:
                    self.event_queue.put(ToolResultEvent(
                        name, attach_mod.summarize(result) if name == "view_image" else result))
                if name == "view_image" and (shown_imgs := attach_mod.images_in(result)):
                    self.event_queue.put(ImageEvent(shown_imgs))   # the picture, in the chat
                if name in NET_TOOL_NAMES:
                    self.emit_status()        # the page cache changed: refresh the NET popover
                self.logger.log_tool_result(self.mode, self.client.model, name, len(result))

                # Store the tool name on the message so export/replay can label
                # results and templates can match responses to their calls.
                self.messages.append({"role": "tool", "name": name, "content": result})
                self._load_suggested(name, result)
                if hit is None or hit.severity == "nudge":
                    tool = registry.get(name)
                    mutating = name in DIFF_TOOLS or (
                        tool is not None and isinstance(args, dict) and bool(written_paths(tool, args)))
                    found = guard.record(name, args, result, batch_msg, mutating,
                                         self._last_run_exit if name == "run_command" else None)
                    if found is not None and (hit is None or found.severity == "rewind"):
                        hit = found
                if executing and self.plan.tdd:
                    self._track_tdd_green(name, args)

                # Track last_tool and reset counter only on successful calls.
                # write_file is sticky for the turn: design mode's end signal (the
                # empty-reply branch above), so a later tool must not overwrite it.
                _call_ok = not result.startswith("ERROR:")
                tool = registry.get(name)
                wrote = _call_ok and (name in DIFF_TOOLS or (
                    tool is not None and isinstance(args, dict) and bool(written_paths(tool, args))))
                idle_calls = 0 if wrote or name in _PROGRESS_TOOLS else idle_calls + 1
                # In design mode an edit_file revises the written spec: the
                # same finished state as the write itself.
                if _call_ok and (name == "write_file"
                                 or (name == "edit_file" and self.mode == "design")):
                    last_tool = "write_file"
                    tool_only_turns = 0  # terminal action; suppress nudge on follow-up
                elif last_tool != "write_file":
                    last_tool = name

            # Tools loaded in this batch are declared from the next request on.
            if self.loaded_tools != loaded_before and tools:
                tools = self._current_tools()

            # The user approved the plan: stop investigating and let the caller
            # drive execution.  Remaining calls in the batch have already run.
            if plan_approved:
                return "plan_approved"
            if self._tdd_pause:
                return "gate"
            if self._step_summary is not None:
                if self._step_summary:
                    self.event_queue.put(ChatEvent("assistant", self._step_summary))
                return "done"

            # A refused plan call: clear the context and start the planner again
            # from the harness's summary of it (run 5 made 17 attempts, each from
            # a context full of refused calls and broken drafts).
            if self._plan_restart:
                reasons, self._plan_restart = self._plan_restart, ""
                self._plan_restarts += 1
                self._restart_planning(reasons)
                if self._plan_restarts > PLAN_MAX_RESTARTS:
                    self._pause_planning()
                    return "paused"
                guard.reset()
                tool_only_turns, last_tool, _nudged, idle_calls = 0, None, False, 0
                continue

            # About to loop: a note, the history kept.  The next hit rewinds.
            if hit is not None and hit.severity == "nudge":
                self._nudge_loop(hit)
                continue
            # The model is looping: rewind to before the loop and replace it with
            # its own analysis of why it did not work, so it tries something else.
            if hit is not None:
                if loop_resets >= self.loop_resets:
                    after = (f", after {loop_resets} loop reset{'s' if loop_resets != 1 else ''}"
                             if loop_resets else "")
                    self.event_queue.put(ErrorEvent(
                        f"Stopped: the model kept repeating {hit.describe()} — {hit.count} "
                        f"times{after}. /loop-guard changes when this happens."))
                    return "loop"
                if not self._break_loop(hit):
                    self.event_queue.put(ChatEvent("system", "Interrupted."))
                    return "cancelled"
                loop_resets += 1
                guard.reset()
                tool_only_turns, last_tool, _nudged, idle_calls = 0, None, False, 0
                continue

            # Many calls that changed nothing, narrated or not: one note, a second
            # at twice the count, then the loop guard and the iteration cap decide.
            idle_after = _IDLE_AFTER.get(loop_role, 15)
            if (self.progress_note and idle_notes < _IDLE_NOTES
                    and idle_calls >= idle_after * (idle_notes + 1)):
                idle_notes += 1
                if loop_role == "story-writer":
                    since, act = "a story written", (self._writer_next(self._writing)
                                                    if self._writing else "")
                else:
                    since, act = _IDLE_ACT.get(loop_role, _IDLE_ACT["coding"])
                self.event_queue.put(ChatEvent("system",
                    f"{idle_calls} tool calls without {since} — asked the model to act."))
                self.messages.append(note_message(_IDLE_NOTE.format(
                    n=idle_calls, since=since, act=act).rstrip()))
                tool_only_turns = 0
                continue

            # Inject as role "user" — Ollama's tool-use turn format expects
            # assistant → tool(s) → user; a mid-conversation system message is
            # not supported and would break the alternating turn structure.
            # Capped at one nudge per send() call to avoid polluting the history.
            if tool_only_turns >= _NUDGE_AFTER and not _nudged:
                _nudged = True
                nudge = (
                    "You have been calling tools for several turns without a text response. "
                    "If the user asked a direct question, answer it now in plain text. "
                    "If you are interviewing for a design: ask your next question with ask_user, "
                    "or, once you have enough, call write_file with both 'path' (the file path to write) and 'content' (the complete spec)."
                    if self.mode == "design" and self._explore is None else
                    "You have been calling tools for several turns without a text response. "
                    "If your investigation is complete, ask the user about the open decisions "
                    "with ask_choice, or call create_plan once they are settled. "
                    + ("Otherwise keep investigating." if quiet else
                       "Otherwise keep investigating, with one line of text alongside your next tool call.")
                    if investigating else
                    "You have been calling tools for several turns without a text response. "
                    + ("" if quiet else "Write one line on your progress with your next tool call. ")
                    + "Once the current plan step is complete and verified, call complete_step "
                    "with a short summary."
                    if executing else
                    "You have been calling tools for several turns without a text response. "
                    "If the request is done, give your summary now; otherwise write one line "
                    "on your progress together with your next tool call (a reply without a "
                    "tool call ends your turn)."
                )
                if self.story_role == "story-writer" and self._writing:
                    nudge = ("You have been calling tools for several turns. "
                             + self._writer_next(self._writing))
                elif self.story_role == "story-exec":
                    nudge = ("You have been calling tools for several turns. Once the story is "
                             "built and its examples give what they expect, call complete_story with "
                             "a short summary.")
                elif self.story_role == "story-verifier":
                    nudge = ("You have been calling tools for several turns. "
                             + _IDLE_ACT["story-verifier"][1])
                self.messages.append(note_message(nudge))
                tool_only_turns = 0

        return "done"

    # ── streaming ─────────────────────────────────────────────────────────────

    def _delta_sink(self, watch: think_watch.ThinkWatch | None = None,
                    reply_watch: think_watch.ThinkWatch | None = None):
        """Streaming callback that coalesces deltas (~50 ms / 200 chars) before
        putting them on the bus, so frontends are not flooded token by token.
        With a watch, the reasoning deltas go through it too, and with a
        reply_watch the reply text: either raises think_watch.Overrun out of
        the stream when a trip fires."""
        buf: list[str] = []
        state = {"kind": None, "ts": time.monotonic()}

        def flush():
            if buf and state["kind"]:
                text = "".join(buf)
                self.event_queue.put(DeltaEvent(state["kind"], text))
                # Streamed tokens (content and thinking alike) occupy the window
                # while they are generated: move the status bar with them.
                before = self._ctx_pct()
                self._stream_chars += len(text)
                if self._ctx_pct() != before:
                    self.emit_status()
            buf.clear()
            state["ts"] = time.monotonic()

        def emit(kind: str, text: str):
            if not text:
                return
            if self._first_delta_at is None:
                self._first_delta_at = time.monotonic()     # the Setup panel's TTFT
            if kind != state["kind"]:
                flush()
                state["kind"] = kind
            buf.append(text)
            if time.monotonic() - state["ts"] >= 0.05 or sum(map(len, buf)) >= 200:
                flush()
            if watch is not None and kind == "thinking":
                watch.feed(text)        # <think> tags in the content stream land here too
            elif reply_watch is not None and kind == "content":
                reply_watch.feed(text)

        # Qwen-style models put reasoning inside <think>…</think> in the content
        # stream; route it to "thinking" live, as the final response does. Tags may
        # be split across chunks, so a possible partial tag is held back.
        tag = {"in": False, "carry": ""}

        def on_delta(kind: str, text: str):
            if kind != "content":
                emit(kind, text)
                return
            text = tag["carry"] + text
            tag["carry"] = ""
            while text:
                marker = "</think>" if tag["in"] else "<think>"
                idx = text.find(marker)
                if idx == -1:
                    keep = next((k for k in range(min(len(marker) - 1, len(text)), 0, -1)
                                 if marker.startswith(text[-k:])), 0)
                    emit("thinking" if tag["in"] else "content", text[:len(text) - keep])
                    tag["carry"] = text[len(text) - keep:]
                    return
                emit("thinking" if tag["in"] else "content", text[:idx])
                tag["in"] = not tag["in"]
                text = text[idx + len(marker):]

        def finish():
            if tag["carry"]:
                emit("thinking" if tag["in"] else "content", tag["carry"])
                tag["carry"] = ""
            flush()

        on_delta.flush = finish
        return on_delta

    def _annotate_result(self, name: str, args: dict, result: str) -> str:
        """Notes on a tool result that only the history can give: the exact call
        that just failed, made again (a plan run sent one failing edit_file twice),
        and a run_command repeated while nothing was written, which the 9B does to
        grep another slice of a test run (8 of 14 suite runs in one plan run, and
        no command_output call despite the footer's pointer to it)."""
        key = (name, json.dumps(args, sort_keys=True, default=str))
        failed = result.startswith("ERROR")
        if failed and key == self._last_failed_call:
            result += ("\n(You made this exact call just before and it failed the same way "
                       "— change the arguments, re-reading the file if unsure, instead of "
                       "repeating it.)")
        self._last_failed_call = key if failed else None
        if name == "run_command":
            return self._rerun_note(str(args.get("command") or ""), result)
        # A write ends "no files changed since"; scratch_write keeps a TDD run
        # green but rewrites the probe a command runs (a 9B told its rewritten
        # probe had not changed went looking for stale caches instead).
        if not keeps_green(name) or name == "scratch_write":
            self._last_run = None
        return result

    def _break_loop(self, hit: Hit) -> bool:
        """Reset a loop: ask the model, with the loop still in view, why it is not
        working and what to do instead, then cut the history back to before the
        loop's first call and put that analysis in its place.  What is cut goes
        to the compaction archive, so /export full still shows it.  Returns False
        when the user cancelled (the history is then unchanged)."""
        what = hit.describe()
        self.event_queue.put(ChatEvent("system",
            f"Loop detected: {what} — {hit.count} times. Rewinding and asking for a "
            "different approach."))
        analysis = self._loop_analysis(hit, what)
        if self._cancel.is_set():
            return False
        analysed = bool(analysis)
        if analysed:
            self._emit_reply(analysis)
        else:
            # The model gave nothing usable: the facts still make the point.
            last = hit.result.strip()
            if len(last) > 400:
                last = last[:400] + "…"
            analysis = (f"I was stuck in a loop: {what}, {hit.count} times, and it did not "
                        f"get me further. The last result was:\n{last}\n\nI need a different "
                        "approach instead of repeating this.")
            self.event_queue.put(ChatEvent("system", analysis))

        msgs = self.messages
        anchor = next((i for i, m in enumerate(msgs) if m is self._turn_user), 0)
        # The loop's first call still in the history (compaction may have dropped
        # older ones), with the reasoning stored just before it.
        start = next((i for i, m in enumerate(msgs)
                      if i > anchor and any(m is o for o in hit.msgs)), None)
        removed = 0
        changes = ""
        if start is not None:
            while start - 1 > anchor and msgs[start - 1].get("role") == "thinking":
                start -= 1
            drop = set(range(start, len(msgs)))
            removed = len(drop)
            changes = self._loop_changes(msgs[start:])
            self.compacted = transcript_mod.archive_compaction(
                self.compacted, msgs, drop, {}, list(range(start)),
                max((r["n"] for r in self.compacted), default=0) + 1,
                datetime.now().isoformat(timespec="seconds"), by="loop")
            del msgs[start:]
        msgs.append({"role": "assistant", "content": analysis})
        msgs.append(note_message(_LOOP_NUDGE.format(
            what=what, changes=changes,
            removed=("The steps that led to the loop were removed from the conversation "
                     "and replaced by your analysis above. " if removed else ""))))
        self._last_run = self._last_failed_call = None
        self._token_estimate = self._estimate(schemas=True)
        self._measured_tokens = None
        self.emit_status()
        self.logger.log_loop_reset(self.mode, self.client.model, hit.kind, hit.name,
                                   hit.count, removed, analysed)
        return True

    def _think_overrun(self, over: think_watch.Overrun, investigating: bool) -> None:
        """The reasoning watch stopped a reply: drop the stream, keep the reasoning
        (shown, not sent back) and ask the model to act on what it has.  A reply
        whose text looped (over.stream "reply") keeps nothing: the text was
        already streamed to the user, and sent back it primes the next reply."""
        self.client.abort()          # stop the generation server-side, not only reading it
        reply = over.stream == "reply"
        reasoning = "" if reply else over.reasoning
        self._turn_stats["eval"] += over.tokens
        self._turn_stats["text"]["reply" if reply else "think"].append(over.reasoning)
        self.event_queue.put(ChatEvent("system", over.describe() + " — asked the model to act."))
        self.logger.log_response(self.mode, self.client.model, None, over.tokens, False)
        if reasoning.strip():
            self.event_queue.put(ThinkEvent(reasoning))
        line = over.line if len(over.line) <= 300 else over.line[:300] + "…"
        if reply:
            tail = _REPLY_REPEAT_TAIL.format(line=line)
        elif over.kind == "repeat":
            tail = _THINK_REPEAT_TAIL.format(line=line)
        else:
            tail = _THINK_BUDGET_TAIL.format(gist=think_trim.trim(reasoning, {}, "lean"))
        what = ("Your reply kept repeating itself" if reply
                else "Your reasoning kept repeating itself" if over.kind == "repeat"
                else f"Your reasoning ran past {self.think_budget:,} tokens without acting")
        if self.story_role == "story-writer" and self._writing:
            act = self._writer_next(self._writing)
        elif self.mode == "design":
            act = "Ask your next question with ask_user, or call write_file once the design is settled."
        elif investigating:
            act = ("Call the next tool, ask_choice about an open decision, or call create_plan "
                   "once the decisions are settled with the user.")
        elif self.story_role == "story-exec":
            act = ("Call the tool for your next step now; once the story is built and its examples "
                   "give what they expect, call complete_story.")
        elif self.story_role == "story-verifier":
            act = _IDLE_ACT["story-verifier"][1]
        elif self._plan_executing():
            act = "Call the tool for your next step now; once the step is verified, call complete_step."
        else:
            act = ("Call the tool for your next step now. If the work is done, give your final "
                   "summary; if you are blocked, ask with ask_user.")
        # The reasoning is stored but never sent: the note carries its gist.  The
        # empty assistant turn keeps the roles alternating (Qwen3's template).
        last = next((m.get("role") for m in reversed(self.messages)
                     if m.get("role") != "thinking"), "")
        if reasoning.strip():
            self.messages.append({"role": "thinking", "content": reasoning, "unsent": True})
        if last in ("user", "tool"):
            self.messages.append({"role": "assistant", "content": None})
        self.messages.append(note_message(_THINK_NOTE.format(
            what=what, act=act, tail=tail)))

    def _nudge_loop(self, hit: Hit) -> None:
        """Warn about a loop in the making (edit churn): a note to the model, with
        the history kept and no loop reset counted."""
        self.event_queue.put(ChatEvent("system",
            f"Loop warning: {hit.describe()} — {hit.count} times. Nudging the model."))
        self.messages.append(note_message(_CHURN_NUDGE.format(
            owner=hit.owner, count=hit.count, error=hit.error)))
        self.logger.log_loop_reset(self.mode, self.client.model, hit.kind, hit.name,
                                   hit.count, 0, False, severity="nudge")

    def _loop_changes(self, removed: list[dict]) -> str:
        """What the removed steps did to the workspace, for the nudge: the files
        their successful writes changed, and whether they ran commands."""
        files: list[str] = []
        ran = False
        for name, args, result in _paired_calls(removed):
            if result is None or result.startswith("ERROR"):
                continue
            ran = ran or name == "run_command"
            tool = registry.get(name)
            paths = (tools_mod.edit_paths(args) if name == "edit_files"
                     else written_paths(tool, args) if tool is not None else [])
            files += [p for p in paths if p not in files]
        text = (f"Those steps changed {', '.join(files)} — still changed on disk. " if files
                else "Those steps changed no files. ")
        if ran:
            text += "They also ran commands, whose effects were not undone. "
        return text

    def _ends_turn_checked(self) -> bool:
        """Whether a final reply is checked for an announced next step: coding,
        momo and chat mode (chat: "Let me read X." with no lookup).  A plan step and a story
        end with their own tools."""
        if self._explore is not None:
            return True
        return (self.mode in ("coding", "momo", "chat") and not self.story_role
                and not self._plan_executing()
                and not (self._story or self._writing or self._verifying))

    def _ask_choice(self, args: dict) -> str:
        """ask_choice: ask until the user picks an option.  Anything else they type is
        information: the model rewrites the question with it, up to _CHOICE_MAX_ROUNDS
        times, after which (or when the rewrite fails) their words go back as-is."""
        question = str(args.get("question") or "").strip()
        options = _choice_options(args.get("options"))
        if not question:
            return "ERROR: ask_choice needs a question."
        if options is None:
            return "ERROR: ask_choice needs 'options': a list of 2-6 non-empty strings."
        notes: list[str] = []
        if self.unattended:         # the rewrite rounds would each cost a model call
            self.event_queue.put(AskUserEvent(question, list(options)))
            self.event_queue.put(ChatEvent("system", "(no user) answered: the model picks"))
            return NO_USER_CHOICE
        for rounds in range(_CHOICE_MAX_ROUNDS + 1):
            answer = self._ask_user(question, options)
            if self._cancel.is_set():
                return "ERROR: not answered — the user interrupted the turn."
            picked = _match_choice(answer, options)
            if picked is not None:
                result = f"User chose option {picked + 1}: {options[picked]}"
                if notes:
                    result += "\nContext the user gave while choosing:\n" + "\n".join(
                        f"- {n}" for n in notes)
                return result
            if answer.strip():
                notes.append(answer.strip())
            if rounds == _CHOICE_MAX_ROUNDS or not notes:
                break
            self.event_queue.put(ChatEvent("system", "Refining the question with your input…"))
            refined = self._refine_choice(question, options, notes)
            if refined is None:
                break
            question, options = refined
        return (f"User did not pick an option.\nQuestion: {question}\nOptions:\n"
                f"{_numbered(options)}\nUser said:\n" + "\n".join(f"- {n}" for n in notes))

    def _refine_choice(self, question: str, options: list[str],
                       notes: list[str]) -> tuple[str, list[str]] | None:
        """The model's rewrite of an ask_choice question given the user's notes, asked
        with the conversation in context and no tools; None when the call fails or
        the reply is not a usable question."""
        msgs = self._api_messages()
        if msgs and msgs[-1].get("role") == "tool":
            msgs.append({"role": "assistant", "content": None})
        msgs.append({"role": "user", "content": _CHOICE_REFINE_PROMPT.format(
            question=question, options=_numbered(options), notes="\n".join(notes))})
        try:
            self.client.max_output_tokens = self.max_output_tokens or None
            response = self.client.chat(msgs, [], think=False,
                                        num_ctx=self.model_max_ctx or self.context_limit)
        except Exception:
            return None
        self._turn_stats["eval"] += response.eval_tokens or 0
        content, _ = _extract_and_strip_thinking(response.content or "")
        text = _strip_text_tool_calls(content or "").strip()
        start, end = text.find("{"), text.rfind("}")
        try:
            data = json.loads(text[start:end + 1]) if 0 <= start < end else None
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        new_question = str(data.get("question") or "").strip()
        new_options = _choice_options(data.get("options"))
        if not new_question or new_options is None:
            return None
        return new_question, new_options

    def _loop_analysis(self, hit: Hit, what: str) -> str:
        """The model's analysis of the loop, asked with the loop in context and no
        tools; "" when the call fails or the reply holds nothing usable."""
        return self._no_tool_reply(_LOOP_ANALYSIS_PROMPT.format(
            what=what, count=hit.count,
            between=", with nothing changing in between" if hit.kind == "call" else "",
            repeated=_LOOP_REPEATED.get(hit.kind, _LOOP_REPEATED["call"])))

    def _wrap_up(self, rounds: int) -> None:
        """The round cap: rather than stop with the history ending in tool results,
        ask once, with no tools, what is done and what is left, and give that as
        the turn's reply."""
        reply = "" if self._cancel.is_set() else self._no_tool_reply(_WRAP_UP_PROMPT)
        if not reply:
            self.event_queue.put(ErrorEvent(
                f"Tool call loop exceeded {rounds} iterations — stopping"))
            return
        self.event_queue.put(ChatEvent("system",
            f"Stopped after {rounds} rounds, the limit for one turn — the model's summary:"))
        self.messages.append({"role": "assistant", "content": reply})   # after the tool results
        self._emit_reply(reply)

    def _no_tool_reply(self, prompt: str) -> str:
        """One request with the history in view, this prompt after it and no tools
        (the loop analysis, the wrap-up at the round cap); "" when the call fails
        or the reply holds nothing usable.  Nothing is added to the history."""
        msgs = self._api_messages()
        if msgs and msgs[-1].get("role") == "tool":
            msgs.append({"role": "assistant", "content": None})
        msgs.append({"role": "user", "content": prompt})
        try:
            self.client.max_output_tokens = self.max_output_tokens or None
            response = self.client.chat(msgs, [], think=False,
                                        num_ctx=self.model_max_ctx or self.context_limit)
        except Exception:
            return ""
        self._turn_stats["eval"] += response.eval_tokens or 0
        content, _ = _extract_and_strip_thinking(response.content or "")
        return _strip_text_tool_calls(content or "").strip()

    def _watch_syntax(self, name: str, args: dict, diff_old: str | None, diff_existed: bool,
                      multi_snaps: dict | None) -> str:
        """SyntaxWatch's notes for this call: a write starts watching its files
        (from the snapshots taken before it ran), and every call reports a file
        this turn left unparseable."""
        if "feedback" not in self.edit_features or not isinstance(args, dict):
            return ""
        tool = registry.get(name)
        written = written_paths(tool, args) if tool is not None else []
        for pth in written:
            if multi_snaps is not None:
                old, existed = multi_snaps.get(pth, ("", False))
            elif pth == args.get("path"):    # the path the snapshot was taken of
                old, existed = diff_old or "", diff_existed
            else:
                continue
            self._syntax_watch.note_write(pth, self.workdir, old if existed else None)
        try:
            return self._syntax_watch.after_call(written, self.workdir)
        except Exception:
            return ""                    # a hint must never break a tool result

    def _rerun_note(self, command: str, result: str) -> str:
        """A new-mode run_command result, headed by a pointer to the earlier log
        when the same command ran last and nothing has written since.  The run
        happens anyway: tests can be flaky, and a command may read the network."""
        saved = re.search(r"^\[output saved: (.+?) — ", result, re.MULTILINE)
        if self.run_mode != "new" or not saved:
            self._last_run = None
            return result
        key = _run_key(command)
        last, self._last_run = self._last_run, (key, saved.group(1))
        if last is None or last[0] != key:
            return result
        return (f"[same command as {Path(last[1]).name} and no files changed since — "
                f'command_output(path="{last[1]}", grep="…") shows any part of that output '
                f"without running it again]\n" + result)

    def refresh_status(self):
        """Re-estimate the context (the prompt or history changed) and emit it."""
        self._token_estimate = self._estimate(schemas=True)
        self.emit_status()

    def emit_status(self):
        self.event_queue.put(self.status_event())

    def status_event(self) -> StatusEvent:
        """Snapshot of the status-bar fields (also served to the web UI).  The
        saved settings come from settings.SETTINGS, by attribute name."""
        from . import settings as settings_mod     # it imports this module
        pct = self._ctx_pct()
        return StatusEvent(
            **settings_mod.status_fields(self),
            mode=self.mode,
            model=self.client.model,
            context_limit=self.context_limit,
            backend_reachable=self.backend_reachable,
            workdir=str(self.workdir),
            ctx_pct=pct,
            ctx_color=self._ctx_color(pct),
            tools_enabled=self.tools_enabled,
            run_confirm=self.run_confirm,
            **self.changes_summary(),
            net_access=self.net_access,
            net_confirm=self.net_confirm,
            net_cache=net_mod.cache_snapshot(),
            net_cache_max=(cache := net_mod.cache_stats())["max"],
            net_cache_max_bytes=cache["max_bytes"],
            host=self.client.host,
            provider=self.provider,
            vision=self._vision(),
            queued_files=len(self.pending_attachments),
            plan_progress=self._plan_progress(),
            plan_kind=self._plan_kind_shown(),
            title=self.title,
            think_effective=self.effective_think(),
            think_choices=self.think_choices(),
            think_known=self.client.thinking_caps().known,
            # _run_store, not run_store: a status snapshot must not create the run dir.
            background=self._run_store.background_view() if self._run_store is not None else [],
            tools_off=sorted(self.disabled_tools.get(self.mode, ())),
            tools_loaded=len(self.loaded_tools),
            tools_listed=len(self._tool_catalog()),
            workspace_pending=[t.name for t in self.workspace_tools.by_status("pending")],
            skills=list(self.active_skills),
            **self._index_status_fields(),
            **self._mcp_status_fields(),
            **self._setup_status_fields(),
        )

    # ── the web UI's Setup panel (setup_view.py) ─────────────────────────────

    def _box_data(self) -> dict | None:
        """The host-written status files of the momo-box this runs in; None
        outside a box."""
        if self.box_status_dir is None:
            return None
        if self._box_status is None:
            self._box_status = setup_mod.BoxStatus(self.box_status_dir)
        data = self._box_status.read()
        # net.json holds the last 100 decisions; keep the session's whole log.
        net = data.get("net")
        if isinstance(net, dict):
            self.box_activity.merge(net.get("recent"))
        return data

    def activity_log(self) -> "setup_mod.ActivityLog":
        """The session's network activity: the box gateway's log in a box (it
        sees every request), else the web tools' own."""
        return self.box_activity if self.box_status_dir is not None else net_mod.ACTIVITY

    def setup_report(self, web: dict | None = None) -> str:
        """/setup-export and GET /api/setup/export: the setup as it is now,
        every setting, and the session's whole network activity, as Markdown."""
        from . import settings as settings_mod     # it imports this module
        view = self.setup_view(web=web, busy=True)
        settings = [[s.pref, getattr(self, s.attr), s.flag or ""]
                    for s in settings_mod.SETTINGS if s.attr is not None]
        log = self.activity_log()
        return setup_mod.report_markdown(view, log.rows(), settings, since=log.since,
                                         session=self.session_path().stem)

    def _setup_status_fields(self) -> dict:
        """The header badge: local or box, a label and one state (ok, warn,
        bad, unknown).  Never touches the network; the probe is setup_tick's."""
        lat = self.latency.view()
        down = self.backend_reachable is False or lat["ok"] is False
        slow = lat["ms"] is not None and lat["ms"] > setup_mod.SLOW_MS
        data = self._box_data()
        if data is None:
            state = "bad" if down else "warn" if slow else "ok"
            return {"setup_kind": "local", "setup_label": self.client.provider_name,
                    "setup_state": state, "setup_sync": "", "setup_latency_ms": lat["ms"],
                    "box_sync_ts": None, "box_denied_recent": 0,
                    "setup_mem_pct": None, "setup_mem_oom": False}
        mem = setup_mod.cgroup_memory(self.cgroup_root)     # a few small files, no /proc walk
        mem_pct, mem_oom, mem_state = setup_mod.mem_state(mem)
        setup, sync = data.get("setup") or {}, data.get("sync")
        sync_state = setup_mod.sync_state(sync, self._turn_count)
        if down or sync_state in ("error", "syncer-silent") or mem_state == "bad":
            state = "bad"
        elif slow or sync_state == "incoming" or mem_state == "warn":
            state = "warn"
        else:
            state = "unknown" if not data else "ok"
        last = (sync or {}).get("last") if isinstance((sync or {}).get("last"), dict) else {}
        name, net = setup.get("name") or "box", setup.get("net") or "?"
        return {"setup_kind": "box", "setup_label": setup_mod.clean(f"{name} · {net}", 80),
                "setup_state": state, "setup_sync": sync_state, "setup_latency_ms": lat["ms"],
                "box_sync_ts": last.get("ts"),
                "box_denied_recent": setup_mod.recent_denied(data.get("net")),
                "setup_mem_pct": mem_pct, "setup_mem_oom": mem_oom}

    def setup_tick(self, probe: bool) -> bool:
        """The controller's idle check: measure the model server's latency
        (only while a web page watches) and re-read the box's files; True when
        the badge's fields changed."""
        if probe:
            self.latency.probe(self.client, busy=False)
        self.mem_ring.add(self._memory_now())
        fields = self._setup_status_fields()
        changed = fields != getattr(self, "_setup_last", None)
        self._setup_last = fields
        return changed

    def _memory_now(self) -> int | None:
        """The box's memory use (its cgroup), else momo's own process."""
        if self.box_status_dir is not None:
            mem = setup_mod.cgroup_memory(self.cgroup_root)
            return mem["current"] if mem else None
        return setup_mod.self_memory()["current"]

    def memory_view(self, data: dict | None) -> dict:
        """The Setup panel's Memory section."""
        stats = (data or {}).get("stats") or {}
        setup = (data or {}).get("setup") or {}
        gw = stats.get("gateway") if isinstance(stats.get("gateway"), dict) else None
        engine = setup.get("engine_memory") if isinstance(setup.get("engine_memory"), int) else None
        if data is not None:
            mem = setup_mod.cgroup_memory(self.cgroup_root) or {}
            self.mem_ring.add(mem.get("current"))
            pct, oom, state = setup_mod.mem_state(mem)
            return {"kind": "box", **mem, "pct": pct, "state": state,
                    "processes": setup_mod.process_memory(),
                    "history": self.mem_ring.rows(), "gateway": gw, "engine_total": engine,
                    "available": bool(mem)}
        own = setup_mod.self_memory()
        self.mem_ring.add(own["current"])
        return {"kind": "local", "current": own["current"], "peak": own["peak"], "max": None,
                "pct": None, "state": "ok", "processes": [], "history": self.mem_ring.rows(),
                "machine_total": self._machine_mem.get(setup_mod.machine_memory),
                "available": own["current"] is not None}

    def server_load(self) -> dict | None:
        """What the model server is busy with (Ollama /api/ps, llama.cpp
        /slots), reused for LOAD_TTL seconds."""
        in_box = self.box_status_dir is not None

        def compute():
            try:
                return self.client.server_load(in_box=in_box)
            except Exception:
                return None
        return self._load_cache.get(compute)

    def setup_view(self, web: dict | None = None, busy: bool = False) -> dict:
        """GET /api/setup: where momo runs, where its model server runs and,
        in a box, the box's setup, network and sync status."""
        if not busy:
            self.latency.probe(self.client, busy=False)
        data = self._box_data()
        in_box = data is not None
        setup = (data or {}).get("setup") or {}
        llm = setup.get("llm") if isinstance(setup.get("llm"), dict) else {}
        location = (llm.get("location") if isinstance(llm.get("location"), dict)
                    else setup_mod.locate(self.client.host))
        perf = self.perf
        model = {
            "provider": self.client.provider_name,
            "url": setup_mod.display_url(self.client.host),
            "model": setup_mod.clean(self.client.model or "", 200),
            "location": location,
            "reachable": self.backend_reachable,
            "latency": self.latency.view(),
            "context": {"window": self.model_max_ctx, "limit": self.context_limit,
                        "used": self._token_estimate + self._stream_tokens,
                        "pct": self._ctx_pct()},
            "perf": {"rows": perf.rows(), **perf.summary()},
            "load": None if busy else self.server_load(),
        }
        mcp = [{"name": r["name"], "transport": r["transport"], "target": r["target"],
                "state": r["state"], "tools": r["tools"]} for r in self.mcp.status_rows()]
        view = {
            "kind": "box" if in_box else "local",
            "machine": setup_mod.machine_view(),
            "web": web,
            "workspace": {"path": setup_mod.clean(str(self.workdir), 300),
                          "git": self._git_cache.get(lambda: setup_mod.git_view(self.workdir)),
                          **self.changes_summary()},
            "network": {"web_tools": self.net_access, "net_confirm": self.net_confirm,
                        "mcp": mcp, "recent": net_mod.recent_hosts()},
            "model": model,
            "safeguards": (setup.get("safeguards") if in_box
                           else setup_mod.local_safeguards(self, web)),
            "turn": self._turn_count,
            "activity": self.activity_log().view("gateway" if in_box else "momo"),
            "box": None,
            "memory": self.memory_view(data),
        }
        if in_box:
            sync = data.get("sync")
            toolchain = setup.get("toolchain") if isinstance(setup.get("toolchain"), dict) else {}
            view["box"] = {
                "available": bool(data),
                "folder": (self.box_status_dir.is_dir() if self.box_status_dir else False),
                "setup": setup, "sync": sync, "net": data.get("net"),
                "sync_state": setup_mod.sync_state(sync, self._turn_count, running=busy),
                "recent_denied": setup_mod.recent_denied(data.get("net")),
                "prepare": self._prepare_cache.get(lambda: setup_mod.prepare_view(
                    toolchain, Path.home() / ".momo-box" / "prepare.json", self.workdir)),
            }
        return view

    def _index_status_fields(self) -> dict:
        idx = self.index
        base = {"index_enabled": self.index_enabled,
                "index_unavailable": not code_nav.any_grammar()}
        if idx is None:
            return {**base, "index_state": "off"}
        busy = idx.state in ("building", "refreshing") and idx.total
        return {**base, "index_state": idx.state,
                "index_progress": f"{idx.done}/{idx.total}" if busy else "",
                "index_files": idx.live_count(), "index_mem": idx.mem_used(),
                "index_degraded": idx.degraded()}

    def list_available_skills(self) -> list[str]:
        if not _SKILLS_DIR.exists():
            return []
        return sorted(p.stem for p in _SKILLS_DIR.glob("*.md"))

    def skill_choices(self) -> list[dict]:
        """Every skill for the web UI's Skills menu: [{name, title, summary,
        tokens, active}].  The title comes from the "# Skill: …" heading; the
        summary is the first prose paragraph, else the section headings."""
        out = []
        for name in self.list_available_skills():
            try:
                text = (_SKILLS_DIR / f"{name}.md").read_text(encoding="utf-8")
            except OSError:
                continue
            lines = text.strip().splitlines()
            title = name
            if lines and lines[0].startswith("# "):
                title = lines[0][2:].removeprefix("Skill:").strip() or name
            prose, heads, in_body = [], [], False
            for line in lines[1:]:
                s = line.strip()
                if s.startswith("## "):
                    in_body = True
                    # "Common mistakes (these are …)" → "Common mistakes"; every
                    # skill has a "Core rules" section, so it says nothing.
                    head = re.split(r"\s+(?:\(|—|-\s)", s[3:].strip())[0]
                    if not head.lower().endswith("core rules"):
                        heads.append(head)
                elif not in_body and s and not s.startswith(("#", "-", "*", "|", "`", ">")):
                    prose.append(s)
                elif prose and not s:
                    break
            summary = " ".join(prose) if prose else " · ".join(heads)
            summary = re.sub(r"[*`]", "", summary)
            out.append({"name": name, "title": title,
                        "summary": summary[:220] + ("…" if len(summary) > 220 else ""),
                        "tokens": text_tokens(text.strip()), "active": name in self.active_skills})
        return out

    def load_skill(self, name: str) -> str:
        name = name.removesuffix(".md")
        p = _SKILLS_DIR / f"{name}.md"
        if not p.exists():
            available = self.list_available_skills()
            hint = f"Available: {', '.join(available)}" if available else "No skills found in skills/ folder."
            return f"ERROR: skill '{name}' not found. {hint}"
        if name in self.active_skills:
            return f"Skill '{name}' is already active."
        self.active_skills.append(name)
        self.rebuild_system_prompt()
        self.refresh_status()
        return f"Skill loaded: {name}"

    def unload_skill(self, name: str) -> str:
        name = name.removesuffix(".md")
        if name not in self.active_skills:
            return f"Skill '{name}' is not active."
        self.active_skills.remove(name)
        self.rebuild_system_prompt()
        self.refresh_status()
        return f"Skill unloaded: {name}"

    def _has_conversation(self) -> bool:
        return any(m.get("role") in ("user", "assistant") for m in self.messages)

    def _autosave(self):
        # A session with no conversation yet (only settings changed) is not
        # written: it would become the newest file and be restored as an empty chat.
        if not self._has_conversation():
            session_mod.save_prefs(model=self.client.model, provider=self.provider)
            return
        session_mod.save(
            self._ts, self.client.model, self.mode,
            self.workdir, _mask_messages(self.messages), self.context_limit,
            self.active_skills,
            self.input_history,
            context_pct=self.context_pct,
            context_fixed=self.context_fixed,
            host=self.client.host,
            provider=self.provider,
            plan=self.plan.to_dict() if self.plan is not None else None,
            plan_phase=self.plan_phase,
            plan_kind=self.plan_kind,
            momo_lines=self.momo_lines,
            momo_recap_turn=self._momo_recap_turn,
            turn_count=self._turn_count,
            disabled_tools={m: sorted(n) for m, n in self.disabled_tools.items()},
            loaded_tools=sorted(self.loaded_tools),
            title=self.title,
            title_turn=self._title_turn,
            title_locked=self.title_locked,
            compacted=[{**r, "message": _mask_messages([r["message"]])[0]}
                       for r in self.compacted],
            summary_state=self.summary_state,
        )
        session_mod.save_prefs(model=self.client.model, provider=self.provider)

    def load_session(self, path: Path) -> str:
        data = session_mod.load(path)
        if path.stem != self._ts:
            self._autosave()    # keep the open session before switching away from it
        self.drop_run_logs()
        # Continue in the loaded file: later saves (and the log) go to it, and it is
        # the "current" session the web drawer marks.
        self.logger.close()
        self._ts = path.stem
        self._reverted = []
        self.logger = Logger(self._ts)
        self.messages = data["messages"]
        self.compacted = data.get("compacted", [])
        self.summary_state = {**new_summary_state(), **(data.get("summary_state") or {})}
        # Sessions saved in a mode that no longer exists (e.g. the removed
        # "writing" mode) fall back to design mode.
        mode = data.get("mode", "design")
        self.mode = mode if mode in MODES else "design"
        self.workdir = Path(data.get("workdir", str(self.workdir)))
        self._mark_current()
        self.context_pct = data.get("context_pct", None)
        # Sessions from before context_fixed saved every limit, derived or not:
        # they now follow the model's window.
        self.context_fixed = bool(data.get("context_fixed", False)) and self.context_pct is None
        # Restore the provider first: if it changed, rebuild the client so the
        # right adapter (and its default transport) is used.  The saved host is
        # provider-specific, so it must be applied against the matching adapter.
        saved_provider = data.get("provider")
        saved_host = data.get("host")
        saved_model = data.get("model", self.client.model)
        self._expected_backend = (saved_model, data.get("context_limit"))
        new_client = None
        if saved_provider and saved_provider != self.provider:
            try:
                new_client = make_client(
                    saved_provider,
                    host=saved_host or self.client.host,
                    model=saved_model,
                    auth_token=self.client.auth_token,
                )
            except ValueError:
                # Unknown provider in the session file: keep the current backend
                # (and its host/model) rather than failing to start.
                self.event_queue.put(ChatEvent("system",
                    f"Session used unknown provider {saved_provider!r}; "
                    f"staying on {self.provider} ({self.client.host})."))
        if new_client is not None:
            self.provider = saved_provider
            self.client = new_client
        elif saved_provider and saved_provider != self.provider:
            pass  # unknown provider — its host/model don't apply to the current backend
        else:
            # Restore the host before set_model, since the context-length query
            # below runs against it. Older sessions without a saved host keep the
            # current one.
            if saved_host:
                self.client.set_host(saved_host)
            self.client.set_model(saved_model)
        # A fixed-model backend may now be serving a different model than the one
        # saved in this session; trust the server over the saved label.
        self._reconcile_fixed_model()
        if self.context_fixed:
            self.context_limit = data.get("context_limit", self.context_limit)
        self._sync_context_limit()      # num_ctx still needs the model's real window
        self.client.forget_thinking_caps()
        self.active_skills = data.get("active_skills", [])
        self.disabled_tools = {m: set(n) for m, n in (data.get("disabled_tools") or {}).items() if n}
        self.loaded_tools = {str(n) for n in data.get("loaded_tools") or ()}
        saved_plan = data.get("plan")
        self.plan = Plan.from_dict(saved_plan) if saved_plan else None
        self.plan_phase = (data.get("plan_phase") or "investigating") if self.plan else "investigating"
        self.plan_kind = data.get("plan_kind") if data.get("plan_kind") in ("tdd", "stories") else "normal"
        if self.plan_phase == "executing" and self.mode == "plan":
            self.mode = "coding"   # sessions from before plans ran in coding mode
        self._reset_plan_state()     # the drafts and counters were the other session's
        self._reset_images()
        self.take_steer()            # so were messages queued for its turn
        self.input_history.clear()
        self.input_history.extend(data.get("input_history", []))
        self.momo_lines = list(data.get("momo_lines", []))
        self._momo_recap_turn = data.get("momo_recap_turn", 0)
        self.title = data.get("title") or ""
        self._title_turn = data.get("title_turn", 0)
        self.title_locked = bool(data.get("title_locked", False))
        self._turn_count = data.get("turn_count",
                                    sum(1 for m in self.messages
                                        if m.get("role") == "user" and not is_note(m)))
        self._guides = self._read_guides() if self.guides else []
        # A restored session can point at another workdir: index that one instead.
        if self.index_enabled and (self.index is None or self.index.root != self.workdir.resolve()):
            self._stop_index()
            self._start_index()
        if self.mcp.workdir != self.workdir:
            self.mcp_reload()
        if self.workspace_tools.workdir != self.workdir:
            self.workspace_tools = workspace_mod.load_workspace_tools(self.workdir)
        # Always rebuild the system prompt from the current role files and skills on
        # disk — saved sessions carry a snapshot; role/skill edits must take effect.
        self.rebuild_system_prompt()
        self._token_estimate = self._estimate(schemas=True)
        self._measured_tokens = None
        self.emit_status()
        return f"Session loaded: {path.name} ({len(self.messages)} messages)"

    def session_path(self) -> Path:
        return session_mod.session_path(self._ts)

    def steer(self, text: str) -> None:
        """Queue a message typed while a turn runs (called from the frontend's
        thread): _run_loop adds it before the model's next request."""
        with self._steer_lock:
            self._steer.append(text)
        self.event_queue.put(ChatEvent("system", "Queued — the model sees it after the current step."))
        self._note_unseen_images(text)

    def take_steer(self) -> list[str]:
        """The queued messages, and an empty queue."""
        with self._steer_lock:
            queued, self._steer = self._steer, []
        return queued

    def _mark_current(self) -> None:
        """Remember this session and its workspace for the next launch."""
        session_mod.mark_current(self._ts, self.workdir)

    def _reset_plan_state(self) -> None:
        """Forget the planning conversation's state (not the plan itself): the
        questions asked, a phase-by-phase draft, restarts, refusals and the
        resume note.  /new, /clear and a loaded session all start it afresh."""
        self._plan_asked, self._plan_gate_refused, self._plan_first_request = 0, False, ""
        self._plan_draft, self._plan_restart, self._plan_restarts, self._plan_qa = None, "", 0, []
        self._resume_note = ""
        self._plan_heuristics, self._plan_refused = {}, 0

    def _attached_names(self) -> tuple:
        """Names of the images in the user's messages, newest first."""
        names: list[str] = []
        for m in reversed(self.messages):
            if m.get("role") == "user" and not is_note(m):
                names += [i["name"] for i in attach_mod.images_in(content_text(m)) if i["name"] not in names]
        return tuple(names)

    def _reset_images(self) -> None:
        """A new, cleared or loaded conversation: files queued with /attach were
        meant for the old one, and what the server could read is asked again."""
        if self.pending_attachments:
            self.pending_attachments = []
            self.emit_status()
        self._bad_images, self._ok_images = set(), set()
        self._sent_images, self._sent_names = set(), {}

    def clear_conversation(self) -> str:
        """/clear: drop the conversation and everything carried from it, keeping
        the session's settings.  The saved copy goes too: a cleared session left
        on disk came back with its plan on the next launch, and an old compaction
        summary came back into the first message after the next compaction.
        Returns a note on the plan it discarded, or ""."""
        # An active plan goes too: it refers to a conversation that no longer exists.
        # (Safe here — the Controller rejects /clear while a plan step is running.)
        note = self.cancel_plan() if self.plan is not None else ""
        self.plan_kind = "normal"
        self._reset_plan_state()
        self._reset_images()
        self.messages = [self.messages[0]]
        self.compacted = []
        self.summary_state = new_summary_state()
        self.momo_lines = []
        self._momo_recap_turn = 0
        self._turn_count = 0
        if not self.title_locked:
            self.title, self._title_turn = "", 0
        self._last_run = self._last_failed_call = None
        self.drop_run_logs()
        self.checkpoints.keep()      # the turns they belonged to are gone
        session_mod.forget(self._ts)
        self._mark_current()
        self._token_estimate = self._estimate(schemas=True)
        self._measured_tokens = None
        return note

    def new_session(self) -> str:
        """Save the current session and start an empty one (same model/host/mode)."""
        if len(self.messages) > 1:
            self._autosave()
        self.logger.close()
        self.drop_run_logs()
        self.checkpoints.keep()     # a new conversation starts with nothing to undo
        self._reverted = []
        self._ts = session_mod.new_timestamp()
        self._mark_current()
        self.logger = Logger(self._ts)
        self.plan = None
        self.plan_phase = "investigating"
        self.plan_kind = "normal"
        self._reset_plan_state()
        self._reset_images()
        self.momo_lines = []
        self._momo_recap_turn = 0
        self.title = ""
        self.title_locked = False
        self._title_turn = 0
        self._turn_count = 0
        self.disabled_tools = {}
        self.loaded_tools = set()
        self._guides = self._read_guides() if self.guides else []
        self.messages = [{"role": "system", "content": self._build_system_prompt()}]
        self.compacted = []
        self.summary_state = new_summary_state()
        self._token_estimate = self._estimate(schemas=True)
        self._measured_tokens = None
        self.emit_status()
        notice = f"Started a new session: {self.session_path().name}"
        if (guides := self.guides_summary()):
            notice += f"\n{guides}"
        return notice

    def truncate_at_last_user(self) -> str | None:
        """Drop the last user message and everything after it (replies, tool calls,
        thinking). Returns that message's content, or None if there is none."""
        for i in range(len(self.messages) - 1, 0, -1):
            if self.messages[i].get("role") == "user" and not is_note(self.messages[i]):
                content = self.messages[i].get("content") or ""
                del self.messages[i:]
                self._token_estimate = self._estimate(schemas=True)
                self._measured_tokens = None
                self._autosave()
                self.emit_status()
                return content
        return None

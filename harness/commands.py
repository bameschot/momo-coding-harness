from __future__ import annotations

import json
import re
import shlex
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import attachments as attach_mod
from . import code_index, ignore_rules, momo_dir
from .tools import workspace as workspace_mod
from .mcp import config as mcp_config
from . import net as net_mod
from . import checkpoints as checkpoints_mod
from . import search as search_mod
from . import session as session_mod
from . import settings as settings_mod
from . import tools as tools_mod
from . import transcript as transcript_mod
from . import loop_guard as loop_guard_mod
from . import think_watch as think_watch_mod
from .compaction import content_text
from .harness import Harness, _mask_messages
from .tools import dispatch


def _format_index(harness) -> str:
    """/index: a meter of memory used against the budget, then what the index is
    made of — per category and per language, each bar a share of the index —
    in the same layout as /context."""
    b = harness.index_breakdown()
    if not b["enabled"]:
        return ("Code index: off\nTurn it on with /index on — the model then gets the "
                "index_* tools (search, text, callers, map, file).")
    fmt = net_mod.format_size
    width = 20

    def bar(frac: float) -> str:
        fill = min(width, round(frac * width))
        return "█" * fill + "░" * (width - fill)

    state = b["state"] + (f" {b['progress']}" if b["progress"] else "")
    used = b["used"] or 1
    lines = [f"Code index: {state} — {b['files']:,} files"
             + (" | PARTIAL: budget reached" if b["partial"] else ""),
             f"  {'Budget':<16}{fmt(b['used']):>9}  {b['pct']:>3}%  {bar(b['used'] / (b['limit'] or 1))}"
             f"  of {fmt(b['limit'])} (/index-max-mem)",
             f"  {'File limit':<16}{b['max_files']:>9,}  files (/index-max-files)",
             f"  {'Workers':<16}{b['workers_used']:>9}  processes for bulk builds "
             f"({'auto' if not b['workers'] else 'set'}, /index-workers)",
             f"  {'Filter':<16}{b['filter']['rules']:>9,}  rules (/index-filter)",
             "Made of:"]

    def share_row(label: str, n: int, detail: str) -> str:
        return (f"  {label:<16}{fmt(n):>9}  {n / used * 100:>3.0f}%  {bar(n / used)}"
                + (f"  {detail}" if detail else ""))
    for c in b["categories"]:
        if not c["enabled"]:
            lines.append(f"  {c['label']:<16}{'dropped':>9}     —  (over budget — /index-max-mem to restore)")
        else:
            lines.append(share_row(c["label"], c["bytes"], c["detail"]))
    if b["languages"]:
        lines.append("By language:")
        for row in b["languages"][:10]:
            lines.append(share_row(row["lang"], row["bytes"],
                                   f"{row['files']:,} file{'s' if row['files'] != 1 else ''}"))
        if len(b["languages"]) > 10:
            rest = b["languages"][10:]
            lines.append(f"  … {len(rest)} more ({sum(r['files'] for r in rest):,} files, "
                         f"{fmt(sum(r['bytes'] for r in rest))})")
        if b["shared"]:
            lines.append(share_row("shared names", b["shared"], "identifier names used across files"))
    if b["skipped"]:
        lines.append("Skipped: " + ", ".join(code_index.skip_label(k, v, b["max_files"])
                                             for k, v in b["skipped"].items()))
    if b["error"]:
        lines.append(f"Last error: {b['error']}")
    lines.append(f"  (sizes are estimates of the index's own data; save/load to disk: "
                 f"{'on' if b['persist'] else 'off'} — {code_index.pickle_path(harness.workdir)})")
    lines.append(f"  Route grep/find to the index: {'on' if b.get('route', True) else 'off'} "
                 f"(/index-route)")
    return "\n".join(lines)


@dataclass
class CommandResult:
    handled: bool
    output: str | None = None
    exit_app: bool = False
    confirm_prompt: str | None = None       # if set, TUI asks this before proceeding
    confirm_action: "callable | None" = None  # called with no args when user answers y
    tool_output: bool | None = None         # TUI sets tool-pane visibility (True=show, False=hide)
    think_output: bool | None = None        # TUI sets thinking-output visibility
    md_render: bool | None = None           # TUI sets markdown rendering
    diff_output: bool | None = None         # TUI shows/hides edit diffs
    diff_style: str | None = None           # TUI sets diff style ("compact"|"git")
    companion: bool | None = None           # TUI shows/hides momo companion bar
    replay_session: bool = False            # TUI replays loaded session messages into chat buffer
    run_compact: bool = False               # TUI runs compact on worker thread
    compact_summarise: bool = True          # passed to compact_threaded()
    run_plan: bool = False                  # TUI runs execute_plan_threaded() on a worker thread
    retry: bool = False                     # controller re-sends the last user message
    edit_index_filter: str | None = None    # TUI opens $EDITOR on this filter file
    send_prompt: str | None = None          # controller sends this to the model as a user turn
    tool_picker: bool | None = None         # frontend opens its per-role tool picker
    mcp_picker: bool | None = None          # frontend opens its MCP server picker / popover
    show_system_prompt: bool | None = None  # frontend shows the composed system prompt
    changes_menu: bool | None = None        # frontend opens the Changes menu (/changes)



def _changes_listing(harness: Harness) -> str:
    """/undo list: the checkpoint stack, newest first."""
    turns = harness.checkpoints.turns()
    if not turns:
        return "No file changes since the last /keep."
    lines = ["File checkpoints since the last /keep, newest first "
             "(/undo <n> goes back to before #n; /changes shows the diffs):"]
    for t in turns:
        what = f"turn {t['turn']}" + (f", {t['step']}" if t.get("step") else "")
        note = "  (ran commands: their changes are not tracked)" if t.get("ran_commands") else ""
        lines.append(f"  #{t['id']}  {what} · {t['label'] or '(no message)'}{note}")
        for f in t["files"]:
            name = f"{f['from']} → {f['rel']}" if f.get("from") else f["rel"]
            counts = f"  +{f['added']} −{f['removed']}" if f["added"] or f["removed"] else ""
            lost = "  (can't be restored)" if not f["restorable"] else ""
            lines.append(f"       {f['op']} {name}{counts}{lost}")
    return "\n".join(lines)


def _undo(harness: Harness, arg: str) -> CommandResult:
    """/undo [force] [n] | /undo list"""
    words = arg.lower().split()
    if words[:1] == ["list"]:
        return CommandResult(handled=True, output=_changes_listing(harness))
    if words[:1] == ["file"]:
        return _undo_file(harness, arg.split(None, 1)[1] if len(words) > 1 else "")
    force = "force" in words
    rest = [w.lstrip("#") for w in words if w != "force"]
    checkpoint = None
    if rest:
        if len(rest) > 1 or not rest[0].isdigit():
            return CommandResult(handled=True, output="Usage: /undo [force] [n] | /undo list")
        checkpoint = int(rest[0])
    store = harness.checkpoints
    plan = store.preview(checkpoint)
    if not plan["ids"]:
        return CommandResult(handled=True, output=(
            f"No checkpoint #{checkpoint} — /undo list shows them." if checkpoint is not None
            else "Nothing to undo — no file changes since the last /keep."))
    if not plan["restore"] and not (force and plan["conflicts"]):
        return CommandResult(handled=True, output="Nothing can be undone:\n"
                             + checkpoints_mod.describe(plan, force))
    turns = {t["id"]: t for t in store.turns()}
    ids = plan["ids"]
    first = turns[ids[-1]]
    what = (f"checkpoint #{ids[0]} (turn {first['turn']} · {first['label'] or 'no message'})"
            if len(ids) == 1 else f"{len(ids)} checkpoints (#{ids[-1]}–#{ids[0]})")
    text = checkpoints_mod.describe(plan, force)
    if (progress := harness.plan_progress_undone(ids, partial=bool(plan["conflicts"]) and not force)):
        text += "\n" + progress
    return CommandResult(handled=True,
                         confirm_prompt=f"Undo {what}?\n" + text,
                         confirm_action=lambda: harness.undo_files(checkpoint, force))


def _undo_file(harness: Harness, arg: str) -> CommandResult:
    """/undo file [force] <path>: one file back as it was at the last /keep."""
    parts = arg.split(None, 1)
    force = bool(parts) and parts[0].lower() == "force"
    rel = ((parts[1] if len(parts) > 1 else "") if force else arg).strip()
    if not rel:
        return CommandResult(handled=True, output="Usage: /undo file [force] <path>")
    store = harness.checkpoints
    keys = ({r["path"] for r in store.cumulative()}
            | {f["path"] for t in store.turns() for f in t["files"]})
    # A link is tracked as itself (delete/move) or as its target (the edit tools).
    found = (store.resolve(rel, tool) for tool in ("write_file", "delete_file"))
    path = next((str(p) for p in found if p is not None and str(p) in keys), None)
    if path is None:
        return CommandResult(handled=True, output=f"{rel} has no changes since the last /keep.")
    return CommandResult(handled=True,
                         confirm_prompt=(f"Put {rel} back as it was at the last /keep"
                                         + (", overwriting your own changes to it?" if force else "?")),
                         confirm_action=lambda: harness.revert_file(path, force))


def _set(harness: Harness, pref: str, raw) -> str:
    """Read raw with the setting's parser from settings.SETTINGS and, when it
    is valid, set it on harness and save it.  "" when set, else
    "ERROR: <why>" (the same check as its command-line flag and saved pref)."""
    value, err = settings_mod.parse(pref, raw)
    if value is None:
        return f"ERROR: {err}"
    settings_mod.store(harness, pref, value)
    return ""


def _set_result(harness: Harness, pref: str, raw) -> CommandResult | None:
    """_set as a command's answer: None when set, else the error to show."""
    err = _set(harness, pref, raw)
    return CommandResult(handled=True, output=err) if err else None


def _plan_stories_setting(harness: Harness, words: list[str]) -> str:
    """/plan stories approve each|auto · /plan stories cap N"""
    from .story_runner import STORIES_CAP_RANGE
    lo, hi = STORIES_CAP_RANGE
    if words[0] == "approve" and len(words) == 2 and not _set(harness, "stories_approve", words[1]):
        harness.emit_status()
        return ("Stories: you approve every phase's stories before they run."
                if harness.stories_approve == "each"
                else "Stories: each phase's stories run without asking (changes to later phases "
                     "still ask).")
    if words[0] == "cap" and len(words) == 2 and not _set(harness, "stories_cap", words[1]):
        harness.emit_status()
        return f"Stories: at most {harness.stories_cap} turns per story before it counts as stuck."
    return (f"ERROR: usage: /plan stories approve each|auto · /plan stories cap N ({lo}-{hi}) "
            f"— now approve {harness.stories_approve}, cap {harness.stories_cap}")


def _plan_questions_setting(harness: Harness, words: list[str]) -> str:
    """/plan questions [on|off]"""
    if words and (len(words) > 1 or _set(harness, "plan_questions", words[0])):
        return "ERROR: usage: /plan questions [on|off]"
    if words:
        harness.emit_status()
    if harness.plan_questions:
        return ("Plan questions: on — a first create_plan made before any question to you is "
                "refused once, so the planner asks about the decisions first.")
    return "Plan questions: off — the planner may plan without asking."


def _show_stories(harness: Harness, words: list[str]) -> str:
    """/plan show stories [N]: a phase's stories (the current phase by default)."""
    plan = harness.plan
    if plan is None or not plan.stories:
        return "No stories plan."
    if words and not words[0].isdigit():
        return "ERROR: usage: /plan show stories [phase number]"
    idx = plan.current_index()
    n = int(words[0]) if words else (idx + 1 if idx is not None else len(plan.steps))
    sset = plan.story_sets.get(n)
    if sset is None:
        return f"Phase {n} has no stories yet: they are written when it starts."
    return sset.to_markdown()


def _loop_guard(harness: Harness, arg: str) -> CommandResult:
    """/loop-guard [n|off|on] · /loop-guard resets <n>"""
    def _state() -> str:
        n, r = harness.loop_guard, harness.loop_resets
        if not n:
            return "loop guard: off (a repeating model runs until the iteration cap)"
        then = (f"up to {r} reset{'s' if r != 1 else ''} per turn, then the turn stops" if r
                else "no reset: the first loop stops the turn")
        return (f"loop guard: the same call {n} times with nothing changed, one error "
                f"{n} times (a failing command's too), or {n + 1} edits to one definition "
                f"with its check still failing (a warning at {n}), is a loop · {then}")
    words = arg.lower().split()
    if not words:
        return CommandResult(handled=True, output=_state())
    if words[0] == "resets":
        if len(words) != 2:
            return CommandResult(handled=True, output="ERROR: usage: /loop-guard resets <n>")
        if (bad := _set_result(harness, "loop_resets", words[1])):
            return bad
    else:
        if len(words) > 1:
            return CommandResult(handled=True, output="ERROR: usage: /loop-guard [n|off|on] "
                                                      "or /loop-guard resets <n>")
        n = (harness.loop_guard or loop_guard_mod.THRESHOLD) if words[0] == "on" else words[0]
        if (bad := _set_result(harness, "loop_guard", n)):
            return bad
    harness.emit_status()
    return CommandResult(handled=True, output=_state())


def _think_budget(harness: Harness, arg: str) -> CommandResult:
    """/think-budget [n|off] · /think-budget repeat [on|off] · /think-budget reply-repeat [on|off]"""
    def _state() -> str:
        n = harness.think_budget
        cap = (f"a reply's reasoning is stopped after {n:,} tokens" if n
               else "no reasoning budget (only /max-output-tokens caps a reply)")
        rep = ("reasoning that repeats itself is stopped" if harness.think_repeat
               else "repeating reasoning is not stopped")
        reply = ("reply text that repeats itself is stopped" if harness.reply_repeat
                 else "repeating reply text is not stopped")
        return (f"reasoning watch: {cap} · {rep} · {reply}; the model is then asked to act "
                f"(at most {think_watch_mod.STOPS_PER_TURN} in a row without a tool call, "
                "streaming replies only)")
    words = arg.lower().split()
    if not words:
        return CommandResult(handled=True, output=_state())
    if words[0] == "repeat":
        if len(words) == 1:
            return CommandResult(handled=True, output=_state())
        if len(words) > 2 or _set(harness, "think_repeat", words[1]):
            return CommandResult(handled=True, output="ERROR: usage: /think-budget repeat [on|off]")
    elif words[0] == "reply-repeat":
        if len(words) == 1:
            return CommandResult(handled=True, output=_state())
        if len(words) > 2 or _set(harness, "reply_repeat", words[1]):
            return CommandResult(handled=True,
                                 output="ERROR: usage: /think-budget reply-repeat [on|off]")
    else:
        if len(words) > 1:
            return CommandResult(handled=True, output="ERROR: usage: /think-budget [n|off], "
                                                      "/think-budget repeat [on|off] or "
                                                      "/think-budget reply-repeat [on|off]")
        n = ((harness.think_budget or think_watch_mod.DEFAULT_BUDGET) if words[0] == "on"
             else words[0])
        if (bad := _set_result(harness, "think_budget", n)):
            return bad
    harness.emit_status()
    return CommandResult(handled=True, output=_state())


def _progress_note(harness: Harness, arg: str) -> CommandResult:
    """/progress-note [on|off]"""
    def _state() -> str:
        if not harness.progress_note:
            return "progress note: off"
        return ("progress note: on — after many tool calls in a row with no change, question "
                "or plan (12-25 by role), the model is asked to act; twice per turn at most")
    words = arg.lower().split()
    if not words:
        return CommandResult(handled=True, output=_state())
    if len(words) > 1 or _set(harness, "progress_note", words[0]):
        return CommandResult(handled=True, output="ERROR: usage: /progress-note [on|off]")
    harness.emit_status()
    return CommandResult(handled=True, output=_state())


def _image_prep(harness: Harness, arg: str) -> CommandResult:
    """/image-prep [on|off]"""
    def _state() -> str:
        if not harness.image_prep:
            return ("image prep: off — images are stored and sent exactly as they are "
                    "(full size, as rotated in the file, WebP as WebP)")
        return ("image prep: on — images are scaled to 1568 px on the longer edge, turned "
                "upright and WebP becomes PNG before they are stored (the web UI does it in "
                "the browser; /attach, --attach and view_image need Pillow for it)")
    words = arg.lower().split()
    if not words:
        return CommandResult(handled=True, output=_state())
    if len(words) > 1 or _set(harness, "image_prep", words[0]):
        return CommandResult(handled=True, output="ERROR: usage: /image-prep [on|off]")
    harness.emit_status()
    return CommandResult(handled=True, output=_state())


def _uptime(started: float | None) -> str:
    """How long a background command has run: 45s, 12m, 3h05m."""
    if started is None:
        return "?"
    secs = max(0, int(datetime.now().timestamp() - started))
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m"
    return f"{secs // 3600}h{secs % 3600 // 60:02d}m"


def _bg(harness: Harness, arg: str) -> CommandResult:
    """/bg: the run_command background=true commands still running; /bg stop."""
    store = harness._run_store          # never created here: no store, nothing running
    rows = store.background_view() if store is not None else []
    words = arg.split()
    if not words or words == ["list"]:
        if not rows:
            note = ("" if harness.run_mode == "new"
                    else " (background commands need /run-mode new)")
            return CommandResult(handled=True, output="No background commands running" + note + ".")
        lines = [f"Background commands running ({len(rows)}):"]
        width = max(len(r["command"]) for r in rows)
        for r in rows:
            lines.append(f"  {r['id']:<4} {_uptime(r['started']):>6}  "
                         f"{r['command']:<{width}}  {r['log']}")
        lines.append("Stop one with /bg stop <id>, or all with /bg stop all.")
        return CommandResult(handled=True, output="\n".join(lines))
    if words[0] != "stop" or len(words) != 2:
        return CommandResult(handled=True, output="Usage: /bg [list] | /bg stop <id>|all")
    if not rows:
        return CommandResult(handled=True, output="No background commands running.")
    if words[1] == "all":
        store.stop_all()
        harness.emit_status()
        ids = ", ".join(r["id"] for r in rows)
        return CommandResult(handled=True, output=f"Stopped {len(rows)} background "
                             f"command{'s' if len(rows) != 1 else ''}: {ids}.")
    log = store.resolve(words[1])
    if log is None or not store.stop(log):
        running = ", ".join(r["id"] for r in rows)
        return CommandResult(handled=True, output=f"{words[1]} is not a running background "
                             f"command (running: {running}).")
    harness.emit_status()
    return CommandResult(handled=True, output=f"Stopped {log.stem}.")


def _setup_export(harness: Harness, arg: str) -> CommandResult:
    """/setup-export [filename]: the Setup panel's report, every setting and the
    session's network activity, as Markdown in .momo/ (else ~/.momo-harness/)."""
    name = Path(arg.strip()).name if arg.strip() else f"setup-{datetime.now():%Y%m%d-%H%M%S}.md"
    folder = momo_dir.ensure(harness.workdir)
    if isinstance(folder, str):                 # no usable .momo/ (read-only tree)
        from .paths import momo_home
        folder = momo_home()
    out = folder / name
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(harness.setup_report(), encoding="utf-8")
    except OSError as e:
        return CommandResult(handled=True, output=f"ERROR: {e}")
    n = harness.activity_log().total
    return CommandResult(handled=True, output=f"Setup report ({n:,} network request"
                         f"{'s' if n != 1 else ''}) written to: {out}")


def _undo_max(harness: Harness, arg: str) -> CommandResult:
    """/undo-max [n|off]"""
    def _state() -> str:
        n, used = harness.undo_max, harness.checkpoints.count()
        cap = f"{n} turns" if n else "no cap (back to the last /keep)"
        return f"undo history: {cap} · {used} checkpoint{'s' if used != 1 else ''} in use"
    if not arg:
        return CommandResult(handled=True, output=_state())
    n, err = settings_mod.parse("undo_max", arg)
    if n is None:
        return CommandResult(handled=True, output=f"ERROR: {err}")

    def _apply() -> str:
        dropped = harness.set_undo_max(n)
        settings_mod.store(harness, "undo_max", n)
        return _state() + (f" — dropped the {dropped} oldest" if dropped else "")
    drop = harness.checkpoints.would_drop(n)
    if drop:
        return CommandResult(handled=True, confirm_prompt=(
            f"Keeping {n} turn{'s' if n != 1 else ''} drops the {drop} oldest checkpoint"
            f"{'s' if drop != 1 else ''} now: their changes can't be undone any more. Continue?"),
            confirm_action=_apply)
    return CommandResult(handled=True, output=_apply())


_ON = ("on", "true", "1", "yes")
_OFF = ("off", "false", "0", "no")
# View toggles the frontend applies itself: command -> CommandResult field.
_VIEW_TOGGLES = {"/tool-output": "tool_output", "/think-output": "think_output",
                 "/markdown": "md_render", "/diff": "diff_output"}


def _on_off(arg: str) -> bool | None:
    """True / False for an on/off word, None for anything else."""
    a = arg.strip().lower()
    return True if a in _ON else False if a in _OFF else None


def _ago(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s}s ago" if s < 60 else f"{s // 60}m ago"


def _net_cache_listing() -> str:
    pages, stats = net_mod.cache_snapshot(), net_mod.cache_stats()
    cap = net_mod.format_size(stats["max_bytes"])
    if not pages:
        return (f"Page cache: empty. fetch_url and web_search keep the last {stats['max']} pages "
                f"(up to {cap}), so find=, offset=, json_path= and links= reuse the download "
                f"instead of fetching again.")
    head = (f"Page cache: {len(pages)} of {stats['max']} pages, "
            f"{net_mod.format_size(stats['bytes'])} of {cap}"
            f" — when full, the page at the bottom goes first")
    now = datetime.now().timestamp()
    width = min(60, max(len(net_mod.safe_line(p["url"].split("://", 1)[-1], 60)) for p in pages))
    rows = []
    for i, p in enumerate(pages, 1):
        url = net_mod.safe_line(p["url"].split("://", 1)[-1], 60)
        hits = f"{p['hits']} hit{'s' * (p['hits'] != 1)}"
        tags = "  ".join([p["via"]] + ["local"] * bool(p["local"]))
        rows.append(f"{i:>2}. {url:<{width}}  {p['kind']:<8} "
                    f"{net_mod.format_size(p['bytes']):>8}  {_ago(now - p['fetched']):>7}  "
                    f"{hits:<7} {tags}")
    return "\n".join([head, *rows,
                      "/net-cache drop <n> removes one · /net-cache clear empties it"])


def _net_cache_command(harness, arg: str) -> CommandResult:
    """/net-cache [clear | drop <n>]: what fetch_url's page cache holds."""
    parts = arg.split()
    if not parts:
        return CommandResult(handled=True, output=_net_cache_listing())
    if parts == ["clear"]:
        n = net_mod.clear_cache()
        harness.emit_status()
        return CommandResult(handled=True,
                             output=f"Page cache: cleared {n} page{'s' * (n != 1)}.")
    if len(parts) == 2 and parts[0] in ("drop", "rm", "remove"):
        try:
            url = net_mod.cache_drop(int(parts[1]))
        except ValueError:
            url = None
        if url is None:
            n = net_mod.cache_stats()["entries"]
            return _bad_choice(parts[1], f"a page number from 1 to {n} (see /net-cache)"
                               if n else "a page number, but the cache is empty")
        harness.emit_status()
        return CommandResult(handled=True,
                             output=f"Page cache: dropped {net_mod.safe_line(url, 300)}.")
    return _bad_choice(arg, "nothing, 'clear' or 'drop <n>'")


def _bad_choice(arg: str, choices: str = "'on' or 'off'") -> CommandResult:
    return CommandResult(handled=True, output=f"ERROR: expected {choices}"
                                              + (f", got: {arg}" if arg else ""))


def _toggle(harness, attr: str, arg: str, label: str,
            on_note: str = "", off_note: str = "") -> CommandResult:
    """/tools, /run-confirm, /net-confirm: show or set a boolean setting."""
    if not arg:
        return CommandResult(handled=True,
                             output=f"{label}: {'on' if getattr(harness, attr) else 'off'}")
    on = _on_off(arg)
    if on is None:
        return _bad_choice(arg)
    setattr(harness, attr, on)
    harness.emit_status()
    return CommandResult(handled=True,
                         output=f"{label}: {'on' if on else 'off'}{on_note if on else off_note}")


def _think(harness, arg: str) -> CommandResult:
    """/think [off|on|<effort>]: show or set the thinking level."""
    if harness.refresh_backend():      # the server may have changed since startup
        harness.emit_status()
    caps, model = harness.client.thinking_caps(), harness.client.model
    choices = harness.think_choices()
    offers = (f"the server doesn't say what {model} takes; on/off is sent" if not caps.known
              else f"{model} takes: {', '.join(choices)}" if choices
              else f"{model} doesn't take a thinking setting")
    if not arg:
        note = harness.think_note()
        return CommandResult(handled=True, output=f"Thinking: {harness.think_level} ({offers})"
                                                  + (f"\n{note}" if note else ""))
    if (bad := _set_result(harness, "think", arg)):
        return bad
    harness.emit_status()
    note = harness.think_note()
    return CommandResult(handled=True, output=note or f"Thinking: {harness.think_level}")


def _tool_listing(harness) -> str:
    """/tools list: the current role's tools, grouped, ✓ on / ✗ off."""
    lines = [f"Tool calls: {'on' if harness.tools_enabled else 'off'} — "
             f"tools in {harness.mode} mode (/tools <name> on|off):"]
    if harness.tools_discover != "off":
        lines.append(f"  Load on demand: {harness.tools_discover} — · on demand tools are listed "
                     "in the prompt and load with find_tools (/tools discover)")
    group = None
    for c in harness.tool_choices():
        if c["group"] != group:
            group = c["group"]
            lines.append(f"  {group}")
        mark = "✓" if c["enabled"] else "✗"
        note = f"  ({'locked: ' if c['locked'] else ''}{c['note']})" if c["note"] else ""
        state = f"  · {c['state']}" if c.get("state", "core") != "core" else ""
        lines.append(f"    {mark} {c['name']}{state}{note}")
    report = harness.custom_tools
    for file, why in report.errors:
        lines.append(f"  custom tool {file} not loaded: {why}")
    if report.errors:
        lines.append(f"  (fix it in {report.folder}, then /tools reload; /tools errors shows tracebacks)")
    ws = harness.workspace_tools
    waiting = [t for t in ws.tools if t.status != "loaded"]
    if waiting or ws.notes:
        lines.append("  workspace (.momo/tools/), not offered:")
        lines += [f"    · {n}" for n in ws.notes]
        lines += [f"    ✗ {t.name}  ({workspace_mod.status_hint(t)})" for t in waiting]
    return "\n".join(lines)


_CATEGORY_ARGS = (*workspace_mod.CATEGORIES, "auto")


def _workspace_tools_command(harness, parts: list[str]) -> CommandResult | None:
    """/tools approve|deny|roles|category|enable|disable|check|init|venv —
    the workspace's tools (.momo/tools/, tools/workspace.py).  None: not one."""
    sub, rest = parts[0], parts[1:]
    wd = harness.workdir
    out = lambda text: CommandResult(handled=True, output=text)
    if sub in ("approve", "deny") and rest:
        if sub == "approve" and rest != ["all"]:
            # Show what is being approved: it will run on this machine.
            report = harness.workspace_tools
            shown = [workspace_mod.describe(t, report) for t in workspace_mod.discover(wd)
                     if t.name in rest]
            note = workspace_mod.decide(wd, rest, True)
            return out("\n".join(shown + [note, harness.reload_workspace_tools()]).strip())
        note = workspace_mod.decide(wd, rest, sub == "approve")
        return out("\n".join(n for n in (note, harness.reload_workspace_tools()) if n))
    if sub == "roles" and len(rest) == 2:
        name, value = rest
        if value == "auto":
            roles = None
        else:
            roles = sorted({r.strip() for r in value.split(",") if r.strip()})
            bad = [r for r in roles if r not in tools_mod.ROLES]
            if bad or not roles:
                return out(f"ERROR: roles are {', '.join(tools_mod.ROLES)} (comma-separated), or auto")
        err = workspace_mod.set_override(wd, name, "roles", roles)
        return out(err or f"{name}: roles {'from its category' if roles is None else ', '.join(roles)} "
                   f"(saved in .momo/tools.json)\n" + harness.reload_workspace_tools())
    if sub == "category" and len(rest) == 2:
        name, value = rest
        if value not in _CATEGORY_ARGS:
            return out(f"ERROR: category is one of {', '.join(_CATEGORY_ARGS)}")
        err = workspace_mod.set_override(wd, name, "category", None if value == "auto" else value)
        return out(err or f"{name}: category {'as declared' if value == 'auto' else value} "
                   f"(saved in .momo/tools.json)\n" + harness.reload_workspace_tools())
    if sub in ("enable", "disable") and len(rest) == 1:
        err = workspace_mod.set_override(wd, rest[0], "enabled", None if sub == "enable" else False)
        return out(err or f"{rest[0]}: {sub}d for this workspace (saved in .momo/tools.json)\n"
                   + harness.reload_workspace_tools())
    if sub == "workspace" and not rest:
        harness.reload_workspace_tools()          # files written since the last look
        return out(workspace_mod.listing(harness.workspace_tools))
    if sub == "check" and len(rest) <= 1:
        return out(workspace_mod.check(wd, rest[0] if rest else None))
    if sub == "init" and rest in ([], ["--force"]):
        return out(workspace_mod.init(wd, force=bool(rest)))
    if sub == "venv" and rest in ([], ["update"]):
        update = bool(rest)
        what = ("install requirements.txt into .momo/tools/.venv again" if update else
                "create .momo/tools/.venv and install .momo/tools/requirements.txt into it")
        return CommandResult(
            handled=True,
            confirm_prompt=(f"{what[0].upper() + what[1:]}? Installing packages runs their setup "
                            f"code, and the workspace tools then run with this virtualenv (approve "
                            f"them again)."),
            confirm_action=lambda: harness.start_workspace_venv(update))
    return None


def _custom_tool_errors(harness) -> str:
    """/tools errors: why custom tool files did not load, with tracebacks."""
    report = harness.custom_tools
    lines = []
    if not report.errors:
        where = report.folder if report.folder.is_dir() else f"{report.folder} (no such folder)"
        lines.append(f"Custom tools: {len(report.loaded)} loaded, no errors — folder {where}")
    for file, why in report.errors:
        lines.append(f"{file}: {why}")
        if file in report.details:
            lines.append(report.details[file].rstrip())
    broken = [t for t in harness.workspace_tools.tools if t.status == "error"]
    lines += [f"workspace {t.path.name}: {t.reason}" for t in broken]
    lines += [f"workspace: {n}" for n in harness.workspace_tools.notes]
    return "\n".join(lines)


def _prompt_listing(harness) -> str:
    """/system-prompt list: the prompt's parts and their estimated size."""
    v = harness.system_prompt_view()
    w = max(len(s["label"]) for s in v["sections"] + [v["schemas"]])
    lines = [f"System prompt for {v['mode']} mode: ~{v['total_tokens']:,} tokens"]
    lines += [f"  {s['label'].ljust(w)}  ~{s['tokens']:,}" for s in v["sections"]]
    lines.append(f"  {v['schemas']['label'].ljust(w)}  ~{v['schemas']['tokens']:,}")
    return "\n".join(lines)


def _tool_details(harness, name: str) -> str | None:
    """/tools <name>: what one tool does, its parameters, and whether it is on."""
    c = next((c for c in harness.tool_choices() if c["name"] == name), None)
    if c is None:
        return None
    state = f"{'on' if c['enabled'] else 'off'} in {harness.mode} mode"
    if c.get("state", "core") != "core":
        state += f", {c['state']}"
    note = f" ({'locked: ' if c['locked'] else ''}{c['note']})" if c["note"] else ""
    lines = [f"{c['name']} — {c['group']} — {state}{note}", "", c["desc"]]
    if c["params"]:
        lines += ["", "Parameters (* = required):"]
        lines += [f"  {'*' if req else ' '} {p}: {d}" for p, d, req in c["params"]]
    return "\n".join(lines)


def _discover_command(harness, parts: list[str]) -> CommandResult:
    """/tools discover [off|extensions|all], /tools load <name>...,
    /tools unload <name>...|all."""
    sub, names = parts[0], parts[1:]
    if sub == "discover":
        if not names:
            return CommandResult(handled=True, output=harness.discover_summary())
        mode = names[0].lower()
        if (on := _on_off(mode)) is not None:      # on: extension tools only
            mode = "extensions" if on else "off"
        mode, err = settings_mod.parse("tools_discover", mode)
        if mode is None or len(names) > 1:
            return _bad_choice(" ".join(names), "'off', 'extensions' or 'all'")
        return CommandResult(handled=True, output=harness.set_tools_discover(mode))
    if harness.tools_discover == "off":
        return CommandResult(handled=True, output=(
            "ERROR: loading tools on demand is off (/tools discover extensions|all); every "
            "tool is already declared"))
    if not names:
        return CommandResult(handled=True, output=f"Usage: /tools {sub} <name>...")
    if sub == "load":
        catalog = {t["function"]["name"] for t in harness._tool_catalog()}
        unknown = [n for n in names if n not in catalog]
        new = harness.load_tools([n for n in names if n in catalog], "/tools load")
        lines = [f"Loaded: {', '.join(new)}" if new else "Nothing new loaded"]
        if unknown:
            lines.append(f"Not loadable in {harness.mode} mode: {', '.join(unknown)} "
                         f"(on demand: {', '.join(sorted(catalog)) or 'none'})")
    else:
        gone = harness.unload_tools(sorted(harness.loaded_tools) if names == ["all"] else names)
        lines = [f"Unloaded: {', '.join(gone)} — the next request re-sends the tool list, "
                 "so the server re-reads the prompt once" if gone else "None of those is loaded"]
    harness.emit_status()
    if len(harness.messages) > 1:
        harness._autosave()
    return CommandResult(handled=True, output="\n".join(lines))


def _index_filter(harness, arg: str) -> CommandResult:
    """/index-filter [add|remove <pattern> | edit | reset]."""
    sub, _, rest = arg.partition(" ")
    sub, rest = sub.lower(), rest.strip()
    text, path = harness.index_filter()
    if not sub:
        n = len(ignore_rules.Rules.parse(text))
        return CommandResult(handled=True, output=(
            f"Code index filter: {path} ({n} rules — gitignore syntax, the last matching line "
            f"wins, `!` re-includes)\n\n{text.rstrip()}\n\n"
            f"Change it with /index-filter add|remove <pattern>, /index-filter edit, or "
            f"/index-filter reset to re-seed it from .gitignore."))
    if sub == "add":
        if not rest:
            return CommandResult(handled=True, output="ERROR: usage: /index-filter add <pattern>")
        if ignore_rules.parse_line(rest) is None:
            return CommandResult(handled=True, output=f"ERROR: not a filter pattern: {rest}")
        return CommandResult(handled=True, output=harness.set_index_filter(
            text.rstrip("\n") + "\n" + rest + "\n"))
    if sub == "remove":
        lines = text.splitlines()
        hit = next((i for i, ln in enumerate(lines) if ln.strip() == rest), None)
        if hit is None:
            return CommandResult(handled=True, output=(
                f"ERROR: no filter line {rest!r} — /index-filter lists them"))
        del lines[hit]
        return CommandResult(handled=True, output=harness.set_index_filter("\n".join(lines) + "\n"))
    if sub == "reset":
        return CommandResult(handled=True, output=harness.reset_index_filter())
    if sub == "edit":
        return CommandResult(handled=True, edit_index_filter=path)
    return CommandResult(handled=True, output=(
        f"ERROR: expected add, remove, edit or reset, got: {sub}"))


def _format_context(harness) -> str:
    """/context: usage against the limit, then tokens per category with a bar."""
    b = harness.context_breakdown()
    limit = b["limit"]
    head = f"Context: ~{b['used']:,} / {limit:,} tokens ({b['pct']}%)"
    if harness.context_pct is not None:
        head += f" | limit is {harness.context_pct}% of model max"
    if b["model_max"]:
        head += f" | model max {b['model_max']:,}"
    if b["measured"] is not None:
        head += f" | last measured {b['measured']:,}"
    lines = [head]
    width = 20
    for c in b["categories"]:
        if c["key"] == "generating" and not b["streaming"]:
            continue
        if not c["sent"]:
            lines.append(f"  {c['label']:<14}{c['tokens']:>8,}     —  (kept in transcript, not sent to the model)")
            continue
        frac = c["tokens"] / limit if limit else 0
        fill = min(width, round(frac * width))
        lines.append(f"  {c['label']:<14}{c['tokens']:>8,}  {frac * 100:>3.0f}%  "
                     + "█" * fill + "░" * (width - fill))
    lines.append(f"  (per-category figures are estimates, ~4 chars per token; total ~{b['estimated']:,})")
    return "\n".join(lines)

def _attach_line(a: dict) -> str:
    if a.get("ref"):
        return f"  🖼 {a['name']} ({a['width']}×{a['height']})"
    return f"  📎 {a['name']} ({len(a.get('text') or ''):,} chars)"


def _attach(harness: Harness, arg: str) -> str:
    """/attach: queue a file (text, PDF or image) for the next message, list the
    queue, or clear it."""
    queued = harness.pending_attachments
    if not arg:
        if not queued:
            return "No files queued. /attach <path> adds one to your next message."
        return "Queued for your next message:\n" + "\n".join(_attach_line(a) for a in queued)
    if arg.lower() == "clear":
        n = len(queued)
        harness.pending_attachments = []
        harness.emit_status()
        return f"Cleared {n} queued file{'s' if n != 1 else ''}."
    raw = arg.strip().strip("`'\"")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = harness.workdir / path
    try:
        if path.stat().st_size > attach_mod.MAX_UPLOAD_BYTES:
            return f"ERROR: {raw} is too large (max {attach_mod.MAX_UPLOAD_BYTES // 1_000_000} MB)"
        ext = attach_mod.extract(path.name, path.read_bytes(), harness.image_prep)
    except FileNotFoundError:
        return f"ERROR: file not found: {raw}"
    except IsADirectoryError:
        return f"ERROR: {raw} is a directory"
    except OSError as e:
        return f"ERROR: {e}"
    except attach_mod.AttachmentError as e:
        return f"ERROR: {e}"
    att = ext.attachment()
    harness.pending_attachments.append(att)
    harness.emit_status()
    note = ""
    if ext.kind == "image" and harness._vision() is False:
        note = f"\n{harness.model} can't read images: it will get only the file name."
    return (f"Queued for your next message:\n{_attach_line(att)}"
            + (f"\n  ({len(queued)} files queued)" if len(queued) > 1 else "") + note)


def handle(line: str, harness: Harness) -> CommandResult:
    """Parse and execute a /command. Returns CommandResult."""
    parts = line.strip().split(None, 1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("/exit", "/quit"):
        harness._autosave()
        harness.logger.close()
        return CommandResult(handled=True, exit_app=True)

    if cmd == "/help":
        return CommandResult(handled=True, output=_HELP)

    if cmd == "/model":
        if not arg:
            models = harness.client.list_models()
            if not models:
                return CommandResult(handled=True,
                                     output=f"No models found — is {harness.client.provider_name} reachable at {harness.client.host}?")
            current = harness.client.model
            lines = [f"  {'*' if m == current else ' '} {m}" for m in models]
            return CommandResult(handled=True, output="Models:\n" + "\n".join(lines))
        if not harness.client.can_switch_model:
            return CommandResult(handled=True, output=(
                f"{harness.client.provider_name} serves one model per server and cannot switch "
                f"models at runtime (currently: {harness.client.model}). "
                f"Restart the server with the model you want."))
        harness.set_model(arg)
        return CommandResult(handled=True, output=f"Model set to: {arg} (ctx: {harness.context_limit})")

    if cmd == "/host":
        if not arg:
            return CommandResult(handled=True,
                                 output=f"{harness.client.provider_name} host: {harness.client.host}")
        try:
            harness.client.set_host(arg)
        except ValueError as e:      # the old host stays in use
            return CommandResult(handled=True, output=f"ERROR: {e}")
        # A new host may be a different server serving a different model and context
        # window — adopt the server's loaded model (fixed-model backends) and re-read
        # its context size so the display matches reality.
        harness.refresh_backend()
        harness.emit_status()
        if not harness.backend_reachable:
            return CommandResult(handled=True, output=f"Host set to: {arg} (not reachable)")
        return CommandResult(handled=True, output=f"Host set to: {arg}\n{harness.context_note()}")

    if cmd == "/token":
        if not arg:
            token = harness.client.auth_token
            if token:
                return CommandResult(handled=True, output=f"Auth token: {mask_token(token)}")
            return CommandResult(handled=True, output="Auth token: not set")
        harness.client.set_auth_token(arg)
        return CommandResult(handled=True, output=f"Auth token set: {mask_token(arg)}")

    if cmd == "/clear-token":
        harness.client.set_auth_token(None)
        return CommandResult(handled=True, output="Auth token cleared")

    if cmd == "/code":
        harness.set_mode("coding")
        return CommandResult(handled=True, output="Switched to coding mode")

    if cmd == "/design":
        harness.set_mode("design")
        return CommandResult(handled=True, output="Switched to design mode")

    if cmd == "/plan":
        sub = arg.lower()
        words = sub.split()
        if words[:1] == ["questions"]:
            return CommandResult(handled=True, output=_plan_questions_setting(harness, words[1:]))
        if words[:1] == ["stories"] and len(words) > 1:
            return CommandResult(handled=True, output=_plan_stories_setting(harness, words[1:]))
        if words[:2] == ["show", "stories"]:
            return CommandResult(handled=True, output=_show_stories(harness, words[2:]))
        if sub in ("tdd", "normal", "stories"):
            err = harness.set_plan_kind(sub)
            if err:
                return CommandResult(handled=True, output=f"ERROR: {err}")
            harness.set_mode("plan")
            what = ("test-driven: the plan lists each step's expected outcomes, the tests are "
                    "written first (skipped), and every step must pass them before the next"
                    if sub == "tdd" else
                    "stories: the plan's steps are phases; when a phase starts, its stories are "
                    "written against the code as it is then and run one at a time, each checked "
                    f"by the harness (stories approve: {harness.stories_approve}, cap: "
                    f"{harness.stories_cap} turns per story)"
                    if sub == "stories" else "normal")
            note = ""
            if harness.plan is not None and harness.plan.kind != sub:
                note = (f" The current draft stays {harness.plan.kind} until the plan is "
                        "submitted again.")
            return CommandResult(handled=True, output=f"Plan type: {what}.{note}")
        if not sub:
            harness.set_mode("plan")
            state = ""
            if harness.plan is not None:
                state = f" — current plan: {harness.plan.title} ({harness._plan_progress()}); /plan show to view"
                if harness.plan_phase == "executing":
                    state += ", /plan resume to continue it in coding mode"
            kind = (" Plan type: TDD (/plan normal to switch)." if harness.plan_kind == "tdd"
                    else " Plan type: stories (/plan normal to switch)." if harness.plan_kind == "stories"
                    else " Plan type: normal (/plan tdd for test-driven, /plan stories for phases "
                         "broken into stories).")
            return CommandResult(handled=True, output=(
                "Switched to plan mode: describe a feature or bug; I'll investigate, ask "
                "questions, and propose a plan to approve before executing it" + state + "." + kind))
        if sub == "show":
            if harness.plan is None:
                return CommandResult(handled=True, output="No active plan.")
            return CommandResult(handled=True, output=harness.plan.to_markdown())
        if sub in ("run", "resume"):
            if harness.plan is None:
                return CommandResult(handled=True, output="No active plan. Use /plan and describe a feature or bug first.")
            if harness.plan_phase != "executing":
                err = harness.approve_plan()  # re-reads the plan file for hand edits
                if err:
                    return CommandResult(handled=True, output=f"ERROR: {err}")
            harness.set_mode("coding")   # an approved plan runs in coding mode
            return CommandResult(handled=True, run_plan=True)
        if sub == "cancel":
            return CommandResult(handled=True, output=harness.cancel_plan())
        return CommandResult(handled=True, output="Usage: /plan [tdd|normal|show|run|resume|cancel]")

    if cmd == "/chat":
        harness.set_mode("chat")
        return CommandResult(handled=True, output="Switched to chat mode")

    if cmd == "/momo":
        harness.set_mode("momo")
        return CommandResult(handled=True, output="Switched to momo mode")

    if cmd == "/new":
        return CommandResult(handled=True, output=harness.new_session(), replay_session=True)

    if cmd == "/retry":
        return CommandResult(handled=True, retry=True)

    if cmd == "/changes":
        return CommandResult(handled=True, changes_menu=True)

    if cmd == "/undo":
        return _undo(harness, arg)

    if cmd == "/keep":
        n, files = harness.checkpoints.count(), harness.checkpoints.files_changed()
        if not n:
            return CommandResult(handled=True, output="Nothing to keep — no file changes since "
                                                      "the last /keep.")
        return CommandResult(handled=True, confirm_prompt=(
            f"Keep all file changes ({files} file{'s' if files != 1 else ''} from {n} "
            f"checkpoint{'s' if n != 1 else ''})? /undo can't go back past this point."),
            confirm_action=harness.keep_files)

    if cmd == "/undo-max":
        return _undo_max(harness, arg)

    if cmd == "/clear":
        plan_note = harness.clear_conversation()
        plan_note = f"; {plan_note}" if plan_note else ""
        guides_note = harness.reload_guides()
        harness.refresh_status()
        return CommandResult(handled=True, output="Conversation cleared" + plan_note
                             + (f"\n{guides_note}" if guides_note else ""))

    if cmd in ("/workspace", "/workdir"):  # /workdir kept as a backward-compatible alias
        if not arg:
            return CommandResult(handled=True, output=f"Working directory: {harness.workdir}")
        p = Path(arg).expanduser().resolve()
        if not p.is_dir():
            def _create():
                try:
                    p.mkdir(parents=True, exist_ok=True)
                except OSError as e:
                    return f"ERROR: could not create directory: {e}"
                harness.workdir = p
                harness._mark_current()
                harness.set_mode(harness.mode)
                guides_note = harness.reload_guides()
                index_note = harness.restart_index()
                mcp_note = harness.mcp_reload()
                tools_note = harness.reload_workspace_tools()
                return (f"Created and set working directory: {p}"
                        + "".join(f"\n{n}" for n in (guides_note, index_note, mcp_note, tools_note) if n))
            return CommandResult(
                handled=True,
                confirm_prompt=f"Directory does not exist: {p}\nCreate it?",
                confirm_action=_create,
            )
        harness.workdir = p
        harness._mark_current()     # the next launch comes back here
        harness.set_mode(harness.mode)  # always refresh system prompt with new workdir
        guides_note = harness.reload_guides()
        index_note = harness.restart_index()
        mcp_note = harness.mcp_reload()     # the project's .mcp.json changes with it
        tools_note = harness.reload_workspace_tools()     # and its .momo/tools/
        return CommandResult(handled=True, output=f"Working directory set to: {p}"
                             + "".join(f"\n{n}" for n in (guides_note, index_note, mcp_note,
                                                         tools_note) if n))

    if cmd in _VIEW_TOGGLES:
        on = _on_off(arg)
        if on is None:
            return _bad_choice(arg)
        return CommandResult(handled=True, **{_VIEW_TOGGLES[cmd]: on})

    if cmd == "/diff-style":
        if arg.lower() in ("git", "compact"):
            return CommandResult(handled=True, diff_style=arg.lower())
        return CommandResult(handled=True, output=f"ERROR: expected 'git' or 'compact', got: {arg!r}" if arg else "ERROR: expected 'git' or 'compact'")

    if cmd == "/compact":
        return CommandResult(handled=True, run_compact=True)

    if cmd == "/fast-compact":
        return CommandResult(handled=True, run_compact=True, compact_summarise=False)

    if cmd == "/context":
        if not arg:
            return CommandResult(handled=True, output=_format_context(harness))
        if arg.endswith("%"):
            try:
                n = int(arg[:-1])
            except ValueError:
                return CommandResult(handled=True, output=f"ERROR: invalid percentage: {arg}")
            if not 1 <= n <= 100:
                return CommandResult(handled=True, output="ERROR: percentage must be 1–100")
            reported = harness.client.context_length()
            if not reported:
                return CommandResult(handled=True,
                                     output="ERROR: model did not report a context size — use /context <n> to set an absolute limit")
            harness.context_pct = n
            harness.context_fixed = False
            harness._sync_context_limit(emit=False)
            harness.emit_status()
            return CommandResult(handled=True,
                                 output=f"Context limit set to {n}% of {reported:,} max: {harness.context_limit:,} tokens")
        try:
            n = int(arg)
            if n < 256:
                return CommandResult(handled=True, output="ERROR: context limit must be >= 256")
            harness.context_pct = None
            harness.context_fixed = True
            harness.context_limit = n
            harness.emit_status()
            return CommandResult(handled=True, output=f"Context limit set to: {n}")
        except ValueError:
            return CommandResult(handled=True, output=f"ERROR: invalid number: {arg}")

    if cmd == "/tool-result":
        if not arg:
            cap = harness.max_tool_result
            return CommandResult(handled=True,
                                 output=f"Tool result cap: {cap} chars (0 = unlimited)")
        if (bad := _set_result(harness, "max_tool_result", arg)):
            return bad
        n = harness.max_tool_result
        harness.emit_status()
        label = f"{n} chars" if n > 0 else "unlimited"
        return CommandResult(handled=True, output=f"Tool result cap set to: {label}")

    if cmd == "/think":
        return _think(harness, arg)

    if cmd == "/think-history":
        labels = {"off": "off — the model never sees its earlier reasoning",
                  "turn": "turn — the model sees its reasoning since your last message",
                  "all": "all — the model sees its reasoning from every turn in history"}
        if not arg:
            return CommandResult(handled=True, output=f"Reasoning sent back: {labels[harness.think_history]}")
        if (bad := _set_result(harness, "think_history", arg)):
            return bad
        harness.emit_status()
        return CommandResult(handled=True,
                             output=f"Reasoning sent back: {labels[harness.think_history]}")

    if cmd == "/think-keep":
        labels = {"off": "off — earlier reasoning is sent back whole",
                  "lean": "lean — the plan steps and closing sentences, ~√ of the length (small models)",
                  "more": "more — twice lean's share",
                  "most": "most — four times lean's share (large models)"}
        if not arg:
            note = "" if harness.think_history != "off" else " (applies with /think-history turn|all)"
            return CommandResult(handled=True,
                                 output=f"Earlier reasoning kept: {labels[harness.think_keep]}{note}")
        if (bad := _set_result(harness, "think_keep", arg)):
            return bad
        harness.emit_status()
        return CommandResult(handled=True,
                             output=f"Earlier reasoning kept: {labels[harness.think_keep]}"
                             " — the next request re-reads the reasoning sent back once")

    if cmd == "/cavecat":
        labels = {"off": "off — the model writes as usual",
                  "on": "on — telegraphic plans and tool text, no narration between calls, "
                        "compact command output, short replies"}
        if not arg:
            return CommandResult(handled=True, output=f"Cavecat: {labels[harness.cavecat]}")
        if (bad := _set_result(harness, "cavecat", arg)):      # text/full/lite: earlier levels
            return bad
        harness.rebuild_system_prompt()
        harness.emit_status()
        return CommandResult(handled=True, output=f"Cavecat: {labels[harness.cavecat]}")

    if cmd == "/companion-idle-recap":
        def _state() -> str:
            state = "on" if harness.idle_recap else "off"
            return f"Idle recap: {state} (after {harness.idle_recap_secs}s idle)"
        if not arg:
            return CommandResult(handled=True, output=_state())
        if _set(harness, "idle_recap", arg) and _set(harness, "idle_recap_secs", arg):
            return CommandResult(handled=True,
                                 output=f"ERROR: expected 'on', 'off' or seconds, got: {arg}")
        harness.emit_status()
        return CommandResult(handled=True, output=_state())

    if cmd == "/guides":
        sub = arg.lower()
        if _on_off(sub) is not None:
            _set(harness, "guides", sub)
        elif sub and sub != "reload":
            return CommandResult(handled=True, output=f"ERROR: expected 'on', 'off' or 'reload', got: {arg}")
        if sub:
            note = harness.reload_guides()
            harness.refresh_status()
        else:
            note = harness.guides_summary()
        if not harness.guides:
            return CommandResult(handled=True, output="Project guides: off")
        return CommandResult(handled=True, output=f"Project guides: on\n{note}")

    if cmd == "/scratch":
        sub = arg.strip().lower()
        if sub not in ("", "clear"):
            return CommandResult(handled=True, output="Usage: /scratch | /scratch clear")
        files, size, newest = momo_dir.scratch_usage(harness.workdir)
        where = momo_dir.scratch_root(harness.workdir)
        if sub == "clear":
            if not files:
                return CommandResult(handled=True, output=f"Scratchpad is empty: {where}")
            return CommandResult(
                handled=True,
                confirm_prompt=(f"Delete everything in the scratchpad ({files} file"
                                f"{'s' if files != 1 else ''}, {net_mod.format_size(size)})?"),
                confirm_action=lambda: (f"Scratchpad cleared: {momo_dir.clear_scratch(harness.workdir)} "
                                        f"entries removed from {where}"))
        if not files:
            return CommandResult(handled=True, output=f"Scratchpad: {where} (empty)")
        lines = [f"Scratchpad: {where} — {files} file{'s' if files != 1 else ''}, "
                 f"{net_mod.format_size(size)}", "Newest:"]
        lines += [f"  {rel}  ({net_mod.format_size(n)})" for rel, n in newest]
        if files > len(newest):
            lines.append(f"  … and {files - len(newest)} more")
        return CommandResult(handled=True, output="\n".join(lines))

    if cmd in ("/system-prompt", "/prompt"):
        sub = arg.strip().lower()
        if sub not in ("", "list"):
            return CommandResult(handled=True, output="Usage: /system-prompt | /system-prompt list")
        return CommandResult(handled=True, output=_prompt_listing(harness),
                             show_system_prompt=True if not sub else None)

    if cmd == "/tools":
        parts = arg.split()
        if not parts:
            return CommandResult(handled=True, output=_tool_listing(harness), tool_picker=True)
        if parts == ["list"]:
            return CommandResult(handled=True, output=_tool_listing(harness))
        if parts == ["reload"]:
            return CommandResult(handled=True, output=harness.reload_custom_tools())
        if parts == ["errors"]:
            return CommandResult(handled=True, output=_custom_tool_errors(harness))
        if parts[0] in ("discover", "load", "unload"):
            return _discover_command(harness, parts)
        if (ws := _workspace_tools_command(harness, parts)) is not None:
            return ws
        if len(parts) == 1:
            if _on_off(arg) is not None:
                return _toggle(harness, "tools_enabled", arg, "Tool calls")
            return CommandResult(handled=True, output=_tool_details(harness, parts[0]) or (
                f"ERROR: no tool '{parts[0]}' in {harness.mode} mode — /tools list shows "
                f"them; /tools on|off switches all tool calls"))
        on = _on_off(parts[-1])
        if on is None:
            return CommandResult(handled=True, output=(
                "Usage: /tools on|off | /tools list | /tools reload | /tools errors | "
                "/tools <name> [<name>...] on|off | /tools discover off|extensions|all | "
                "/tools load|unload <name>..."))
        return CommandResult(handled=True, output="\n".join(
            harness.set_tool_enabled(name, on) for name in parts[:-1]))

    if cmd == "/run-confirm":
        return _toggle(harness, "run_confirm", arg, "run_command confirmation",
                       " (you will be asked y/N before each command)",
                       " (commands run automatically)")

    if cmd == "/bg":
        return _bg(harness, arg)

    if cmd == "/run-mode":
        def _mode_state() -> str:
            if harness.run_mode == "classic":
                return "run_command output: classic (the whole output is returned)"
            n = harness.run_output_limit
            return (f"run_command output: new (saved to a log; tail=/grep= views and "
                    f"command_output; default view {f'{n:,} chars' if n else 'the whole output'})")
        if not arg:
            return CommandResult(handled=True, output=_mode_state())
        if (bad := _set_result(harness, "run_mode", arg)):   # on/off: the web UI's checkbox
            return bad
        harness.rebuild_system_prompt()     # the run_command schema changes
        harness.emit_status()
        return CommandResult(handled=True, output=_mode_state())

    if cmd == "/tool-ref":
        def _ref_state() -> str:
            return f"Tool reference: {harness.tool_ref} " + {
                "full": "(every description and parameter, also sent as tool schemas)",
                "compact": "(one line per tool; full descriptions travel in the tool schemas)",
                "minimal": "(only how to write a call; the tool schemas carry the tools)",
            }[harness.tool_ref]
        if not arg:
            return CommandResult(handled=True, output=_ref_state())
        if (bad := _set_result(harness, "tool_ref", arg)):
            return bad
        harness.rebuild_system_prompt()
        harness.refresh_status()
        return CommandResult(handled=True, output=_ref_state())

    if cmd == "/loop-guard":
        return _loop_guard(harness, arg)

    if cmd == "/think-budget":
        return _think_budget(harness, arg)

    if cmd == "/progress-note":
        return _progress_note(harness, arg)

    if cmd == "/image-prep":
        return _image_prep(harness, arg)

    if cmd == "/max-output-tokens":
        def _cap() -> str:
            n = harness.max_output_tokens
            return (f"model reply cap: {n:,} tokens per reply, reasoning included"
                    if n else "model reply cap: off (a reply can run until the context is full)")
        if not arg:
            return CommandResult(handled=True, output=_cap())
        if (bad := _set_result(harness, "max_output_tokens", arg)):
            return bad
        harness.emit_status()
        return CommandResult(handled=True, output=_cap())

    if cmd == "/run-output-limit":
        def _limit() -> str:
            n = harness.run_output_limit
            return (f"run_command output view: {n:,} chars (beginning, error lines and end "
                    f"when longer)" if n else
                    "run_command output view: off (the whole output is returned)")
        if not arg:
            return CommandResult(handled=True, output=_limit())
        if (bad := _set_result(harness, "run_output_limit", arg)):
            return bad
        harness.emit_status()
        return CommandResult(handled=True, output=_limit())

    if cmd == "/net":
        def _net_state() -> str:
            label = {"off": "off", "on": "on (public internet only)",
                     "local": "on, including localhost and the LAN"}[harness.net_access]
            writes = "ask y/N" if harness.net_confirm else "run without asking"
            out = f"Internet access: {label}\nWrite requests (POST/PUT/PATCH/DELETE): {writes}"
            if (n := net_mod.cache_stats()["entries"]):
                out += f"\nPage cache: {n} page{'s' * (n != 1)} (/net-cache)"
            return out
        if not arg:
            return CommandResult(handled=True, output=_net_state())
        a = arg.lower()
        access = {"local": "local", "public": "on"}.get(a)
        if access is None and (on := _on_off(a)) is not None:
            access = "on" if on else "off"
        if access is None:
            return _bad_choice(arg, "'on', 'off' or 'local'")
        harness.set_net_access(access)
        extra = ""
        if harness.net_access != "off":
            extra = ("\nFetched pages are untrusted input — consider '/run-confirm on' "
                     "so shell commands need approval too.")
        if harness.net_access == "local":
            extra += ("\nlocalhost and the LAN are now reachable, including this harness's "
                      "own web UI. Writes to private addresses always ask first.")
        return CommandResult(handled=True, output=_net_state() + extra)

    if cmd == "/mcp":
        return _mcp_command(harness, arg)

    if cmd == "/mcp-confirm":
        return _toggle(harness, "mcp_confirm", arg, "MCP call confirmation",
                       " (each server's confirm policy applies: writes by default)",
                       " (MCP tools run without asking, whatever the server's policy)")

    if cmd == "/net-confirm":
        return _toggle(harness, "net_confirm", arg, "fetch_url write confirmation",
                       " (you will be asked y/N before each POST/PUT/PATCH/DELETE)",
                       " (write requests run automatically; requests to local and private "
                       "addresses are still confirmed)")

    if cmd == "/net-max-bytes":
        cur = net_mod.format_size(harness.net_max_bytes)
        if not arg:
            return CommandResult(handled=True, output=(
                f"fetch_url download cap: {cur} ({harness.net_max_bytes} bytes)\n"
                f"Set it with a size, e.g. /net-max-bytes 500kb or /net-max-bytes 8mb. "
                f"This bounds the download only; /net-max-chars sets how much text "
                f"reaches the context."))
        if (bad := _set_result(harness, "net_max_bytes", arg)):
            return bad
        size = harness.net_max_bytes
        harness.emit_status()
        return CommandResult(handled=True, output=(
            f"fetch_url download cap: {net_mod.format_size(size)} ({size} bytes)"))

    if cmd == "/net-max-chars":
        if not arg:
            eff = harness._fetch_chars()
            clamp = (f"\nIn effect: {eff:,} characters — capped to fit the "
                     f"{harness.context_limit:,}-token context (or /tool-result)."
                     if eff < harness.net_max_chars else "")
            return CommandResult(handled=True, output=(
                f"fetch_url text per call: {harness.net_max_chars:,} characters "
                f"(~{harness.net_max_chars // 4:,} tokens); the model pages through the "
                f"rest with offset=/find=.{clamp}\nSet it with a number, e.g. /net-max-chars 12000."))
        if (bad := _set_result(harness, "net_max_chars", arg)):
            return bad
        n = harness.net_max_chars
        harness.emit_status()
        warn = ""
        if n // 4 > harness.context_limit // 2:
            warn = (f"\nThat is large: one fetch (~{n // 4:,} tokens) can fill over half "
                    f"the context ({harness.context_limit:,} tokens).")
        return CommandResult(handled=True, output=(
            f"fetch_url text per call: {n:,} characters" + warn))

    if cmd == "/net-cache":
        return _net_cache_command(harness, arg)

    if cmd == "/search-sources":
        reg = harness.search_sources
        parts = arg.split()
        if not parts:
            return CommandResult(handled=True, output=reg.listing())
        if parts[0] in ("rm", "remove", "delete") and len(parts) == 2:
            out = reg.remove(parts[1])
            harness.rebuild_system_prompt()       # the source list is in the schema
            return CommandResult(handled=True, output=out)
        if parts[0] == "reload" and len(parts) == 1:
            reg.load()
            harness.rebuild_system_prompt()
            return CommandResult(handled=True, output=reg.listing())
        if parts[0] == "suggest":
            if harness.net_access == "off":
                return CommandResult(handled=True, output=(
                    "Turn on internet access first: /net on. The model needs web_search, "
                    "fetch_url and add_search_source to try out the sources it proposes."))
            if not harness.tools_enabled:
                return CommandResult(handled=True, output=(
                    "Tools are off: turn them on with /tools on first."))
            focus = arg.split(None, 1)[1] if len(parts) > 1 else ""
            prompt = search_mod.suggest_prompt(reg, search_mod.scan_project(harness.workdir),
                                               focus)
            return CommandResult(handled=True, send_prompt=prompt, output=(
                "Asking the model to analyse the project and propose search sources. "
                "Keep the ones you like with /search-sources save <name>."))
        if parts[0] == "save" and len(parts) >= 2:
            names = parts[1:]
            if names == ["all"]:
                names = sorted(n for n, s in reg.sources.items() if s.origin == "session")
                if not names:
                    return CommandResult(handled=True, output="No session sources to save.")
            lines = []
            for name in names:
                src = reg.get(name)
                if src is None:
                    lines.append(f"No source named '{name}'.")
                elif src.origin != "session":
                    lines.append(f"'{name}' is already a {src.origin} source.")
                else:
                    lines.append(reg.save(name))
            return CommandResult(handled=True, output="\n".join(lines))
        return CommandResult(handled=True, output=(
            "Usage: /search-sources | /search-sources suggest [focus] | "
            "/search-sources save <name>|all | /search-sources rm <name> | /search-sources reload"))

    if cmd == "/index":
        sub = arg.lower()
        if not sub or sub == "status":
            return CommandResult(handled=True, output=_format_index(harness))
        if (on := _on_off(sub)) is not None:
            settings_mod.store(harness, "index", on)
            return CommandResult(handled=True, output=harness.set_index(on))
        if harness.index is None:
            return CommandResult(handled=True, output=f"ERROR: the code index is off — /index on first")
        if sub == "rebuild":
            harness.index.rebuild()
            harness.emit_status()
            return CommandResult(handled=True, output="Code index: rebuilding from scratch")
        if sub == "save":
            return CommandResult(handled=True, output=harness.index.save())
        if sub == "load":
            msg = harness.index.load() or (f"No saved code index for this workdir "
                                           f"({code_index.pickle_path(harness.workdir)}).")
            harness.index.mark_dirty()
            harness.emit_status()
            return CommandResult(handled=True, output=msg)
        return CommandResult(handled=True, output=(
            f"ERROR: expected on, off, status, rebuild, save or load, got: {arg}"))

    if cmd == "/index-max-mem":
        cur = net_mod.format_size(harness.index_max_bytes)
        if not arg:
            return CommandResult(handled=True, output=(
                f"Code index memory budget: {cur}\nSet it with a size, e.g. /index-max-mem 200mb. "
                f"Over budget the index drops text-search signatures first, then the identifier "
                f"index, then stops adding files."))
        if (bad := _set_result(harness, "index_max_mem", arg)):
            return bad
        size = harness.index_max_bytes
        if harness.index is not None:
            harness.index.set_max_bytes(size)
        harness.emit_status()
        return CommandResult(handled=True, output=f"Code index memory budget: {net_mod.format_size(size)}")

    if cmd == "/index-max-files":
        if not arg:
            return CommandResult(handled=True, output=(
                f"Code index file limit: {harness.index_max_files:,}\nSet it with a number, "
                f"e.g. /index-max-files 200000. Files beyond it (in path order) are not indexed."))
        if (bad := _set_result(harness, "index_max_files", arg)):
            return bad
        n = harness.index_max_files
        if harness.index is not None:
            harness.index.set_max_files(n)
        harness.emit_status()
        return CommandResult(handled=True, output=f"Code index file limit: {n:,} files")

    if cmd == "/index-workers":
        if not arg:
            cur = harness.index_workers
            return CommandResult(handled=True, output=(
                f"Code index workers: {code_index.workers_label(cur)}\n"
                f"Set it with /index-workers auto or a number from 1 to {code_index.MAX_WORKERS}. "
                f"A first build or rebuild reads and parses files in that many processes; "
                f"1 builds in one process."))
        if (bad := _set_result(harness, "index_workers", arg)):
            return bad
        n = harness.index_workers
        if harness.index is not None:
            harness.index.set_workers(n)
        harness.emit_status()
        return CommandResult(handled=True, output=(
            f"Code index workers: {code_index.workers_label(n)}"))

    if cmd == "/index-route":
        if not arg:
            return CommandResult(handled=True, output=(
                f"Answer grep_files / find_files from the code index: "
                f"{'on' if harness.index_route else 'off'}"))
        if _on_off(arg) is not None and not _set(harness, "index_route", arg):
            harness.rebuild_system_prompt()     # the prompt and grep/find descriptions change
            harness.emit_status()
            extra = (" — a plain-text grep_files and a file-name find_files are answered by "
                     "index_text / the index's file list; regex searches and files the index "
                     "does not cover still go to the disk") if harness.index_route else \
                " — grep_files / find_files always search the disk"
            return CommandResult(handled=True, output=(
                f"Answer grep/find from the code index: {'on' if harness.index_route else 'off'}"
                f"{extra}"))
        return _bad_choice(arg)

    if cmd == "/index-filter":
        return _index_filter(harness, arg)

    if cmd == "/index-persist":
        if not arg:
            state = "on" if harness.index_persist else "off"
            return CommandResult(handled=True, output=(
                f"Code index save/load to disk: {state} ({code_index.pickle_path(harness.workdir)})"))
        if _on_off(arg) is not None and not _set(harness, "index_persist", arg):
            harness.emit_status()
            extra = (" — saved on exit, on a workdir change and after the first build; loaded "
                     "when the index starts") if harness.index_persist else ""
            return CommandResult(handled=True, output=(
                f"Code index save/load to disk: {'on' if harness.index_persist else 'off'}{extra}"))
        return _bad_choice(arg)

    if cmd == "/cost":
        return CommandResult(handled=True, output=harness.logger.cost_summary())

    if cmd == "/session":
        if not arg:
            return CommandResult(handled=True,
                                 output=f"Current session: {harness.session_path()}")
        p = session_mod.find_session(arg)
        if p is None:
            sessions = session_mod.list_sessions()
            names = [s.stem for s in sessions[:10]]
            hint = "\nRecent sessions:\n" + "\n".join(f"  {n}" for n in names) if names else ""
            return CommandResult(handled=True, output=f"Session not found: {arg}{hint}")
        msg = harness.load_session(p)
        return CommandResult(handled=True, output=msg, replay_session=True)

    if cmd == "/list-skills":
        available = harness.list_available_skills()
        if not available:
            return CommandResult(handled=True, output="No skills found in skills/ folder.")
        active = set(harness.active_skills)
        lines = [f"  {'[on] ' if s in active else '[off]'} {s}" for s in available]
        return CommandResult(handled=True, output="Skills:\n" + "\n".join(lines))

    if cmd == "/load-skill":
        if not arg:
            return CommandResult(handled=True, output="Usage: /load-skill <name>")
        return CommandResult(handled=True, output=harness.load_skill(arg.strip()))

    if cmd == "/unload-skill":
        if not arg:
            return CommandResult(handled=True, output="Usage: /unload-skill <name>")
        return CommandResult(handled=True, output=harness.unload_skill(arg.strip()))

    if cmd == "/attach":
        return CommandResult(handled=True, output=_attach(harness, arg))

    if cmd == "/title":
        if not arg:
            state = " (set by you)" if harness.title_locked else ""
            return CommandResult(handled=True, output=(
                f"Session title: {harness.title}{state}" if harness.title else
                "This session has no title yet — it is generated after a reply "
                "(or set one with /title <text>)."))
        if arg.strip().lower() == "auto":
            harness.title_locked = False
            harness._title_turn = 0    # regenerate at the next idle moment
            harness._autosave()
            return CommandResult(handled=True, output=(
                "Session title: automatic — regenerated when idle"
                + ("" if harness.session_titles else " (turn /session-titles on first)")))
        harness.title = " ".join(arg.split())[:80]
        harness.title_locked = True
        harness._autosave()
        harness.emit_status()
        return CommandResult(handled=True, output=f"Session title: {harness.title}")

    if cmd == "/session-titles":
        if arg and (bad := _set_result(harness, "session_titles", arg)):
            return bad
        if arg:
            harness.emit_status()
        state = "on" if harness.session_titles else "off"
        return CommandResult(handled=True, output=f"Model-generated session titles: {state}")

    if cmd == "/sessions":
        sessions = session_mod.list_sessions()
        if not sessions:
            return CommandResult(handled=True, output="No saved sessions.")
        lines = []
        for p in sessions[:20]:
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                mode  = data.get("mode", "?")
                model = data.get("model", "?")
                title = data.get("title") or ""
            except Exception:
                mode = model = "?"
                title = ""
            lines.append(f"  {p.stem}  [{mode}]  {model}" + (f"  {title}" if title else ""))
        return CommandResult(handled=True, output="Recent sessions:\n" + "\n".join(lines))

    if cmd == "/export":
        parts = arg.split(None, 1)
        full = bool(parts) and parts[0] == "full"
        if full:
            arg = parts[1] if len(parts) > 1 else ""
        filename = arg.strip() or f"conversation-{'full-' if full else ''}{harness._ts}.md"
        rendered = export_markdown(harness, full)
        out = harness.workdir / filename
        try:
            out.write_text(rendered, encoding="utf-8")
        except OSError as e:
            return CommandResult(handled=True, output=f"ERROR: {e}")
        return CommandResult(handled=True, output=f"Exported to: {out}")

    if cmd == "/setup-export":
        return _setup_export(harness, arg)

    if cmd == "/copy":
        if arg.strip() == "all":
            text = render_markdown(harness.messages)
        else:
            text = _last_assistant_text(harness.messages)
        if not text:
            return CommandResult(handled=True, output="Nothing to copy.")
        err = _copy_to_clipboard(text)
        if err:
            return CommandResult(handled=True, output=err)
        return CommandResult(handled=True, output="Copied to clipboard.")

    if cmd == "/companion":
        if not arg:
            return CommandResult(handled=True, output="Usage: /companion on|off  (Shift+Q to toggle)")
        on = _on_off(arg)
        return _bad_choice(arg) if on is None else CommandResult(handled=True, companion=on)

    if cmd == "/read":
        if not arg:
            return CommandResult(handled=True, output="Usage: /read <path> [start_line] [end_line]")
        parts = arg.split()
        path = parts[0]
        try:
            start = int(parts[1]) if len(parts) > 1 else 1
            end   = int(parts[2]) if len(parts) > 2 else None
        except ValueError:
            return CommandResult(handled=True, output="ERROR: start_line and end_line must be integers")
        result = dispatch("read_file", {"path": path, "start_line": start, "end_line": end}, harness.workdir)
        return CommandResult(handled=True, output=result)

    if cmd == "/ls":
        result = dispatch("list_directory", {"path": arg or "."}, harness.workdir)
        return CommandResult(handled=True, output=result)

    if cmd == "/grep":
        if not arg:
            return CommandResult(handled=True, output="Usage: /grep <pattern> [path_or_dir]")
        parts = arg.split(None, 1)
        pattern = parts[0]
        target  = parts[1] if len(parts) > 1 else "."
        p = (harness.workdir / target).resolve()
        if p.is_file():
            result = dispatch("grep_file", {"pattern": pattern, "path": target}, harness.workdir)
        else:
            result = dispatch("grep_files", {"pattern": pattern, "directory": target}, harness.workdir)
        return CommandResult(handled=True, output=result)

    return CommandResult(handled=False)


_MCP_USAGE = ("usage: /mcp [list|on|off|reload|tools <server>|resources [server]|read <server> <uri>|"
              "log <server>|restart|enable|disable|approve|deny <server>|add …|rm <server>]")


def _mcp_status_text(harness) -> str:
    view = harness.mcp_view()
    rows = view["servers"]
    ready = sum(r["state"] == "ready" for r in rows)
    lines = [f"MCP: {'on' if view['enabled'] else 'off'} · confirm "
             f"{'on' if view['confirm'] else 'off'} · {ready}/{len(rows)} connected"]
    width = max((len(r["name"]) for r in rows), default=0)
    for r in rows:
        state = r["state"]
        if state == "ready":
            detail = (f"{r['tools']} tools ({r['read_only']} read-only)"
                      + (", resources" if r["resources"] else "")
                      + f" · confirm {r['confirm']}")
        elif state == "needs-approval":
            detail = f"project server, not started — /mcp approve {r['name']} to run: {r['target']}"
        elif state == "denied":
            detail = f"denied — /mcp approve {r['name']} to allow it"
        else:
            detail = r["error"] or r["target"]
        lines.append(f"  {r['name']:<{width}}  {state:<14} {r['transport']:<5}  {detail}"
                     + ("" if r["source"] == "global" else f"  [{r['source']}]"))
    if not rows:
        lines.append(f"  No servers configured. Add one with /mcp add, or edit {view['files']['global']}"
                     f" or {view['files']['project']}")
    for err in view["errors"]:
        lines.append(f"ERROR: {err}")
    if view["schema_tokens"]:
        pct = view["schema_tokens"] * 100 // max(view["context_limit"], 1)
        lines.append(f"MCP tool schemas: ~{view['schema_tokens']:,} tokens ({pct}% of the context limit)")
        if pct >= 25:
            lines.append("  That is a lot for a small context: turn tools off with /tools, or list the "
                         "ones you need under \"tools\": {\"include\": [...]} in the config.")
    return "\n".join(lines)


def _mcp_add(harness, rest: str) -> str:
    """/mcp add <name> --http <url> [--header K=V]… | /mcp add <name> [--env K=V]… <command> [args…]"""
    try:
        words = shlex.split(rest)
    except ValueError as e:
        return f"ERROR: {e}"
    if len(words) < 2:
        return ("ERROR: usage: /mcp add <name> [--env K=V]… <command> [args…]  or  "
                "/mcp add <name> --http <url> [--header K=V]…")
    name, words = words[0], words[1:]
    entry: dict = {}
    env, headers = {}, {}
    while words and words[0].startswith("--"):
        flag = words.pop(0)
        if flag in ("--env", "--header") and words and "=" in words[0]:
            k, _, v = words.pop(0).partition("=")
            (env if flag == "--env" else headers)[k] = v
        elif flag == "--http" and words:
            entry = {"type": "http", "url": words.pop(0)}
        elif flag == "--confirm" and words:
            entry["confirm"] = words.pop(0)
        else:
            return f"ERROR: bad option {flag}"
    if entry.get("type") == "http":
        if words:
            return f"ERROR: unexpected words after the URL: {' '.join(words)}"
        if headers:
            entry["headers"] = headers
    else:
        if not words:
            return "ERROR: no command given"
        entry = {**entry, "command": words[0], "args": words[1:]}
        if env:
            entry["env"] = env
    try:
        note = mcp_config.add_server(name, entry)
    except mcp_config.ConfigError as e:
        return f"ERROR: {e}"
    return note + "\n" + harness.mcp_reload()


def _mcp_command(harness, arg: str) -> CommandResult:
    if not arg:
        return CommandResult(handled=True, output=_mcp_status_text(harness), mcp_picker=True)
    sub, _, rest = arg.partition(" ")
    sub, rest = sub.lower(), rest.strip()
    if sub == "list":
        return CommandResult(handled=True, output=_mcp_status_text(harness))
    if (on := _on_off(sub)) is not None and not rest:
        return CommandResult(handled=True, output=harness.set_mcp_enabled(on))
    if sub == "reload":
        if not harness.mcp_enabled:
            return CommandResult(handled=True, output="ERROR: MCP is off (/mcp on)")
        return CommandResult(handled=True, output=harness.mcp_reload() or "No MCP servers configured.")
    if sub == "add":
        return CommandResult(handled=True, output=_mcp_add(harness, rest))
    if sub == "rm":
        try:
            note = mcp_config.remove_server(rest)
        except mcp_config.ConfigError as e:
            return CommandResult(handled=True, output=f"ERROR: {e}")
        return CommandResult(handled=True, output=note + "\n" + harness.mcp_reload())
    if sub == "resources":
        return CommandResult(handled=True, output=harness.mcp.list_resources(rest or None))
    if sub == "read":
        server, _, uri = rest.partition(" ")
        if not uri.strip():
            return CommandResult(handled=True, output="ERROR: usage: /mcp read <server> <uri>")
        try:
            name, text = harness.mcp.resource_text(server, uri.strip())
        except ValueError as e:
            return CommandResult(handled=True, output=f"ERROR: {e}")
        return CommandResult(handled=True, output=f"{name}:\n{text}")
    if sub not in ("tools", "log", "restart", "enable", "disable", "approve", "deny"):
        return CommandResult(handled=True, output=f"ERROR: {_MCP_USAGE}")
    if not rest:
        return CommandResult(handled=True, output=f"ERROR: usage: /mcp {sub} <server>")
    try:
        client = harness.mcp.get(rest)
    except KeyError as e:
        return CommandResult(handled=True, output=f"ERROR: {e.args[0]}")
    if sub == "tools":
        rows = harness.mcp.tool_rows(rest)
        if not rows:
            return CommandResult(handled=True, output=f"{rest}: no tools ({client.state})")
        off = harness.disabled_tools.get(harness.mode, set())
        lines = [f"{rest}: {len(rows)} tools (as the model sees them; turn one off with /tools <name> off)"]
        for r in rows:
            tags = ["read-only" if r["read_only"] else "destructive" if r["destructive"] else "writes"]
            if r["name"] in off:
                tags.append(f"off in {harness.mode} mode")
            lines.append(f"  {r['name']}  [{', '.join(tags)}]")
            lines.append(f"      {r['desc']}")
        return CommandResult(handled=True, output="\n".join(lines))
    if sub == "log":
        tail = client.log_tail(40)
        from .mcp.client import log_path
        where = f" (full log: {log_path(rest)})" if client.cfg.transport == "stdio" else ""
        return CommandResult(handled=True, output=(f"{rest} stderr{where}:\n" + "\n".join(tail))
                             if tail else f"{rest}: nothing logged{where}")
    if sub == "restart":
        note = harness.mcp.restart(rest)
    elif sub in ("enable", "disable"):
        note = harness.mcp.set_enabled(rest, sub == "enable")
        harness.save_mcp_disabled()
    else:
        note = harness.mcp.decide(rest, sub == "approve")
    harness.emit_status()
    return CommandResult(handled=True, output=note)


def mask_token(t: str) -> str:
    n = len(t)
    if n <= 5:
        return "*" * n
    return t[:2] + "*" * (n - 5) + t[-3:]


def _fence(text: str, lang: str = "") -> str:
    """`text` in a code fence longer than any backtick run inside it."""
    longest = max((len(r) for r in re.findall(r"`+", text)), default=0)
    ticks = "`" * max(3, longest + 1)
    return f"{ticks}{lang}\n{text}\n{ticks}"


def _no_refs(text: str) -> str:
    """Image markers as "[image: name]": an export can't show the store's files."""
    return attach_mod.expand(text, send=False)[0] if "<image " in text else text


def render_markdown(messages: list[dict], full: bool = False,
                    archive: list[dict] = (), meta: dict | None = None) -> str:
    """The conversation as Markdown.  `full` renders everything the harness
    holds: the system prompt, thinking, tool calls with their arguments, and the
    messages compaction removed (`archive`, see transcript.py), headed by `meta`."""
    if full:
        return _render_full(messages, archive, meta or {})
    parts = []
    for m in messages:
        role = m.get("role")
        content = content_text(m)
        if role in ("system", "thinking"):
            continue
        if role == "user":
            parts.append(f"**You:**\n\n{_no_refs(content)}")
        elif role == "assistant":
            if content:
                parts.append(f"**Assistant:**\n\n{content}")
        elif role == "tool":
            name = m.get("name", "tool")
            parts.append(f"**Tool result ({name}):**\n\n{_fence(_no_refs(content))}")
    return "\n\n---\n\n".join(parts) + "\n"


def _render_full(messages: list[dict], archive: list[dict], meta: dict) -> str:
    head = ["# momo conversation log (full)", ""]
    for key, label in (("title", "Title"), ("session", "Session"), ("model", "Model"),
                       ("provider", "Provider"), ("host", "Host"), ("mode", "Mode"),
                       ("workdir", "Workspace"), ("exported", "Exported")):
        if meta.get(key):
            head.append(f"- **{label}:** {meta[key]}")
    parts = ["\n".join(head)]
    for m, note in transcript_mod.full_transcript(messages, archive):
        body = _render_full_message(m)
        if body is None:
            continue
        parts.append(f"*[{note}]*\n\n{body}" if note else body)
    return "\n\n---\n\n".join(parts) + "\n"


def _render_full_message(m: dict) -> str | None:
    role = m.get("role")
    content = content_text(m)
    if role == "system":
        return f"**System prompt:**\n\n{_fence(content)}"
    if role == "thinking":
        label = "Thinking (not sent back)" if m.get("unsent") else "Thinking"
        return f"**{label}:**\n\n{_fence(content)}"
    if role == "user":
        return f"**You:**\n\n{_no_refs(content)}"
    if role == "tool":
        return f"**Tool result ({m.get('name', 'tool')}):**\n\n{_fence(_no_refs(content))}"
    if role == "assistant":
        out = [f"**Assistant:**\n\n{content}"] if content else []
        for c in (_mask_messages([m])[0].get("tool_calls") or []):
            fn = c.get("function", c)
            args = fn.get("arguments")
            if not isinstance(args, str):
                args = json.dumps(args or {}, indent=2, ensure_ascii=False, default=str)
            out.append(f"**Tool call: `{fn.get('name', '?')}`**\n\n{_fence(args, 'json')}")
        return "\n\n".join(out) or "**Assistant:** *(empty reply)*"
    return f"**{role}:**\n\n{_fence(content)}"


def export_markdown(harness, full: bool = False) -> str:
    """The conversation as /export and the web download write it."""
    if not full:
        return render_markdown(harness.messages)
    meta = {
        "title": harness.title,
        "session": harness.session_path().stem,
        "model": harness.client.model,
        "provider": harness.provider,
        "host": harness.client.host,
        "mode": harness.mode,
        "workdir": str(harness.workdir),
        "exported": datetime.now().isoformat(timespec="seconds"),
    }
    return render_markdown(harness.messages, full=True, archive=harness.compacted, meta=meta)


def _last_assistant_text(messages: list[dict]) -> str:
    for m in reversed(messages):
        if m.get("role") == "assistant" and (content := content_text(m)):
            return content
    return ""


def _copy_to_clipboard(text: str) -> str:
    for cmd in (["pbcopy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]):
        try:
            subprocess.run(cmd, input=text.encode(), check=True, timeout=5,
                           capture_output=True)
            return ""
        except (FileNotFoundError, subprocess.CalledProcessError,
                subprocess.TimeoutExpired):
            continue
    return "ERROR: no clipboard tool found (tried pbcopy, xclip, xsel)"


_HELP = """
Available commands:
  /model              List available models on the current backend
  /model <name>       Switch to a different model
  /host               Show current backend host (ollama or llama.cpp)
  /host <url>         Connect to a different backend instance
  (backend is chosen at startup: --provider ollama|llamacpp)
  /token              Show whether an auth token is set (masked)
  /token <key>        Set a Bearer token for authenticated remote hosts
  /clear-token        Remove the current auth token
  /code               Switch to coding mode (full tools)
  /design             Switch to design mode (read tools; writes and revises a spec)
  /plan               Switch to plan mode (investigate → plan → approve → execute)
  /plan tdd           Plan mode with a test-driven plan: tests first, each step gated on them
  /plan normal        Plan mode with a normal plan (the default)
  /plan stories       Plan mode with a phased plan: each phase is broken into small, checked
                      stories when it starts, written against the code as it is then
  /plan stories approve each|auto  Review every phase's stories before they run (default
                      each), or let them run without asking (saved; once = auto)
  /plan stories cap N  Turns one story may take before it counts as stuck (default 40, saved)
  /plan questions [on|off]  Ask before planning: a first create_plan made without a
                      question to you is refused once (default on, saved)
  /plan show          Show the current plan and its progress
  /plan show stories [N]  Show a phase's stories (the current phase by default)
  /plan run           Approve and execute the plan in coding mode (re-reads .momo/plan.md edits)
  /plan resume        Continue a paused plan from its current step (in coding mode)
  /plan cancel        Discard the plan and delete .momo/plan.md
  /chat               Switch to chat mode (read files, ask questions)
  /momo               Switch to momo companion mode (talk to the cat)
  /clear              Clear conversation history and discard any active plan
  /new                Save this session and start a new, empty one
  /retry              Re-send your last message (drops the reply it got)
  /changes            Open the Changes menu: every file momo changed since the
                      last /keep, per turn, with diffs, undo and keep
  /undo [force] [n]   Put back the files the last turn changed (or checkpoint
                      #n and every later one); force overwrites files changed since
  /undo list          List the file checkpoints since the last /keep
  /undo file [force] <path>  Put one file back as it was at the last /keep
  /keep               Accept the file changes: /undo can't go back past this point
  /undo-max [n|off]   How many turns of file checkpoints are kept (default 20, saved)
  /workspace          Show current working directory (alias: /workdir)
  /workspace <path>   Set working directory for file operations
  /scratch            Show the model's scratchpad (.momo/scratch/): size and newest files
  /scratch clear      Delete everything in the scratchpad
  /tool-output on|off   Show or hide the tool calls pane
  /think-output on|off  Show or hide model thinking/reasoning output  (Shift+T)
  /markdown on|off      Enable or disable markdown rendering  (Shift+M)
  /diff on|off          Show or hide diffs of file edits  (Shift+D)
  /diff-style git|compact  Choose diff presentation (git-style or compact)
  /companion on|off     Show or hide the momo companion bar  (Shift+Q)
  /companion-idle-recap         Show whether momo recaps recent turns when you're idle
  /companion-idle-recap on|off  momo recaps the last turns in its bubble after you've been idle
  /companion-idle-recap <secs>  Set how long you must be idle first (default 90)
  Esc                   Interrupt a running LLM response (also Shift+C in the chat pane)
  /compact            Compact context with LLM summary of dropped history
  /fast-compact       Compact context without LLM summarisation (instant)
  /context            Show context limit and current usage
  /context <n>        Set context token limit (e.g. /context 8192)
  /context <n>%       Set context limit as % of model max (e.g. /context 75%); saved in session
  /tool-result        Show current tool result character cap
  /tool-result <n>    Set cap (e.g. /tool-result 8000); 0 = unlimited (saved)
  /think              Show the thinking level and what the model takes
  /think off|on|low|medium|high|xhigh  Set the model's thinking/reasoning level
                      (saved); levels need a model that takes them (gpt-oss,
                      Qwen3.8); the nearest one it takes is sent
  /think-history off|turn|all  Send the model's own reasoning back to it: none,
                      since your last message (default), or every turn (saved)
  /think-keep [off|lean|more|most]  How much of the reasoning sent back is kept:
                      off (default) sends it whole; lean keeps its plan
                      steps and closing sentences, more (x2) or most (x4)
                      a larger share (saved)
  /cavecat [off|on]   Compress plans, tool text and command output, and keep
                      replies short, to save tokens (saved)
  /run-confirm        Show run_command confirmation state (on/off)
  /run-confirm on|off Ask y/N before each run_command  (Shift+P toggles)
  /run-mode [new|classic]  new: save command output to a log, return a view
                      (tail=/grep=, command_output); classic: return it all
  /bg                 List the background commands (run_command background=true) still running
  /bg stop <id>|all   Stop one background command (e.g. r3), or all of them
  /run-output-limit [n|off]  Chars in run_command's default view (default off)
  /max-output-tokens [n|off]  Most tokens one model reply may take, reasoning
                      included (default 25000; stops a model stuck in a loop)
  /think-budget [n|off]  Reasoning tokens one streamed reply may take before it
                      is stopped and the model asked to act (default 8000, saved)
  /think-budget repeat [on|off]  Also stop reasoning that keeps repeating one
                      line (default on, saved)
  /think-budget reply-repeat [on|off]  Also stop a reply whose text keeps
                      repeating itself (default on, saved)
  /progress-note [on|off]  Note to the model after many tool calls in a row with
                      no change, question or plan (default on, saved)
  /loop-guard [n|off|on]  Repeats that make a tool-call loop: the same call n times with
                      nothing changed, one error n times (failing commands too),
                      or n+1 edit/fail cycles on one definition, with a warning
                      at n (default 3, saved)
  /loop-guard resets <n>  Loop resets per turn before the turn stops (default 2;
                      0 = stop at the first loop)
  /tool-ref [full|compact|minimal]  How the system prompt describes the tools: full,
                      one line per tool, or only the call format (the tool schemas carry the rest)
  /system-prompt      Show the composed system prompt: role, tools, guides, skills (alias: /prompt)
  /system-prompt list  List the system prompt's parts and their size
  /tools              Pick this mode's tools (on/off per tool)
  /tools on|off       Enable or disable tool calls entirely
  /tools list         List this mode's tools and whether each is on
  /tools reload       Load the custom tools in ~/.momo-harness/tools/ again
  /tools errors       Why a custom tool file did not load (with the traceback)
  /tools discover off|extensions|all  Which tools load on demand: none (off, the default), custom, workspace and MCP tools (extensions), also rarely needed built-ins (all)
  /tools load|unload <name>…  Load an on-demand tool now, or unload it (unload all: every one)
  /tools approve <name>|all  Let a workspace tool (.momo/tools/) run, after reading it
  /tools deny <name>  Keep a workspace tool from running
  /tools roles <name> <role,…>|auto  Which modes offer a workspace tool (saved in .momo/tools.json)
  /tools category <name> read|write|run|net|auto  A workspace tool's category (sets its roles)
  /tools enable|disable <name>  Turn a workspace tool on or off for this workspace
  /tools workspace    List the workspace tools (.momo/tools/) and whether each is approved
  /tools check [name] Check workspace tool files without running them
  /tools init [--force]  Create .momo/tools/ with a guide for writing tools (README.md)
  /tools venv [update]  Create .momo/tools/.venv and install its requirements.txt
  /tools <name>       Show what a tool does and its parameters
  /tools <name> on|off  Turn one tool on or off for this mode (saved in the session)
  /net                Show internet access state (off/on/local)
  /net on|off         Allow or block fetch_url reaching the public internet
  /net local          Also allow localhost and the LAN (off by default)
  /net-confirm        Show whether fetch_url writes ask for confirmation
  /net-confirm on|off Ask y/N before each POST/PUT/PATCH/DELETE (default on)
  /net-max-bytes      Show the fetch_url download size cap
  /net-max-bytes <n>  Set it, in bytes or with a unit: 200000, 500kb, 2mb (saved)
  /net-max-chars      Show how much page text one fetch_url call returns
  /net-max-chars <n>  Set it in characters (default 24000; saved); the rest is paged
  /net-cache          List the pages fetch_url keeps for find=/offset=/links= follow-ups
  /net-cache clear    Empty the page cache
  /net-cache drop <n>  Remove one page from the cache (number from /net-cache)
  /mcp                MCP servers: status (TUI: opens the server picker)
  /mcp list           List MCP servers, their state and tool counts
  /mcp on|off         Connect MCP servers and offer their tools (saved)
  /mcp reload         Re-read mcp.json / .mcp.json and restart changed servers
  /mcp tools <server>  The server's tools with descriptions and read-only/destructive tags
  /mcp resources [server]  List the resources MCP servers offer
  /mcp read <server> <uri>  Show one resource
  /mcp log <server>   The server's last stderr lines
  /mcp restart <server>  Restart a server
  /mcp enable <server>  Start a server you disabled (saved)
  /mcp disable <server>  Stop a server and keep it off (saved)
  /mcp approve <server>  Allow a project server (.mcp.json) to start
  /mcp deny <server>  Keep a project server from starting
  /mcp add <name> <command>  Add a stdio server to ~/.momo-harness/mcp.json (--env K=V before the command)
  /mcp add <name> --http <url>  Add an HTTP server (--header K=V after the URL)
  /mcp rm <name>      Remove a server from ~/.momo-harness/mcp.json
  /mcp-confirm        Show whether MCP calls ask for confirmation
  /mcp-confirm on|off Ask y/N before MCP calls per the server's policy (default on)
  /search-sources     List web_search sources (shipped, user, session)
  /search-sources suggest [focus]  Have the model analyse the project and add fitting sources
  /search-sources save <name>|all  Keep session sources for future sessions
  /search-sources rm <name>  Remove a user or session source
  /search-sources reload     Re-read the source files
  /guides             Show whether project guide files are loaded, and which
  /guides on|off      Put AGENTS.md / CLAUDE.md / ... from the workdir in the system prompt
                      (re-read on new session, /clear and compaction)
  /guides reload      Re-read the guide files now
  /index              Show the code index: memory per category and language, state
  /index on|off       Index the workdir in memory and give the model the index_* search tools
  /index rebuild      Forget the index and build it again
  /index save|load    Write the index to disk now, or load the saved one
  /index-max-mem <n>  Memory budget for the index (default 100mb)
  /index-max-files <n>  Most files the index covers (default 100000)
  /index-workers auto|<n>  Processes for a first build or rebuild (default auto)
  /index-persist on|off  Load the saved index at start, save it on exit (default on)
  /index-filter       Show which files the index covers (gitignore syntax, `!` re-includes)
  /index-filter add|remove <pattern>  Add or remove one filter line
  /index-filter edit  Edit the filter in $EDITOR (web: View → Code index → Filter…)
  /index-filter reset Re-seed the filter from the project's .gitignore files
  /index-route on|off  Answer plain-text grep_files / find_files from the index (default on)
  /list-skills        List available skills and show which are active
  /load-skill <name>  Append a skill's instructions to the system prompt
  /unload-skill <name> Remove a skill from the system prompt
  /sessions           List recent sessions with mode, model and title
  /attach [<path>|clear]  Queue a text, PDF or image file for your next message (no path: list the queue)
  /image-prep [on|off]  Scale, turn upright and convert images before they are sent (default on)
  /title [text|auto]  Show or set the session title (auto = let the model name it)
  /session-titles on|off  Model-generated session titles, refreshed when idle (default on)
  /export [filename]  Export conversation to a Markdown file
  /setup-export [file]  Write the setup report (setup, settings, all network activity) to .momo/
  /export full [filename]  Export the full log: system prompt, thinking, tool calls, compacted history
  /copy               Copy last assistant message to clipboard
  /copy all           Copy full conversation to clipboard
  /cost               Show token usage for this session by mode and model
  /session            Show current session file
  /session <name>     Load a saved session by name or prefix
  /help               Show this help
  /exit | /quit       Save session and exit

File inspection (no model round-trip):
  /ls [path]                       List directory contents
  /read <path> [start] [end]       Read a file (optional line range)
  /grep <pattern> [path_or_dir]    Regex search in a file or directory
""".strip()


def help_commands() -> list[dict]:
    """Parse the /help text into [{cmd, usage, desc}] for autocomplete."""
    out = []
    for line in _HELP.splitlines():
        m = re.match(r"\s{2}(/.+?)\s{2,}(\S.*)$", line)
        if m:
            usage = m.group(1).strip()
            out.append({"cmd": usage.split()[0], "usage": usage, "desc": m.group(2).strip()})
    return out


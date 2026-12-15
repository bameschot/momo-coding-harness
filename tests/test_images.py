"""Images for vision models: header sniffing, the content-addressed store, the
<image/> marker in message text, how the harness sends recent images (and stubs
old ones or all of them for a model that can't see), the adapters' wire
formats, the view_image tool, /attach and the web upload/serve routes.
"""
import base64
import http.client
import io
import json
import os
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

import harness.harness as hmod
from harness import attachments as att
from harness import session as session_mod
from harness.commands import handle as handle_command
from harness.controller import Controller
from harness.llm.llamacpp_client import LlamaCppClient
from harness.llm.ollama_client import OllamaClient
from harness.tools import registry
from harness.tools.builtin.read_file import read_file
from harness.tools.builtin.view_image import view_image
from harness.web.server import start_web_server

from test_sessions_delete import FakeClient


def png(w=4, h=3) -> bytes:
    """A real (tiny, all-black RGB) PNG."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    raw = b"".join(b"\x00" + b"\x00" * (3 * w) for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


SVG = (b'<?xml version="1.0"?>\n<!-- logo -->\n<svg xmlns="http://www.w3.org/2000/svg" '
       b'viewBox="0 0 120 40"><rect width="120" height="40" fill="teal"/></svg>')


def gif(w=5, h=6) -> bytes:
    return b"GIF89a" + struct.pack("<HH", w, h) + b"\x00" * 10


def jpeg(w=640, h=480) -> bytes:
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sof = b"\xff\xc0" + struct.pack(">HBHHB", 17, 8, h, w, 3) + b"\x00" * 9
    return b"\xff\xd8" + app0 + sof + b"\xff\xd9"


def webp_vp8x(w=300, h=200) -> bytes:
    body = b"VP8X" + struct.pack("<I", 10) + b"\x00" * 4 + (w - 1).to_bytes(3, "little") + (h - 1).to_bytes(3, "little")
    return b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WEBP" + body


def webp_vp8l(w=17, h=9) -> bytes:
    bits = (w - 1) | ((h - 1) << 14)
    body = b"VP8L" + struct.pack("<I", 5) + b"\x2f" + bits.to_bytes(4, "little")
    return b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WEBP" + body


class _Home(unittest.TestCase):
    """HOME in a temp folder: the image store, sessions and prefs live there."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self._patches = [mock.patch.dict(os.environ, {"HOME": str(self.home)})]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        self.tmp.cleanup()


class Sniff(unittest.TestCase):
    def test_formats_and_sizes(self):
        self.assertEqual(att.sniff_image(png(4, 3)), ("png", 4, 3))
        self.assertEqual(att.sniff_image(gif(5, 6)), ("gif", 5, 6))
        self.assertEqual(att.sniff_image(jpeg(640, 480)), ("jpg", 640, 480))
        self.assertEqual(att.sniff_image(webp_vp8x(300, 200)), ("webp", 300, 200))
        self.assertEqual(att.sniff_image(webp_vp8l(17, 9)), ("webp", 17, 9))

    def test_not_images(self):
        for data in (b"", b"hello", b"%PDF-1.7", b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff\xda\x00\x02"):
            self.assertIsNone(att.sniff_image(data), data)


class Store(_Home):
    def test_round_trip_and_dedupe(self):
        img = att.store_image("shot.png", png())
        self.assertRegex(img["ref"], att.REF_RE)
        self.assertEqual((img["width"], img["height"]), (4, 3))
        self.assertEqual(att.load_image(img["ref"]), png())
        self.assertEqual(att.store_image("again.png", png())["ref"], img["ref"])
        self.assertEqual(len(list(att.image_dir().iterdir())), 1)

    def test_prune_keeps_what_sessions_use(self):
        used = att.store_image("used.png", png(1, 1))
        old = att.store_image("old.png", png(2, 2))
        new = att.store_image("new.png", png(3, 3))
        sess = self.home / "s.json"
        sess.write_text(json.dumps({"messages": [{"content": att.image_marker(used)}]}))
        day_ago = __import__("time").time() - 2 * 86400
        for img in (used, old):
            os.utime(att.image_dir() / img["ref"], (day_ago, day_ago))
        self.assertEqual(att.prune_images([sess]), 1)
        left = {f.name for f in att.image_dir().iterdir()}
        self.assertEqual(left, {used["ref"], new["ref"]})     # new: inside the grace period
        # Storing an image again restarts its grace period.
        os.utime(att.image_dir() / new["ref"], (day_ago, day_ago))
        att.store_image("again.png", png(3, 3))
        self.assertEqual(att.prune_images([sess]), 0)

    def test_size_is_checked_after_scaling(self):
        big = png(9, 9) + b"\0" * (att.MAX_IMAGE_BYTES + 1)
        with self.assertRaisesRegex(att.AttachmentError, "Pillow"):
            att.store_image("huge.png", big)               # no Pillow here: it stays too big
        with self.assertRaisesRegex(att.AttachmentError, "max 25 MB"):
            att.store_image("huger.png", png() + b"\0" * att.MAX_UPLOAD_BYTES)

    def test_names_are_one_line(self):
        img = att.store_image("a\nb.png", png())
        self.assertEqual(img["name"], "a b.png")
        self.assertEqual(att.summarize(att.compose("", [img])), "🖼 a b.png (4×3)")

    def test_bad_refs_load_nothing(self):
        for ref in ("", "../prefs.json", "abc.png", "0" * 32 + ".exe"):
            self.assertIsNone(att.load_image(ref))

    def test_extract_routes_images(self):
        ext = att.extract("pic.gif", gif())
        self.assertEqual(ext.kind, "image")
        self.assertEqual(ext.attachment(), {"name": "pic.gif", "ref": ext.ref, "width": 5, "height": 6})
        self.assertEqual(att.stored_image("renamed", ext.ref)["name"], "renamed")
        self.assertIsNone(att.stored_image("x", "f" * 32 + ".png"))


class Markers(_Home):
    def test_compose_split_summarize(self):
        img = att.store_image("a \"b\".png", png())
        msg = att.compose("look", [{"name": "notes.txt", "text": "hi"}, img])
        typed, files = att.split(msg)
        self.assertEqual(typed, "look")
        self.assertEqual(files, [{"name": "notes.txt", "text": "hi"}, img])
        self.assertEqual(att.summarize(msg).splitlines()[-1], '🖼 a "b".png (4×3)')
        self.assertEqual(att.images_in(msg), [img])

    def test_marker_inside_a_text_attachment_is_text(self):
        img = att.store_image("x.png", png())
        quoted = att.compose("", [{"name": "dump.txt", "text": att.image_marker(img)}])
        self.assertEqual(att.images_in(quoted), [])
        text, images = att.expand(quoted, send=True)
        self.assertEqual(images, [])
        self.assertIn(att.image_marker(img), text)

    def test_expand(self):
        img = att.store_image("x.png", png())
        msg = att.compose("see", [img])
        text, images = att.expand(msg, send=True)
        self.assertEqual(text, "see\n\n[image: x.png]")
        self.assertEqual(base64.b64decode(images[0]["data"]), png())
        text, images = att.expand(msg, send=False, why="no longer shown")
        self.assertEqual((text, images), ("see\n\n[image: x.png — no longer shown]", []))
        (att.image_dir() / img["ref"]).unlink()
        self.assertEqual(att.expand(msg, send=True)[0], "see\n\n[image: x.png — file missing]")


class VisionClient(FakeClient):
    vision = True

    def supports_vision(self):
        return self.vision


class HarnessImages(_Home):
    def setUp(self):
        super().setUp()
        self.client = VisionClient("http://fake", "fake")
        self._patches += [
            mock.patch.object(hmod, "make_client", lambda *a, **k: self.client),
            mock.patch.object(session_mod, "SESSION_DIR", self.home / "sessions"),
            mock.patch.object(session_mod, "_PREFS_PATH", self.home / "prefs.json"),
        ]
        for p in self._patches[1:]:
            p.start()
        self.h = hmod.Harness(host="http://fake", model="fake", workdir=self.home)
        self.img = att.store_image("pic.png", png())

    def tearDown(self):
        self.h.logger.close()
        super().tearDown()

    def _turns(self, n):
        for i in range(n):
            self.h.messages += [{"role": "user", "content": att.compose(f"m{i}", [self.img])},
                                {"role": "assistant", "content": "ok"}]

    def test_only_recent_turns_carry_images(self):
        # The window keeps 3-5 user messages and moves in steps of 3, so an
        # early message (and the server's prompt cache) changes every third turn.
        def carried(n):
            self.h.messages = self.h.messages[:1]
            self._turns(n)
            return [bool(m.get("images")) for m in self.h._api_messages() if m["role"] == "user"]
        self.assertEqual(carried(3), [True] * 3)
        self.assertEqual(carried(5), [True] * 5)
        self.assertEqual(carried(6), [False] * 3 + [True] * 3)
        self.assertEqual(carried(8), [False] * 3 + [True] * 5)
        self.assertEqual(carried(9), [False] * 6 + [True] * 3)
        users = [m for m in self.h._api_messages() if m["role"] == "user"]
        self.assertIn("[image: pic.png — no longer shown]", users[0]["content"])
        self.assertEqual(users[-1]["content"], "m8\n\n[image: pic.png]")
        # The stored history keeps its markers.
        self.assertIn("<image ", self.h.messages[-2]["content"])

    def _scripted(self, fail_refs, replies):
        """client.chat raising llama.cpp's image error while any ref in
        fail_refs is sent; else the next reply.  Returns the requests seen."""
        from harness.llm.base import ChatResponse
        from harness.llm.http import LLMHTTPError
        seen = []
        replies = iter(replies)

        def chat(messages, *a, **k):
            seen.append(messages)
            sent = "".join(json.dumps(m.get("images", [])) for m in messages)
            if any(base64.b64encode(att.load_image(r)).decode() in sent for r in fail_refs):
                raise LLMHTTPError("HTTP 400 Bad Request: Failed to load image or audio file", 400)
            return next(replies, ChatResponse(content="ok", done_reason="stop"))
        self.client.chat = chat
        return seen

    def test_an_unreadable_image_is_left_out_and_the_request_resent(self):
        from harness.events import ChatEvent, ErrorEvent
        bad = att.store_image("broken.png", png(5, 5))
        seen = self._scripted({bad["ref"]}, [])
        self.h.send(att.compose("look", [self.img]))       # read fine
        sub = self.h.event_queue.subscribe(replay=False)
        self.h.send(att.compose("and this", [bad]))
        evs = self._drain(sub)
        self.assertFalse([e for e in evs if isinstance(e, ErrorEvent)])
        self.assertTrue(any(isinstance(e, ChatEvent) and "could not read broken.png (" in e.text for e in evs))
        self.assertEqual(len(seen), 3)                      # 1 + the failed one + the resend
        users = [m for m in seen[-1] if m["role"] == "user"]
        self.assertEqual(len(users[0]["images"]), 1)        # the one it read still goes
        self.assertIn("broken.png — the model server could not read it", users[-1]["content"])
        # Later turns no longer fail on it.
        self.h.send("and now?")
        self.assertEqual(len(seen), 4)

    def test_unsure_which_new_image_failed_leaves_out_both(self):
        from harness.events import ChatEvent
        bad = att.store_image("broken.png", png(5, 5))
        seen = self._scripted({bad["ref"]}, [])
        sub = self.h.event_queue.subscribe(replay=False)
        self.h.send(att.compose("look", [self.img, bad]))
        self.assertTrue(any(isinstance(e, ChatEvent) and "one of broken.png, pic.png" in e.text
                            for e in self._drain(sub)))
        self.assertNotIn("images", [m for m in seen[-1] if m["role"] == "user"][-1])

    def test_an_error_about_something_else_is_not_blamed_on_images(self):
        from harness.events import ErrorEvent
        from harness.llm.http import LLMHTTPError

        def chat(*a, **k):
            raise LLMHTTPError("HTTP 400 Bad Request: invalid tool schema", 400)
        self.client.chat = chat
        sub = self.h.event_queue.subscribe(replay=False)
        self.h.send(att.compose("look", [self.img]))
        self.assertTrue(any(isinstance(e, ErrorEvent) for e in self._drain(sub)))
        self.assertEqual(self.h._bad_images, set())

    def test_a_new_session_drops_the_queue_and_image_state(self):
        self.h.pending_attachments = [self.img]
        self.h._bad_images = {"x"}
        self.h.new_session()
        self.assertEqual((self.h.pending_attachments, self.h._bad_images), ([], set()))
        self.h.pending_attachments = [self.img]
        self.h.clear_conversation()
        self.assertEqual(self.h.pending_attachments, [])

    def test_vision_warning_uses_what_the_server_says_now(self):
        from harness.events import ChatEvent
        probe = {"vision": False}
        self.client.supports_vision = lambda: self.client.__dict__.setdefault(
            "_v", {}).setdefault(self.client.model, probe["vision"])
        self.client.forget_thinking_caps = lambda: self.client.__dict__.pop("_v", None)
        self.client.list_models = lambda: ["fake"]
        self.assertIs(self.client.supports_vision(), False)     # cached before the restart
        probe["vision"] = True                                  # server relaunched with --mmproj
        self._scripted(set(), [])
        sub = self.h.event_queue.subscribe(replay=False)
        self.h.send(att.compose("look", [self.img]))
        warnings = [e for e in self._drain(sub) if isinstance(e, ChatEvent) and "can't read images" in e.text]
        self.assertEqual(warnings, [])

    def test_a_tool_result_cap_does_not_cut_the_picture(self):
        from harness.llm.base import ChatResponse, ToolCall
        (self.home / "pic.png").write_bytes(png())
        self.h.max_tool_result = 40
        seen = self._scripted(set(), [ChatResponse(tool_calls=[ToolCall("view_image", {"path": "pic.png"})],
                                                   done_reason="stop")])
        self.h.send("show pic.png")
        tool = next(m for m in seen[1] if m.get("role") == "tool")
        self.assertEqual(len(tool["images"]), 1)

    def test_view_image_on_an_attached_name_points_to_the_message(self):
        self.h.messages.append({"role": "user", "content": att.compose("look", [self.img])})
        out = self.h._dispatch("view_image", {"path": "pic.png"})
        self.assertIn("pic.png is not a file in the workspace: it is an image the user attached", out)
        self.assertNotIn("<image ", out)
        # Any other missing file is still an error, and a real file still shows.
        self.assertIn("ERROR: file not found: other.png", self.h._dispatch("view_image", {"path": "other.png"}))
        (self.home / "pic.png").write_bytes(png())
        self.assertIn("Showing pic.png", self.h._dispatch("view_image", {"path": "pic.png"}))

    def test_image_prep_switch(self):
        """/image-prep off: /attach and view_image store the bytes as they are."""
        calls = []
        real = att._normalize

        def spy(data, ext):
            calls.append(ext)
            return real(data, ext)
        (self.home / "pic.png").write_bytes(png())
        with mock.patch.object(att, "_normalize", spy):
            handle_command("/attach pic.png", self.h)
            self.h._dispatch("view_image", {"path": "pic.png"})
            self.assertEqual(calls, ["png", "png"])
            out = handle_command("/image-prep off", self.h).output
            self.assertIn("image prep: off", out)
            self.assertIs(self.h.image_prep, False)
            self.assertIs(session_mod.load_prefs()["image_prep"], False)     # saved
            self.assertIs(self.h.status_event().image_prep, False)
            handle_command("/attach pic.png", self.h)
            self.assertIn("Showing pic.png", self.h._dispatch("view_image", {"path": "pic.png"}))
            self.assertEqual(calls, ["png", "png"])                       # not called again
        self.assertIn("ERROR", handle_command("/image-prep maybe", self.h).output)

    def test_full_export_names_images(self):
        from harness.commands import export_markdown
        marker = att.image_marker(self.img)
        self.h.messages += [{"role": "user", "content": att.compose("hi", [self.img])},
                            {"role": "tool", "name": "view_image", "content": f"Showing.\n{marker}"}]
        for full in (False, True):
            out = export_markdown(self.h, full)
            self.assertNotIn(self.img["ref"], out)
            self.assertIn("[image: pic.png]", out)

    def test_model_without_vision_gets_names_only(self):
        self.client.vision = False
        self._turns(1)
        user = self.h._api_messages()[-2]
        self.assertNotIn("images", user)
        self.assertIn("can't read images", user["content"])

    def test_view_image_results_carry_images_other_tools_do_not(self):
        marker = att.image_marker(self.img)
        self.h.messages += [
            {"role": "user", "content": "look"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"function": {"name": "view_image", "arguments": {}}},
                {"function": {"name": "read_file", "arguments": {}}}]},
            {"role": "tool", "name": "view_image", "content": f"Showing pic.png (4×3).\n{marker}"},
            {"role": "tool", "name": "read_file", "content": marker},
        ]
        tool_a, tool_b = self.h._api_messages()[-2:]
        self.assertEqual(len(tool_a["images"]), 1)
        self.assertNotIn("images", tool_b)
        self.assertEqual(tool_b["content"], marker)

    def test_images_count_toward_the_estimate(self):
        self.h.messages.append({"role": "user", "content": "plain"})
        before = self.h._context_categories()["user"]
        self.h.messages[-1]["content"] = att.compose("plain", [self.img])
        after = self.h._context_categories()["user"]
        self.assertGreaterEqual(after - before, 256)

    def test_view_image_for_every_model_blind_ones_show_the_user(self):
        def desc():
            return next(t["function"]["description"] for t in self.h._current_tools()
                        if t["function"]["name"] == "view_image")
        self.assertIn("Look at an image", desc())
        self.client.vision = None
        self.assertIn("Look at an image", desc())
        self.client.vision = False
        self.assertIn("You can't see images yourself", desc())

    def test_view_image_shows_the_picture_in_the_chat(self):
        from harness.events import ImageEvent
        from harness.llm.base import ChatResponse, ToolCall
        (self.home / "pic.png").write_bytes(png())
        replies = iter([ChatResponse(tool_calls=[ToolCall("view_image", {"path": "pic.png"})],
                                     done_reason="stop"),
                        ChatResponse(content="a black rectangle", done_reason="stop")])
        sent = []
        self.client.chat = lambda messages, *a, **k: (sent.append(messages), next(replies))[1]
        sub = self.h.event_queue.subscribe(replay=False)
        self.h.send("show me pic.png")
        evs = self._drain(sub)
        shown = [e for e in evs if isinstance(e, ImageEvent)]
        self.assertEqual(shown[0].images[0]["name"], "pic.png")
        # The second request carried the picture on the tool result.
        tool = next(m for m in sent[1] if m.get("role") == "tool")
        self.assertEqual(len(tool["images"]), 1)
        # Replaying the session (a reload) shows it again.
        sub = self.h.event_queue.subscribe(replay=False)
        Controller(self.h).replay_transcript(reset=True)
        self.assertTrue(any(isinstance(e, ImageEvent) for e in self._drain(sub)))

    @staticmethod
    def _drain(sub):
        import queue as queue_mod
        out = []
        while True:
            try:
                out.append(sub.get_nowait())
            except queue_mod.Empty:
                return out

    def test_svg_is_shown_never_sent(self):
        svg = att.store_svg("logo.svg", SVG)
        self.h.messages += [
            {"role": "user", "content": "show the logo"},
            {"role": "assistant", "content": None,
             "tool_calls": [{"function": {"name": "view_image", "arguments": {}}}]},
            {"role": "tool", "name": "view_image", "content": f"Showing logo.svg.\n{att.image_marker(svg)}"},
        ]
        tool = self.h._api_messages()[-1]
        self.assertNotIn("images", tool)
        self.assertIn("an SVG, shown to the user", tool["content"])
        self.assertEqual(self.h._image_tokens(), {})

    def test_attach_command_queues_and_clears(self):
        (self.home / "pic.png").write_bytes(png())
        (self.home / "notes.txt").write_text("hello")
        out = handle_command("/attach pic.png", self.h).output
        self.assertIn("🖼 pic.png (4×3)", out)
        handle_command("/attach notes.txt", self.h)
        self.assertEqual(len(self.h.pending_attachments), 2)
        self.assertIn("ERROR", handle_command("/attach missing.png", self.h).output)
        self.assertIn("notes.txt", handle_command("/attach", self.h).output)
        handle_command("/attach clear", self.h)
        self.assertEqual(self.h.pending_attachments, [])

    def test_next_message_takes_the_queue(self):
        c = Controller(self.h)
        self.h.pending_attachments = [self.img]
        with mock.patch.object(c, "_run_bg") as run:
            c.submit("what is this?")
        sent = run.call_args.args[1]
        self.assertEqual(att.images_in(sent), [self.img])
        self.assertEqual(self.h.pending_attachments, [])


class Adapters(unittest.TestCase):
    def test_llamacpp_content_parts(self):
        b64 = base64.b64encode(jpeg()).decode()
        out = LlamaCppClient._to_openai_messages([
            {"role": "user", "content": "see [image: a.jpg]", "images": [b64]},
            {"role": "assistant", "content": None,
             "tool_calls": [{"function": {"name": "view_image", "arguments": {}}}]},
            {"role": "tool", "name": "view_image", "content": "Showing", "images": [b64]},
        ])
        self.assertEqual(out[0]["content"][0], {"type": "text", "text": "see [image: a.jpg]"})
        self.assertEqual(out[0]["content"][1]["image_url"]["url"], f"data:image/jpeg;base64,{b64}")
        self.assertNotIn("images", out[0])
        self.assertEqual(out[2]["tool_call_id"], "call_0")
        self.assertEqual(out[2]["content"][1]["type"], "image_url")

    def test_ollama_passes_images_through(self):
        out = OllamaClient._wire_messages([{"role": "user", "content": "x", "images": ["QUJD"]}])
        self.assertEqual(out[0]["images"], ["QUJD"])

    def test_one_request_serves_both_probes(self):
        lc = LlamaCppClient("http://localhost:1", "m")
        props = {"chat_template": "x", "modalities": {"vision": True}}
        with mock.patch.object(lc._client, "request_json", return_value=props) as rq:
            lc.refresh_thinking_caps()
            self.assertIs(lc.supports_vision(), True)
        self.assertEqual(rq.call_count, 1)
        o = OllamaClient("http://localhost:1", "m")
        with mock.patch.object(o._client, "request_json", return_value={"capabilities": ["vision"]}) as rq:
            o.refresh_thinking_caps()
            self.assertIs(o.supports_vision(), True)
        self.assertEqual(rq.call_count, 1)

    def test_probes(self):
        o = OllamaClient("http://localhost:1", "m")
        with mock.patch.object(o._client, "request_json", return_value={"capabilities": ["completion", "vision"]}):
            self.assertIs(o.supports_vision(), True)
        o.forget_thinking_caps()
        with mock.patch.object(o._client, "request_json", return_value={"capabilities": ["completion"]}):
            self.assertIs(o.supports_vision(), False)
        o.forget_thinking_caps()
        with mock.patch.object(o._client, "request_json", return_value={}):
            self.assertIsNone(o.supports_vision())
        lc = LlamaCppClient("http://localhost:1", "m")
        with mock.patch.object(lc._client, "request_json", return_value={"modalities": {"vision": True}}):
            self.assertIs(lc.supports_vision(), True)
        lc.forget_thinking_caps()
        with mock.patch.object(lc._client, "request_json", side_effect=OSError("down")):
            self.assertIsNone(lc.supports_vision())


class Tools(_Home):
    def test_view_image_and_read_file_hint(self):
        (self.home / "ui.png").write_bytes(png(8, 2))
        (self.home / "a.txt").write_text("text")
        out = view_image("ui.png", workdir=self.home)
        self.assertTrue(out.startswith("Showing ui.png (8×2) to the user."))
        self.assertEqual(att.images_in(out)[0]["width"], 8)
        self.assertIn("not a PNG", view_image("a.txt", workdir=self.home))
        self.assertIn("ERROR", view_image("../outside.png", workdir=self.home))
        self.assertIn("view_image", read_file("ui.png", workdir=self.home))

    def test_view_image_svg(self):
        (self.home / "logo.svg").write_bytes(SVG)
        out = view_image("logo.svg", workdir=self.home)
        self.assertTrue(out.startswith("Showing logo.svg (SVG, 120×40) to the user."))
        self.assertTrue(att.images_in(out)[0]["ref"].endswith(".svg"))

    def test_sniff_svg(self):
        self.assertEqual(att.sniff_svg(SVG), (120, 40))
        self.assertEqual(att.sniff_svg(b'<svg width="64px" height="32" viewBox="0 0 9 9"/>'), (64, 32))
        self.assertEqual(att.sniff_svg(b"<svg><g/></svg>"), (0, 0))
        self.assertIsNone(att.sniff_svg(b"<html><svg/></html>"))
        self.assertIsNone(att.sniff_svg(png()))

    def test_registry_variant(self):
        tool = registry.get("view_image")
        seen = tool.schema_for(registry.ToolContext(role="chat", vision=None))
        blind = tool.schema_for(registry.ToolContext(role="chat", vision=False))
        self.assertIn("Look at an image", seen["function"]["description"])
        self.assertIn("can't see images", blind["function"]["description"])


class HeadlessAttach(_Home):
    def test_attach_files_join_the_prompt(self):
        import argparse
        from harness import main as main_mod
        (self.home / "ui.png").write_bytes(png())
        (self.home / "log.txt").write_text("boom")
        parser = argparse.ArgumentParser()
        with mock.patch.object(main_mod, "_stdin_to_attach", return_value=None):
            prompt = main_mod._headless_prompt(
                "why?", parser, [str(self.home / "ui.png"), str(self.home / "log.txt")])
        typed, files = att.split(prompt)
        self.assertEqual(typed, "why?")
        self.assertEqual([f["name"] for f in files], ["ui.png", "log.txt"])
        self.assertIn("ref", files[0])
        # --image-prep off (or the saved setting) reaches --attach.
        with mock.patch.object(att, "_normalize", side_effect=AssertionError("prepared")), \
                mock.patch.object(main_mod, "_stdin_to_attach", return_value=None):
            main_mod._headless_prompt("x", parser, [str(self.home / "ui.png")], prepare=False)
        args = argparse.Namespace(image_prep=None)
        session_mod.save_prefs(image_prep=False)
        self.assertIs(main_mod._image_prep(args, parser), False)
        self.assertIs(main_mod._image_prep(argparse.Namespace(image_prep="on"), parser), True)
        # -p - with nothing on stdin is fine when files are attached.
        with mock.patch.object(main_mod.sys, "stdin", io.StringIO("")):
            prompt = main_mod._headless_prompt("-", parser, [str(self.home / "ui.png")])
        self.assertEqual(len(att.images_in(prompt)), 1)
        with mock.patch.object(main_mod, "_stdin_to_attach", return_value=None), \
                mock.patch.object(parser, "error", side_effect=SystemExit(2)):
            with self.assertRaises(SystemExit):
                main_mod._headless_prompt("x", parser, [str(self.home / "nope.png")])


class WebImages(_Home):
    def setUp(self):
        super().setUp()
        self.client = VisionClient("http://fake", "fake")
        extra = [
            mock.patch.object(hmod, "make_client", lambda *a, **k: self.client),
            mock.patch.object(session_mod, "SESSION_DIR", self.home / "sessions"),
            mock.patch.object(session_mod, "_PREFS_PATH", self.home / "prefs.json"),
        ]
        for p in extra:
            p.start()
        self._patches += extra
        self.h = hmod.Harness(host="http://fake", model="fake", workdir=self.home)
        self.c = Controller(self.h)
        self.web = start_web_server(self.c, "127.0.0.1", 0, None)

    def tearDown(self):
        self.web.close()
        self.h.logger.close()
        super().tearDown()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.web.port, timeout=5)
        conn.request(method, path, body, {"Host": "127.0.0.1"} | (headers or {}))
        r = conn.getresponse()
        data = r.read()
        conn.close()
        return r, data

    def test_upload_serve_and_submit(self):
        r, body = self.request("POST", "/api/upload", png(), {
            "Content-Type": "application/octet-stream", "X-Filename": "shot.png"})
        got = json.loads(body)
        self.assertEqual((r.status, got["kind"], got["width"]), (200, "image", 4))
        r, data = self.request("GET", f"/api/image?ref={got['ref']}")
        self.assertEqual((r.status, r.getheader("Content-Type"), data), (200, "image/png", png()))
        r, _ = self.request("GET", "/api/image?ref=../prefs.json")
        self.assertEqual(r.status, 404)
        with mock.patch.object(self.c, "_run_bg") as run:
            r, _ = self.request("POST", "/api/submit", json.dumps(
                {"text": "hi", "attachments": [{"name": "shot.png", "ref": got["ref"]}]}),
                {"Content-Type": "application/json"})
        self.assertEqual(r.status, 200)
        self.assertEqual(att.images_in(run.call_args.args[1])[0]["ref"], got["ref"])
        r, _ = self.request("POST", "/api/submit", json.dumps(
            {"text": "hi", "attachments": [{"name": "gone.png", "ref": "0" * 32 + ".png"}]}),
            {"Content-Type": "application/json"})
        self.assertEqual(r.status, 422)

    def test_upload_follows_image_prep(self):
        with mock.patch.object(att, "_normalize", side_effect=AssertionError("prepared")):
            self.h.image_prep = False
            r, _ = self.request("POST", "/api/upload", png(), {
                "Content-Type": "application/octet-stream", "X-Filename": "shot.png"})
        self.assertEqual(r.status, 200)

    def test_svg_is_served_sandboxed(self):
        ref = att.store_svg("logo.svg", SVG)["ref"]
        r, data = self.request("GET", f"/api/image?ref={ref}")
        self.assertEqual((r.status, r.getheader("Content-Type"), data), (200, "image/svg+xml", SVG))
        self.assertIn("sandbox", r.getheader("Content-Security-Policy"))
        r, _ = self.request("GET", f"/api/image?ref={att.store_image('p.png', png())['ref']}")
        self.assertIsNone(r.getheader("Content-Security-Policy"))

    def test_state_says_whether_the_model_sees(self):
        _, body = self.request("GET", "/api/state")
        self.assertIs(json.loads(body)["status"]["vision"], True)


if __name__ == "__main__":
    unittest.main()

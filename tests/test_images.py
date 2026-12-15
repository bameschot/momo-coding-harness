"""Images for vision models: header sniffing, the content-addressed store, the
<image/> marker in message text, how the harness sends recent images (and stubs
old ones or all of them for a model that can't see), the adapters' wire
formats, the view_image tool, /attach and the web upload/serve routes.
"""
import base64
import http.client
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
        self._turns(5)
        users = [m for m in self.h._api_messages() if m["role"] == "user"]
        self.assertEqual([bool(m.get("images")) for m in users], [False, False, True, True, True])
        self.assertIn("[image: pic.png — no longer shown]", users[0]["content"])
        self.assertEqual(users[-1]["content"], "m4\n\n[image: pic.png]")
        # The stored history keeps its markers.
        self.assertIn("<image ", self.h.messages[-2]["content"])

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

    def test_view_image_offered_unless_vision_is_known_off(self):
        names = lambda: [t["function"]["name"] for t in self.h._current_tools()]  # noqa: E731
        self.assertIn("view_image", names())
        self.client.vision = None
        self.assertIn("view_image", names())
        self.client.vision = False
        self.assertNotIn("view_image", names())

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
        self.assertTrue(out.startswith("Showing ui.png (8×2)."))
        self.assertEqual(att.images_in(out)[0]["width"], 8)
        self.assertIn("not a PNG", view_image("a.txt", workdir=self.home))
        self.assertIn("ERROR", view_image("../outside.png", workdir=self.home))
        self.assertIn("view_image", read_file("ui.png", workdir=self.home))

    def test_registry_gate(self):
        tool = registry.get("view_image")
        self.assertIsNotNone(tool.schema_for(registry.ToolContext(role="chat", vision=None)))
        self.assertIsNone(tool.schema_for(registry.ToolContext(role="chat", vision=False)))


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

    def test_state_says_whether_the_model_sees(self):
        _, body = self.request("GET", "/api/state")
        self.assertIs(json.loads(body)["status"]["vision"], True)


if __name__ == "__main__":
    unittest.main()

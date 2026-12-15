"""The web UI's image features in a real (headless) browser (opt-in).

    MOMO_BROWSER_LIVE=1 MOMO_BROWSER_HOST=http://127.0.0.1:8080 \\
        .venv/bin/python -m pytest tests/test_web_browser_live.py -q

Needs Playwright and its Chromium (`pip install playwright`, then
`python -m playwright install chromium`) and a model server: llama.cpp by
default (MOMO_BROWSER_PROVIDER=ollama for Ollama, MOMO_BROWSER_MODEL to pick a
model).  The checks that ask the model something need one that reads images
(llama.cpp with --mmproj); with another they are skipped.

It starts momo --web-only on a free port with a temporary HOME and workspace,
and checks what the unit tests cannot: the browser's image preparation (scale
to 1568 px, EXIF rotation, WebP to PNG, all off with /image-prep off), paste
and drop, the chips and transcript thumbnails, the file drawer's previews,
pictures the model shows with view_image, and no console errors.  Set
MOMO_BROWSER_SHOTS=<dir> to keep a screenshot of each test.
"""
from __future__ import annotations

import base64
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
import zlib
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from harness.attachments import sniff_image  # noqa: E402

try:
    from playwright.sync_api import sync_playwright
except ImportError:          # the test is skipped
    sync_playwright = None

LIVE = os.environ.get("MOMO_BROWSER_LIVE") == "1" and sync_playwright is not None
HOST = os.environ.get("MOMO_BROWSER_HOST", "http://127.0.0.1:8080")
PROVIDER = os.environ.get("MOMO_BROWSER_PROVIDER", "llamacpp")


# ── fixtures ────────────────────────────────────────────────────────────────

def png(w: int, h: int, pixel) -> bytes:
    """An RGB PNG; pixel(x, y) -> (r, g, b)."""
    rows = b"".join(b"\0" + bytes(c for x in range(w) for c in pixel(x, y)) for y in range(h))

    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def blue_circle(x, y):
    return (32, 64, 220) if (x - 48) ** 2 + (y - 48) ** 2 < 30 ** 2 else (255, 255, 255)


LOGO_SVG = ('<svg xmlns="http://www.w3.org/2000/svg" width="200" height="80">'
            '<rect width="200" height="80" rx="12" fill="#1e7b6b"/>'
            '<text x="100" y="52" font-size="32" text-anchor="middle" fill="#fff">momo</text></svg>')


def exif_rotated(jpeg: bytes, orientation: int = 6) -> bytes:
    """The JPEG with an EXIF segment saying how to turn it (6: 90° clockwise)."""
    tiff = (b"MM\x00*\x00\x00\x00\x08" + struct.pack(">H", 1)
            + struct.pack(">HHIHH", 0x0112, 3, 1, orientation, 0) + struct.pack(">I", 0))
    body = b"Exif\x00\x00" + tiff
    return jpeg[:2] + b"\xff\xe1" + struct.pack(">H", len(body) + 2) + body + jpeg[2:]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipUnless(LIVE, "set MOMO_BROWSER_LIVE=1, with Playwright and its Chromium installed")
class WebImagesInABrowser(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls.home, cls.ws, cls.files = tmp / "home", tmp / "ws", tmp / "files"
        for d in (cls.home, cls.ws / "assets", cls.files):
            d.mkdir(parents=True)
        (cls.ws / "assets" / "photo.png").write_bytes(png(96, 96, blue_circle))
        (cls.ws / "assets" / "logo.svg").write_text(LOGO_SVG)
        (cls.files / "red.png").write_bytes(png(64, 64, lambda x, y: (220, 30, 30)))
        cls.store = cls.home / ".momo-harness" / "images"
        cls.port = free_port()
        cls.base = f"http://127.0.0.1:{cls.port}"
        cmd = [sys.executable, str(REPO / "momo-coding-harness.py"), "--provider", PROVIDER,
               "--host", HOST, "--workspace", str(cls.ws), "--mode", "chat", "--web-only",
               "--web-port", str(cls.port), "--think", "off", "--fresh"]
        if os.environ.get("MOMO_BROWSER_MODEL"):
            cmd += ["--model", os.environ["MOMO_BROWSER_MODEL"]]
        cls.log = open(tmp / "momo.log", "w")
        cls.server = subprocess.Popen(cmd, cwd=REPO, env={**os.environ, "HOME": str(cls.home)},
                                      stdout=cls.log, stderr=subprocess.STDOUT)
        try:
            cls._wait_up()
            cls.pw = sync_playwright().start()
            cls.browser = cls.pw.chromium.launch()
            cls._make_test_pictures()
        except BaseException:
            cls._stop()
            raise

    @classmethod
    def tearDownClass(cls):
        cls._stop()

    @classmethod
    def _stop(cls):
        for close in (lambda: cls.browser.close(), lambda: cls.pw.stop()):
            try:
                close()
            except Exception:
                pass
        cls.server.terminate()
        try:
            cls.server.wait(10)
        except subprocess.TimeoutExpired:
            cls.server.kill()
        cls.log.close()
        cls._tmp.cleanup()

    @classmethod
    def _wait_up(cls):
        end = time.time() + 60
        while time.time() < end:
            if cls.server.poll() is not None:
                raise RuntimeError(f"momo exited: {Path(cls.log.name).read_text()[-2000:]}")
            try:
                cls.state()
                return
            except OSError:
                time.sleep(0.5)
        raise RuntimeError("momo's web server did not come up")

    @classmethod
    def state(cls) -> dict:
        with urllib.request.urlopen(f"{cls.base}/api/state", timeout=5) as r:
            return json.load(r)

    @classmethod
    def _make_test_pictures(cls):
        """A 3000×2000 JPEG (left red, right blue) marked "turn 90°", and a WebP:
        made by Chromium, so they are real files of each format."""
        page = cls.browser.new_page()
        jpeg, webp = page.evaluate("""() => {
          const c = document.createElement("canvas"); c.width = 3000; c.height = 2000;
          const g = c.getContext("2d");
          g.fillStyle = "#d22"; g.fillRect(0, 0, 1500, 2000);
          g.fillStyle = "#23d"; g.fillRect(1500, 0, 1500, 2000);
          const w = document.createElement("canvas"); w.width = 800; w.height = 600;
          const h = w.getContext("2d"); h.fillStyle = "#2a2"; h.fillRect(0, 0, 800, 600);
          h.fillStyle = "#fff"; h.beginPath(); h.arc(400, 300, 200, 0, 7); h.fill();
          return [c.toDataURL("image/jpeg", 0.9), w.toDataURL("image/webp", 0.9)]
            .map((u) => u.split(",")[1]);
        }""")
        page.close()
        cls.photo = cls.files / "phone-photo.jpg"
        cls.photo.write_bytes(exif_rotated(base64.b64decode(jpeg)))
        cls.webp = cls.files / "green-dot.webp"
        cls.webp.write_bytes(base64.b64decode(webp))
        assert cls.webp.read_bytes()[8:12] == b"WEBP", "this Chromium made no WebP"

    # ── per test ────────────────────────────────────────────────────────────

    def setUp(self):
        self.errors: list[str] = []
        self.page = self.browser.new_page(viewport={"width": 1280, "height": 900})
        self.page.on("console", lambda m: m.type == "error" and self.errors.append(m.text))
        self.page.on("pageerror", lambda e: self.errors.append(f"pageerror: {e}"))
        self.page.goto(self.base + "/")
        self.page.wait_for_selector("#input")
        self.page.wait_for_timeout(500)

    def tearDown(self):
        shots = os.environ.get("MOMO_BROWSER_SHOTS")
        if shots:
            Path(shots).mkdir(parents=True, exist_ok=True)
            self.page.screenshot(path=str(Path(shots) / f"{self._testMethodName}.png"))
        self.clear_chips()
        self.page.close()
        self.assertEqual(self.errors, [], "console errors")

    def stored(self) -> list[Path]:
        """Every image in the store.  Not only the new ones: the store keeps a
        picture once, so one an earlier test stored is not stored again."""
        return list(self.store.glob("*"))

    def attach(self, *paths: Path) -> list[Path]:
        """Pick files with the attach button; then the stored images."""
        self.page.set_input_files("#file-input", [str(p) for p in paths])
        self.page.wait_for_function(
            f"document.querySelectorAll('#attachments .att.ready').length >= {len(paths)}",
            timeout=30000)
        return self.stored()

    def clear_chips(self):
        chip_x = self.page.locator("#attachments .att-x")
        while chip_x.count():
            chip_x.first.click()

    def command(self, text: str):
        self.page.fill("#input", text)
        self.page.press("#input", "Enter")
        self.page.wait_for_timeout(1000)

    def send_and_wait(self, text: str, timeout: float = 300):
        self.page.fill("#input", text)
        self.page.press("#input", "Enter")
        time.sleep(1)
        end = time.time() + timeout
        while self.state()["busy"]:
            self.assertLess(time.time(), end, "the turn did not finish")
            time.sleep(0.5)
        self.page.wait_for_timeout(500)

    def needs_vision(self):
        if self.state()["status"].get("vision") is not True:
            self.skipTest("the model server does not read images (llama.cpp: start it with --mmproj)")

    def loaded(self, selector: str) -> list[bool]:
        return self.page.evaluate(
            f"[...document.querySelectorAll({json.dumps(selector)})]"
            ".map((i) => i.complete && i.naturalWidth > 0)")

    # ── the tests ───────────────────────────────────────────────────────────

    def test_upload_scales_turns_and_converts(self):
        kinds = [sniff_image(f.read_bytes()) for f in self.attach(self.photo, self.webp)]
        # The photo: no edge over 1568, and upright (its EXIF said turn 90°).
        self.assertIn(("jpg", 1045, 1568), kinds)
        # The WebP: stored as a PNG, and the chip renamed.
        self.assertIn(("png", 800, 600), kinds)
        chips = self.page.locator("#attachments .att").all_inner_texts()
        self.assertTrue(any("green-dot.png" in c and "800×600" in c and "tokens" in c for c in chips),
                        chips)
        self.assertEqual(self.loaded("#attachments .att-thumb img"), [True, True])

    def test_image_prep_off_keeps_the_files_as_they_are(self):
        self.command("/image-prep off")
        try:
            self.assertIs(self.state()["status"]["image_prep"], False)
            self.assertFalse(self.page.evaluate(
                "document.querySelector('input[data-setting=image_prep]').checked"))
            data = {f.read_bytes() for f in self.attach(self.photo, self.webp)}
            self.assertIn(self.photo.read_bytes(), data)
            self.assertIn(self.webp.read_bytes(), data)
        finally:
            self.command("/image-prep on")
        self.assertIs(self.state()["status"]["image_prep"], True)

    def test_paste_and_drop(self):
        red = base64.b64encode((self.files / "red.png").read_bytes()).decode()
        self.page.evaluate("""(b64) => {
          const dt = new DataTransfer();
          dt.items.add(new File([Uint8Array.from(atob(b64), (c) => c.charCodeAt(0))],
                                "image.png", { type: "image/png" }));
          document.querySelector("#input").dispatchEvent(
            new ClipboardEvent("paste", { clipboardData: dt, bubbles: true, cancelable: true }));
        }""", red)
        self.page.wait_for_function("document.querySelectorAll('#attachments .att.ready').length === 1")
        self.assertRegex(self.page.locator("#attachments .att").first.inner_text(), r"^pasted-\d{6}\.png")
        self.page.evaluate("""(b64) => {
          const dt = new DataTransfer();
          dt.items.add(new File([Uint8Array.from(atob(b64), (c) => c.charCodeAt(0))],
                                "dropped.png", { type: "image/png" }));
          document.dispatchEvent(new DragEvent("drop", { dataTransfer: dt, bubbles: true, cancelable: true }));
        }""", red)
        self.page.wait_for_function("document.querySelectorAll('#attachments .att.ready').length === 2")
        self.assertIn("dropped.png", self.page.locator("#attachments").inner_text())

    def test_file_drawer_previews_images(self):
        self.page.click("#files-btn")
        for name, selector in (("logo.svg", ".preview-md img.preview-svg"),
                               ("photo.png", "#preview-image img")):
            self.page.fill("#files-search", name)
            row = f"#files-results .tree-row:has-text('{name}')"
            self.page.wait_for_selector(row)
            self.page.click(row)
            self.page.wait_for_function(
                f"(() => {{ const i = document.querySelector({json.dumps(selector)});"
                " return !!i && i.complete && i.naturalWidth > 0 && !i.closest('[hidden]'); })()",
                timeout=5000)
            self.page.click("#preview-back")

    def test_attached_images_reach_the_model(self):
        self.needs_vision()
        self.attach(self.photo, self.webp)
        self.send_and_wait("Briefly: what colors do you see in each picture?")
        self.assertEqual(self.loaded(".msg.user .img-thumb img")[-2:], [True, True])
        reply = self.page.locator(".msg.assistant").last.inner_text().lower()
        self.assertTrue(("red" in reply or "blue" in reply) and "green" in reply, reply)
        # It looked at them in the message, not with view_image on their names.
        self.assertNotIn("not found", reply)

    def test_model_shows_workspace_images(self):
        self.needs_vision()
        self.send_and_wait("Use view_image to show me assets/logo.svg and assets/photo.png.")
        shown = self.page.evaluate("[...document.querySelectorAll('.msg.shown-images img')]"
                                   ".map((i) => [i.alt, i.complete && i.naturalWidth > 0])")
        said = self.page.locator("#transcript").inner_text()[-1500:]
        self.assertIn(["assets/logo.svg", True], shown, said)
        self.assertIn(["assets/photo.png", True], shown, said)


if __name__ == "__main__":
    unittest.main()

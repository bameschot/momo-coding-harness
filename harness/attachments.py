"""File attachments: turn an uploaded file into something the model can read.

Text-based files (source, JSON, CSV, XML, Markdown, logs, ...) are decoded as
text; PDFs are converted with pypdf (optional dependency).  Attachments travel
inside the user message as <attachment> blocks so the model sees the content,
while frontends show a compact one-line summary instead of the whole file.

Images (PNG, JPEG, GIF, WebP) are kept once in a content-addressed store under
~/.momo-harness/images and travel as an <image name= ref= width= height=/>
marker in the message text; the harness turns the markers of recent turns into
the request's `images` field (see expand()), for models that can see.
"""
from __future__ import annotations

import base64
import hashlib
import io
import logging
import os
import re
import struct
from dataclasses import dataclass
from pathlib import Path

from .paths import momo_home

MAX_UPLOAD_BYTES = 25_000_000   # raw upload size (PDFs can be large)
MAX_TEXT_CHARS   = 1_000_000    # extracted text kept per file

_ATTACH_OPEN = re.compile(r'<attachment name="([^"]*)" chars="(\d+)">\n')
_ATTACH_CLOSE = "\n</attachment>"

MAX_IMAGE_BYTES = 20_000_000    # an image kept in the store
MAX_IMAGE_EDGE = 1568           # longer edges are scaled down when Pillow is installed
IMAGE_EXTS = ("png", "jpg", "gif", "webp", "svg")
IMAGE_MIME = {"png": "image/png", "jpg": "image/jpeg", "gif": "image/gif", "webp": "image/webp",
              "svg": "image/svg+xml"}
# SVG is kept to show the user (view_image); vision models take raster images
# only, so an SVG is never sent as a picture.
_REF = r"[0-9a-f]{32}\.(?:png|jpg|gif|webp|svg)"
_SVG_HEAD = re.compile(r"\A\s*(?:<\?xml[^>]*>\s*)?(?:(?:<!--.*?-->|<!DOCTYPE[^>]*>)\s*)*<svg[\s>/]",
                       re.S | re.I)
_SVG_TAG = re.compile(r"<svg\b[^>]*>", re.S | re.I)
REF_RE = re.compile(rf"^{_REF}$")
_IMAGE_TAG = re.compile(rf'<image name="([^"]*)" ref="({_REF})" width="(\d+)" height="(\d+)"/>')


# pypdf reports font/encoding quirks through `logging`. With no handler those land
# on stderr, which would scribble over the curses TUI — swallow them here.
_pypdf_log = logging.getLogger("pypdf")
_pypdf_log.addHandler(logging.NullHandler())
_pypdf_log.propagate = False


class AttachmentError(ValueError):
    """The file cannot be turned into text (binary, empty PDF, ...)."""


@dataclass
class Extracted:
    name: str
    text: str
    kind: str              # "text" | "pdf" | "image"
    pages: int | None = None
    truncated: bool = False
    ref: str = ""          # images: the file in the image store
    width: int = 0
    height: int = 0

    def attachment(self) -> dict:
        """What compose() takes for this file."""
        if self.kind == "image":
            return {"name": self.name, "ref": self.ref, "width": self.width, "height": self.height}
        return {"name": self.name, "text": self.text}


def extract(name: str, data: bytes, prepare: bool = True) -> Extracted:
    """Convert raw file bytes to text, or store an image (`prepare`: see
    store_image); raise AttachmentError when neither works."""
    if not data:
        raise AttachmentError(f"{name} is empty")
    if sniff_image(data) is not None:
        img = store_image(name, data, prepare)
        return Extracted(name=name, text="", kind="image", ref=img["ref"],
                         width=img["width"], height=img["height"])
    if name.lower().endswith(".pdf") or data[:5] == b"%PDF-":
        text, pages = _pdf_text(name, data)
        kind = "pdf"
    else:
        text, pages = _decode_text(name, data), None
        kind = "text"
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    truncated = len(text) > MAX_TEXT_CHARS
    if truncated:
        text = text[:MAX_TEXT_CHARS] + f"\n... (truncated after {MAX_TEXT_CHARS:,} characters)"
    return Extracted(name=name, text=text, kind=kind, pages=pages, truncated=truncated)


def _decode_text(name: str, data: bytes) -> str:
    # BOM-marked UTF-16/32 first; then UTF-8; then reject anything binary.
    for bom, enc in ((b"\xff\xfe\x00\x00", "utf-32"), (b"\x00\x00\xfe\xff", "utf-32"),
                     (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16")):
        if data.startswith(bom):
            return data.decode(enc, errors="replace")
    if b"\x00" in data[:8192]:
        raise AttachmentError(f"{name} looks like a binary file — only text-based files, PDFs "
                              "and PNG/JPEG/GIF/WebP images are supported")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def _pdf_text(name: str, data: bytes) -> tuple[str, int]:
    try:
        from pypdf import PdfReader
    except ImportError:
        raise AttachmentError("PDF support needs the 'pypdf' package: pip install pypdf") from None
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            try:
                reader.decrypt("")  # many "protected" PDFs only restrict editing
            except Exception:
                raise AttachmentError(f"{name} is password-protected") from None
        parts = []
        for i, page in enumerate(reader.pages, 1):
            page_text = (page.extract_text() or "").strip()
            if page_text:
                parts.append(f"[page {i}]\n{page_text}")
    except AttachmentError:
        raise
    except Exception as e:
        raise AttachmentError(f"could not read {name} as a PDF: {e}") from None
    if not parts:
        raise AttachmentError(f"{name} contains no extractable text (it may be a scanned image)")
    return "\n\n".join(parts), len(reader.pages)


# ── images ────────────────────────────────────────────────────────────────────

def sniff_image(data: bytes) -> tuple[str, int, int] | None:
    """(ext, width, height) for a PNG, JPEG, GIF or WebP, read from its header;
    None for anything else (or a header too broken to give a size)."""
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
            w, h = struct.unpack(">II", data[16:24])
            return ("png", w, h) if w and h else None
        if data[:6] in (b"GIF87a", b"GIF89a"):
            w, h = struct.unpack("<HH", data[6:10])
            return ("gif", w, h) if w and h else None
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return _webp_size(data)
        if data[:3] == b"\xff\xd8\xff":
            return _jpeg_size(data)
    except (struct.error, IndexError):
        return None
    return None


def _webp_size(data: bytes) -> tuple[str, int, int] | None:
    chunk = data[12:16]
    if chunk == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
        w, h = struct.unpack("<HH", data[26:30])
        w, h = w & 0x3FFF, h & 0x3FFF
    elif chunk == b"VP8L" and data[20:21] == b"\x2f":
        bits = int.from_bytes(data[21:25], "little")
        w, h = (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    elif chunk == b"VP8X":
        w = int.from_bytes(data[24:27], "little") + 1
        h = int.from_bytes(data[27:30], "little") + 1
    else:
        return None
    return ("webp", w, h) if w and h else None


def _jpeg_size(data: bytes) -> tuple[str, int, int] | None:
    """The size in the first start-of-frame segment."""
    i, n = 2, len(data)
    while i + 4 <= n:
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker == 0xFF:              # fill byte
            i += 1
            continue
        if marker in (0x01, 0xD8) or 0xD0 <= marker <= 0xD7:
            i += 2                      # no length field
            continue
        seg = struct.unpack(">H", data[i + 2:i + 4])[0]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            h, w = struct.unpack(">HH", data[i + 5:i + 9])
            return ("jpg", w, h) if w and h else None
        if marker == 0xDA or seg < 2:   # image data before any frame header
            return None
        i += 2 + seg
    return None


def sniff_svg(data: bytes) -> tuple[int, int] | None:
    """(width, height) of an SVG document, from its width/height attributes or
    its viewBox (0 when it gives neither); None when the bytes are not an SVG."""
    head = data[:8192].decode("utf-8", errors="ignore").lstrip("\ufeff")
    if not _SVG_HEAD.match(head):
        return None
    tag = _SVG_TAG.search(head)
    attrs = tag.group(0) if tag else ""

    def num(attr: str) -> int:
        m = re.search(rf'\b{attr}\s*=\s*["\']\s*([\d.]+)\s*(?:px)?\s*["\']', attrs)
        return int(float(m.group(1))) if m else 0

    w, h = num("width"), num("height")
    if not (w and h):
        vb = re.search(r'\bviewBox\s*=\s*["\']\s*[-\d.]+[\s,]+[-\d.]+[\s,]+([\d.]+)[\s,]+([\d.]+)', attrs)
        if vb:
            w, h = int(float(vb.group(1))), int(float(vb.group(2)))
    return w, h


def is_svg_ref(ref: str) -> bool:
    return ref.endswith(".svg")


def image_dir() -> Path:
    return momo_home() / "images"


def _normalize(data: bytes, ext: str) -> tuple[bytes, str]:
    """With Pillow installed: the picture upright (a phone photo's EXIF
    rotation applied, which model servers ignore), WebP as PNG (llama.cpp's
    decoder can't read WebP), and no edge longer than MAX_IMAGE_EDGE.  The
    bytes are kept as they are when none of that applies, without Pillow, or
    if it fails."""
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return data, ext
    try:
        with Image.open(io.BytesIO(data)) as im:
            rotated = im.getexif().get(0x0112, 1) not in (None, 1)   # Orientation
            big = max(im.size) > MAX_IMAGE_EDGE
            if not (rotated or big or ext == "webp"):
                return data, ext
            out_im = ImageOps.exif_transpose(im) if rotated else im
            if big:
                out_im = out_im.copy() if out_im is im else out_im
                out_im.thumbnail((MAX_IMAGE_EDGE, MAX_IMAGE_EDGE))
            out = io.BytesIO()
            if ext == "jpg":
                out_im.convert("RGB").save(out, "JPEG", quality=90)
            else:                       # a GIF keeps its first frame
                out_im.save(out, "PNG")
                ext = "png"
            return out.getvalue(), ext
    except Exception:
        return data, ext


def store_image(name: str, data: bytes, prepare: bool = True) -> dict:
    """Keep an image in the store: {name, ref, width, height}.  The ref is a
    hash of the bytes, so the same picture is stored once.  `prepare`
    (/image-prep): scale, turn upright and convert it first (_normalize);
    off: store the bytes as they are."""
    if sniff_image(data) is None:
        raise AttachmentError(f"{name} is not a PNG, JPEG, GIF or WebP image")
    if len(data) > MAX_UPLOAD_BYTES:
        raise AttachmentError(f"{name} is too large ({len(data) / 1e6:.1f} MB, "
                              f"max {MAX_UPLOAD_BYTES // 1_000_000} MB)")
    ext = sniff_image(data)[0]
    if prepare:
        data, ext = _normalize(data, ext)
    if len(data) > MAX_IMAGE_BYTES:     # checked after scaling down, which may fix it
        hint = ("with Pillow installed large pictures are scaled down" if prepare
                else "/image-prep on scales large pictures down, with Pillow installed")
        raise AttachmentError(f"{name} is too large for an image ({len(data) / 1e6:.1f} MB, "
                              f"max {MAX_IMAGE_BYTES // 1_000_000} MB; {hint})")
    _, w, h = sniff_image(data)
    return {"name": one_line(name), "ref": _put(data, ext), "width": w, "height": h}


def store_svg(name: str, data: bytes) -> dict:
    """Keep an SVG in the store, to show the user: {name, ref, width, height}."""
    size = sniff_svg(data)
    if size is None:
        raise AttachmentError(f"{name} is not an SVG image")
    if len(data) > MAX_IMAGE_BYTES:
        raise AttachmentError(f"{name} is too large for an image ({len(data) / 1e6:.1f} MB)")
    return {"name": one_line(name), "ref": _put(data, "svg"), "width": size[0], "height": size[1]}


def _put(data: bytes, ext: str) -> str:
    """Write bytes to the store under a hash of them; the ref."""
    ref = f"{hashlib.sha256(data).hexdigest()[:32]}.{ext}"
    path = image_dir() / ref
    if path.exists():
        try:
            os.utime(path)          # in use again: prune_images' grace period restarts
        except OSError:
            pass
    else:
        from .session import atomic_write
        atomic_write(path, data, private_dir=True)
    return ref


_PRUNE_GRACE_S = 24 * 3600    # an image younger than this is kept: a chip may not be sent yet
_REF_IN_TEXT = re.compile(_REF)


def prune_images(session_files: list[Path], keep: set[str] = frozenset()) -> int:
    """Delete stored images no saved session refers to (their files are
    searched as text, compacted history included) and that are older than a
    day; `keep` adds refs in use now.  Returns how many were deleted."""
    folder = image_dir()
    try:
        stored = [f for f in folder.iterdir() if REF_RE.match(f.name)]
    except OSError:
        return 0
    if not stored:
        return 0
    used = set(keep)
    for path in session_files:
        try:
            used.update(_REF_IN_TEXT.findall(path.read_text(encoding="utf-8", errors="ignore")))
        except OSError:
            return 0        # unsure what is in use: delete nothing
    import time
    cutoff = time.time() - _PRUNE_GRACE_S
    gone = 0
    for f in stored:
        try:
            if f.name not in used and f.stat().st_mtime < cutoff:
                f.unlink()
                gone += 1
        except OSError:
            pass
    return gone


def load_image(ref: str) -> bytes | None:
    """A stored image's bytes, or None (unknown ref, or the file is gone)."""
    if not REF_RE.match(ref or ""):
        return None
    try:
        return (image_dir() / ref).read_bytes()
    except OSError:
        return None


def stored_image(name: str, ref: str) -> dict | None:
    """{name, ref, width, height} for an image already in the store (its size
    read from the file, not taken from a client); None when there is none."""
    data = load_image(ref)
    if data is None:
        return None
    if is_svg_ref(ref):
        size = sniff_svg(data)
        return None if size is None else {"name": name, "ref": ref, "width": size[0], "height": size[1]}
    info = sniff_image(data)
    if info is None:
        return None
    return {"name": name, "ref": ref, "width": info[1], "height": info[2]}


def image_b64(ref: str) -> str | None:
    data = load_image(ref)
    return base64.b64encode(data).decode("ascii") if data is not None else None


def image_tokens(width: int, height: int) -> int:
    """A rough estimate of what one image costs in context (models differ
    widely: fixed-size tiles or patches of the scaled-down picture)."""
    return max(256, min(1600, int(width) * int(height) // 750))


def one_line(name: str) -> str:
    """A file name as one line: a newline (an upload's own name may hold one)
    would break the '🖼 name (W×H)' line frontends match."""
    return " ".join(str(name).split()) or "image"


def image_marker(img: dict) -> str:
    return (f'<image name="{_attr(one_line(img.get("name") or "image"))}" ref="{img["ref"]}" '
            f'width="{int(img.get("width") or 0)}" height="{int(img.get("height") or 0)}"/>')


def images_in(text: str) -> list[dict]:
    """The image markers in a message (not those quoted inside an attachment)."""
    return [p for p in _parse(text or "") if isinstance(p, dict) and "ref" in p]


def sendable(img: dict) -> bool:
    """Whether a marker's image can go to a vision model (SVG cannot)."""
    return not is_svg_ref(img["ref"])


def expand(text: str, send: bool, why: str = "",
           skip: set | frozenset = frozenset()) -> tuple[str, list[dict]]:
    """A message for the model: each image marker becomes "[image: name]" and,
    with `send`, its image is returned to go along ({name, ref, ext, data:
    base64}).  Without `send` (or when the file is gone, or its ref is in
    `skip`: the server could not read it) the line says why the picture is not
    there."""
    out: list[str] = []
    images: list[dict] = []
    for p in _parse(text or ""):
        if isinstance(p, str):
            out.append(p)
        elif "ref" in p and is_svg_ref(p["ref"]):
            out.append(f"[image: {p['name']} — an SVG, shown to the user; read_file reads its source]")
        elif "ref" in p and p["ref"] in skip:
            out.append(f"[image: {p['name']} — the model server could not read it]")
        elif "ref" in p:
            data = image_b64(p["ref"]) if send else None
            if data is not None:
                images.append({"name": p["name"], "ref": p["ref"],
                               "ext": p["ref"].rsplit(".", 1)[-1], "data": data})
                out.append(f"[image: {p['name']}]")
            else:
                note = why if not send else "file missing"
                out.append(f"[image: {p['name']} — {note}]" if note else f"[image: {p['name']}]")
        else:
            out.append(_block(p))
    return "".join(out), images


def _block(att: dict) -> str:
    body = att["text"]
    return f'<attachment name="{_attr(att["name"])}" chars="{len(body)}">\n{body}\n</attachment>'


def _attr(s: str) -> str:
    return s.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")


def compose(text: str, attachments: list[dict]) -> str:
    """Build the model-facing message: typed text followed by attachment blocks."""
    blocks = [text.strip()] if text.strip() else []
    for att in attachments:
        if att.get("ref"):
            blocks.append(image_marker(att))
            continue
        body = str(att.get("text") or "")
        blocks.append(f'<attachment name="{_attr(str(att.get("name") or "file"))}" '
                      f'chars="{len(body)}">\n{body}\n</attachment>')
    return "\n\n".join(blocks)


def _unattr(s: str) -> str:
    return s.replace("&quot;", '"').replace("&lt;", "<").replace("&amp;", "&")


def _parse(text: str) -> list[str | dict]:
    """A stored message as its pieces: typed text (str), attachment blocks
    ({name, text}) and image markers ({name, ref, width, height}).  The block's
    chars="N" gives the exact body length, so file content that itself contains
    '</attachment>' (or an image marker) cannot end a block early or show as an
    image; an ill-formed block is left as text."""
    pieces: list[str | dict] = []
    pos = 0
    while True:
        m = _ATTACH_OPEN.search(text, pos)
        im = _IMAGE_TAG.search(text, pos, m.start() if m else len(text))
        if im:
            pieces.append(text[pos:im.start()])
            pieces.append({"name": _unattr(im.group(1)), "ref": im.group(2),
                           "width": int(im.group(3)), "height": int(im.group(4))})
            pos = im.end()
            continue
        if not m:
            break
        end = m.end() + int(m.group(2))
        if not text.startswith(_ATTACH_CLOSE, end):
            pieces.append(text[pos:m.end()])
            pos = m.end()
            continue
        pieces.append(text[pos:m.start()])
        pieces.append({"name": _unattr(m.group(1)), "text": text[m.end():end]})
        pos = end + len(_ATTACH_CLOSE)
    pieces.append(text[pos:])
    return pieces


def split(text: str) -> tuple[str, list[dict]]:
    """Inverse of compose(): (typed text, [{name, text} or {name, ref, width, height}])
    from a stored message."""
    pieces = _parse(text)
    typed = "".join(p for p in pieces if isinstance(p, str))
    return typed.strip(), [p for p in pieces if isinstance(p, dict)]


def _summary(p: dict) -> str:
    if "ref" in p:
        return f"🖼 {p['name']} ({p['width']}×{p['height']})"
    return f"📎 {p['name']} ({len(p['text']):,} chars)"


def summarize(text: str) -> str:
    """Replace attachment blocks with a one-line '📎 name (N chars)' and image
    markers with '🖼 name (W×H)', for display."""
    return "".join(p if isinstance(p, str) else _summary(p) for p in _parse(text))

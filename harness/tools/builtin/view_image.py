"""view_image: show a picture from the workspace (a screenshot, a diagram, a
logo, a chart the model just made) to the user, in the chat, and, to a model
that reads images, to the model as well.  The image goes into the image store
and its marker into the result: the harness sends the picture with the tool
result to a vision model (attachments.expand) and shows it in the web UI
(ImageEvent).  SVG is shown to the user only: vision models take raster images."""
from __future__ import annotations

from pathlib import Path

from ... import attachments as attach_mod
from ..common import MAX_READ_BYTES, safe_path
from ..registry import ALL_ROLES, Tool, ToolContext, tool_schema

_PARAMS = {"path": {"type": "string", "description": "Image file, relative to the workspace"}}

# A model known not to read images can still show one to the user.
_BLIND = tool_schema("view_image",
    "Show an image file from the workspace (PNG, JPEG, GIF, WebP or SVG) to the user, "
    "in the chat. You can't see images yourself: you get only its name and size.",
    _PARAMS, ["path"])


def _attached(path: str, names) -> str | None:
    """The note for a path that names an image the user attached (it lives in
    the message, not the workspace), or None."""
    hit = next((n for n in names or () if path in (n, Path(n).name)), None)
    if hit is None:
        return None
    return (f"{hit} is not a file in the workspace: it is an image the user attached to their "
            f"message, already in your input there — look at it in that message. If it shows "
            f"as '[image: {hit} — no longer shown]', ask the user to attach it again.")


def view_image(path: str, *, workdir: Path, image_prep: bool = True,
               attached_images: tuple = ()) -> str:
    p = safe_path(path, workdir)
    if isinstance(p, str):
        return p
    if p.is_dir():
        return f"ERROR: {path} is a directory — use list_directory to see what it contains"
    try:
        size = p.stat().st_size
        if size > MAX_READ_BYTES:
            return f"ERROR: {path} is {size:,} bytes, too large to view"
        data = p.read_bytes()
    except FileNotFoundError:
        return _attached(path, attached_images) or f"ERROR: file not found: {path}"
    except OSError as e:
        return f"ERROR: {e}"
    try:
        if attach_mod.sniff_image(data) is not None:
            img = attach_mod.store_image(path, data, image_prep)
            kind = ""
        elif attach_mod.sniff_svg(data) is not None:
            img = attach_mod.store_svg(path, data)
            kind = "SVG, "
        else:
            return (f"ERROR: {path} is not a PNG, JPEG, GIF, WebP or SVG image — read text "
                    f"files with read_file")
    except attach_mod.AttachmentError as e:
        return f"ERROR: {e}"
    size_txt = f"{img['width']}×{img['height']}" if img["width"] else "size not given"
    return (f"Showing {path} ({kind}{size_txt}) to the user.\n{attach_mod.image_marker(img)}")


def _variant(ctx: ToolContext) -> str:
    return "blind" if ctx.vision is False else ""


TOOL = Tool(
    tool_schema("view_image",
        "Look at an image file in the workspace (PNG, JPEG, GIF, WebP or SVG): a screenshot, "
        "diagram, mockup or a chart you made. It is shown to the user in the chat, and to "
        "you with the result (an SVG to the user only: read_file reads its source).",
        # Not here: "images the user attached are already in your input, don't call
        # this for them".  Gemma 4 E4B then often skipped view_image altogether
        # (3 of 6 browser runs vs 0 of 6); _attached answers the mistake instead.
        _PARAMS, ["path"]),
    run=view_image, order=135, group="files", modes=ALL_ROLES, keeps_green=True,
    variants={"blind": _BLIND}, select=_variant, example={"path": "docs/screenshot.png"},
    # A short, fixed result whose last line is the image marker: /tool-result
    # must not cut it, or the picture is silently lost.
    windows_itself=lambda ctx: True, inject=("image_prep", "attached_images"))

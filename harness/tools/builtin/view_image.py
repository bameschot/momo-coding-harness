"""view_image: show the model a picture from the workspace (a screenshot, a
diagram, a UI mockup).  The image goes into the image store and its marker into
the result; the harness sends the picture with the tool result to a model that
reads images (attachments.expand)."""
from __future__ import annotations

from pathlib import Path

from ... import attachments as attach_mod
from ..common import MAX_READ_BYTES, safe_path
from ..registry import ALL_ROLES, Tool, tool_schema


def view_image(path: str, *, workdir: Path) -> str:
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
        return f"ERROR: file not found: {path}"
    except OSError as e:
        return f"ERROR: {e}"
    if attach_mod.sniff_image(data) is None:
        return (f"ERROR: {path} is not a PNG, JPEG, GIF or WebP image — read text files "
                f"(including SVG) with read_file")
    try:
        img = attach_mod.store_image(path, data)
    except attach_mod.AttachmentError as e:
        return f"ERROR: {e}"
    return f"Showing {path} ({img['width']}×{img['height']}).\n{attach_mod.image_marker(img)}"


TOOL = Tool(
    tool_schema("view_image",
        "Look at an image file in the workspace (PNG, JPEG, GIF or WebP): a screenshot, "
        "diagram or mockup. The picture is shown to you with the result.",
        {"path": {"type": "string", "description": "Image file, relative to the workspace"}},
        ["path"]),
    run=view_image, order=135, group="files", modes=ALL_ROLES, keeps_green=True,
    needs_vision=True, example={"path": "docs/screenshot.png"})

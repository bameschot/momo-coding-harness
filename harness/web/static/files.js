// The workspace drawer: a lazily loaded file tree, and a preview with
// highlighting (Markdown rendered) from which a file is attached or its path inserted.

import { $, copyText, el, emptyState, flash, formatSize, icon, loadJSON, makeResizable, saveJSON, toast } from "./dom.js";
import { esc, highlight, langFromPath } from "./highlight.js";
import { addCopyButtons, renderMarkdown } from "./markdown.js";

// What app.js supplies: attach a file ({name, text, chars, pages, truncated,
// kind}), insert a path into the input box, and open the (left) drawer slot.
const hooks = { attach: () => {}, insertPath: () => {}, open: () => true };

async function loadDir(path, container) {
  container.replaceChildren(el("div", "muted small", "Loading…"));
  let data;
  try {
    const r = await fetch(`api/files?path=${encodeURIComponent(path)}&hidden=${$("#files-hidden").checked ? 1 : 0}`);
    data = await r.json();
    if (!r.ok) throw new Error(data.error);
  } catch (e) { container.replaceChildren(el("div", "muted small", e.message)); return; }
  if (!data.entries.length) { container.replaceChildren(el("div", "muted small", "(empty)")); return; }
  container.replaceChildren(...data.entries.map((e) => {
    const rel = path ? `${path}/${e.name}` : e.name;
    const row = el("div", `tree-item ${e.type}`);
    const btn = el("button", "tree-row");
    btn.type = "button";
    btn.title = rel;
    const ti = el("span", "tree-icon");
    ti.append(icon(e.type === "dir" ? "chevron-right" : "file", "icon sm"));
    btn.append(ti, el("span", "tree-name", e.name),
               el("span", "tree-size", e.type === "file" ? (e.size < 1024 ? `${e.size} B` : formatSize(e.size)) : ""));
    row.append(btn);
    if (e.type === "dir") {
      const kids = el("div", "tree-kids");
      kids.hidden = true;
      row.append(kids);
      btn.onclick = () => {
        kids.hidden = !kids.hidden;
        row.classList.toggle("open", !kids.hidden);
        if (!kids.hidden && !kids.childElementCount) loadDir(rel, kids);
      };
    } else {
      btn.onclick = () => openPreview(rel);
    }
    return row;
  }));
}



const PREVIEW_MAX_CHARS = 200_000;  // also highlight.js's limit: beyond it, text is shown plain
let previewFile = null;
// Show rel in the preview; false (and a note) when it can't be read.
async function openPreview(rel) {
  let f;
  try {
    const r = await fetch(`api/file?path=${encodeURIComponent(rel)}`);
    f = await r.json();
    if (!r.ok) throw new Error(f.error);
  } catch (e) { toast(e.message, "error"); return false; }
  previewFile = f;
  $("#files-tree").hidden = $("#files-results").hidden = true;
  $("#file-preview").hidden = false;
  $("#preview-name").textContent = rel;
  $("#preview-name").title = rel;
  const isImage = f.kind === "image";
  $("#preview-copy").hidden = isImage;
  $("#preview-image").hidden = !isImage;
  if (isImage) {
    $("#preview-meta").textContent = `${f.width}×${f.height} · ~${f.tokens} tokens`;
    const im = $("#preview-image img");
    im.src = `api/image?ref=${encodeURIComponent(f.ref)}`;
    im.alt = rel;
    $(".preview-scroll").hidden = $(".preview-md").hidden = true;
    $("#preview-render").hidden = $("#preview-all").hidden = true;
    return true;
  }
  const lines = f.text.split("\n").length;
  $("#preview-meta").textContent = `${f.pages ? f.pages + " pages · " : ""}${lines} lines${f.truncated ? " · truncated" : ""}`;
  // A big file shows its start first: the gutter and the highlighted copy of a
  // multi-megabyte file would block the page.
  const cut = f.text.length > PREVIEW_MAX_CHARS ? f.text.lastIndexOf("\n", PREVIEW_MAX_CHARS) : -1;
  renderPreviewCode(f, rel, cut > 0 ? f.text.slice(0, cut) : f.text);
  const all = $("#preview-all");
  all.hidden = cut <= 0;
  all.textContent = `Show all ${lines.toLocaleString("en-US")} lines`;
  all.onclick = () => { renderPreviewCode(f, rel, f.text); all.hidden = true; };
  const isMd = f.kind !== "pdf" && /\.(md|markdown|mdx)$/i.test(rel);
  // An SVG shows as a picture: an <img> of a data URL never runs its scripts.
  const isSvg = f.kind === "text" && /\.svg$/i.test(rel) && /<svg[\s>]/i.test(f.text);
  $("#preview-render").hidden = !(isMd || isSvg);
  const md = $(".preview-md");
  md.replaceChildren();
  if (isMd) {
    md.innerHTML = renderMarkdown(f.text);
    addCopyButtons(md);
  } else if (isSvg) {
    const im = el("img", "preview-svg");
    im.alt = rel;
    im.src = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(f.text)}`;
    md.append(im);
  }
  setPreviewRendered((isMd || isSvg) && loadJSON("momo.previewRendered", true));
  return true;
}
function renderPreviewCode(f, rel, text) {
  $(".preview-scroll .line-mark")?.remove();
  const n = text.split("\n").length;
  $(".preview-gutter").textContent = Array.from({ length: n }, (_, i) => i + 1).join("\n");
  $(".preview-code code").innerHTML = f.kind === "pdf" ? esc(text) : highlight(text, langFromPath(rel) || "none");
  $(".preview-scroll").scrollTop = 0;
}

// Markdown files open rendered by default; the toggle choice is remembered.
function setPreviewRendered(on) {
  $(".preview-md").hidden = !on;
  $(".preview-scroll").hidden = on;
  $(".preview-md").scrollTop = 0;
  const b = $("#preview-render");
  b.textContent = on ? "Plain" : "Rendered";
  b.title = on ? "Show plain text" : "Show rendered Markdown";
}

// Open rel from a path shown in the conversation (`src/app.py`, `app.py:120`):
// the drawer, the file, and — with a line — the plain text scrolled to it.
export async function showFile(rel, line = 0) {
  if (!hooks.open()) hooks.open();       // the slot toggles: make sure it ends open
  if (!$("#files-tree").childElementCount) loadDir("", $("#files-tree"));  // for "back"
  if (!(await openPreview(rel))) return;
  if (!line) return;
  setPreviewRendered(false);
  if (!$("#preview-all").hidden && line > $(".preview-gutter").textContent.split("\n").length) {
    $("#preview-all").click();           // the line is past the shown start
  }
  const scroll = $(".preview-scroll"), code = $(".preview-code");
  const lh = parseFloat(getComputedStyle(code).lineHeight) || 18;
  const top = parseFloat(getComputedStyle(code).paddingTop) + (line - 1) * lh;
  const mark = el("div", "line-mark");
  mark.style.top = `${top}px`;
  mark.style.height = `${lh}px`;
  scroll.append(mark);
  scroll.scrollTop = Math.max(0, top - scroll.clientHeight / 3);
}

// ── search: the same fuzzy path search as @-mentions (api/files/search) ──────
let searchTimer = null;
let searchSeq = 0;

// Back from a preview, or the search field changed: the results while there is
// a query, else the tree.
function showListing() {
  const q = $("#files-search").value.trim();
  $("#files-results").hidden = !q;
  $("#files-tree").hidden = !!q;
}

async function runSearch() {
  const q = $("#files-search").value.trim();
  $("#file-preview").hidden = true;
  showListing();
  if (!q) return;
  const seq = ++searchSeq;
  const box = $("#files-results");
  let results = [];
  try {
    results = (await (await fetch(`api/files/search?q=${encodeURIComponent(q)}`)).json()).results || [];
  } catch (e) { box.replaceChildren(el("div", "muted small", e.message)); return; }
  if (seq !== searchSeq) return;                 // a newer query is on its way
  if (!results.length) { box.replaceChildren(emptyState("No file matches.")); return; }
  box.replaceChildren(...results.map((rel) => {
    const btn = el("button", "tree-row");
    btn.type = "button";
    btn.title = rel;
    const ti = el("span", "tree-icon");
    ti.append(icon("file", "icon sm"));
    const slash = rel.lastIndexOf("/");
    btn.append(ti, el("span", "tree-name", rel.slice(slash + 1)),
               el("span", "tree-size", slash > 0 ? rel.slice(0, slash) : ""));
    btn.onclick = () => openPreview(rel);
    return btn;
  }));
}

// The drawer was opened: the tree from the top.
export function openFiles() {
  $("#file-preview").hidden = true;
  $("#files-search").value = "";
  showListing();
  loadDir("", $("#files-tree"));
  if (!matchMedia("(pointer: coarse)").matches) $("#files-search").focus();   // no keyboard pop-up on phones
}

export function initFiles(h) {
  Object.assign(hooks, h);
  $("#files-hidden").onchange = () => loadDir("", $("#files-tree"));
  makeResizable($("#files-drawer"), "right", "momo.filesWidth", 420);
  $("#preview-render").onclick = () => {
    const on = $(".preview-md").hidden;
    setPreviewRendered(on);
    saveJSON("momo.previewRendered", on);
  };
  $("#preview-back").onclick = () => { $("#file-preview").hidden = true; showListing(); };
  $("#files-search").oninput = () => { clearTimeout(searchTimer); searchTimer = setTimeout(runSearch, 150); };
  $("#files-search").onkeydown = (e) => {
    if (e.key === "Enter") { e.preventDefault(); $("#files-results .tree-row")?.click(); }
  };
  $("#preview-attach").onclick = () => {
    const f = previewFile;
    if (!f) return;
    hooks.attach(f.kind === "image"
      ? { name: f.name, kind: "image", ref: f.ref, width: f.width, height: f.height, tokens: f.tokens }
      : { name: f.name, text: f.text, chars: f.chars, pages: f.pages, truncated: f.truncated, kind: f.kind });
    flash($("#preview-attach"), "Attached ✓");
  };
  $("#preview-insert").onclick = () => { if (previewFile) hooks.insertPath(previewFile.path); };
  $("#preview-copy").onclick = async () => {
    if (!previewFile) return;
    try { await copyText(previewFile.text); flash($("#preview-copy"), "Copied ✓"); } catch { flash($("#preview-copy"), "Copy failed"); }
  };
}

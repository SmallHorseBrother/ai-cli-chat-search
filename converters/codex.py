"""Convert Codex session JSONL files into readable markdown.

Reads:    ~/.codex/sessions/**/rollout-*.jsonl
          ~/.codex/archived_sessions/rollout-*.jsonl
Writes:   ~/.codex/sessions_md/<same path or 'archived'>/<basename>.md
          ~/.codex/sessions_md/README.md  (index)

Design notes
------------
- One markdown file per session.
- All tool / shell output is preserved verbatim.
- Reasoning blocks are wrapped in <details> (collapsed) since they are encrypted.
- developer / system instruction messages and turn_context records are skipped
  to keep the output focused on the actual conversation.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

HOME = Path.home()
SESSIONS_DIR = HOME / ".codex" / "sessions"
ARCHIVED_DIR = HOME / ".codex" / "archived_sessions"
OUT_ROOT = HOME / ".codex" / "sessions_md"
IMAGES_ROOT = OUT_ROOT / "images"
OUTPUTS_ROOT = OUT_ROOT / "outputs"

# Tool outputs longer than this threshold get extracted to a sidecar file.
LONG_OUTPUT_LINES = 80
LONG_OUTPUT_BYTES = 8 * 1024
PREVIEW_HEAD_LINES = 20
PREVIEW_TAIL_LINES = 5


_DATA_URL_RE = re.compile(r"data:image/([a-zA-Z0-9+.\-]+);base64,([A-Za-z0-9+/=]+)")


class ImageExtractor:
    """Decode embedded data: URLs into standalone files keyed by content hash."""

    def __init__(self, session_id: str, md_path: Path) -> None:
        self.session_id = session_id
        self.md_dir = md_path.parent
        self.dir = IMAGES_ROOT / session_id
        self._counter = 0
        self._cache: dict[str, str] = {}  # sha1 -> relative path

    def _ensure_dir(self) -> None:
        if not self.dir.exists():
            self.dir.mkdir(parents=True, exist_ok=True)

    def store(self, fmt: str, b64: str) -> str:
        digest = hashlib.sha1(b64.encode("ascii", "ignore")).hexdigest()[:12]
        if digest in self._cache:
            return self._cache[digest]
        ext = fmt.lower()
        if ext == "jpeg":
            ext = "jpg"
        if ext not in ("png", "jpg", "gif", "webp", "bmp", "svg+xml", "svg"):
            ext = "bin"
        self._counter += 1
        filename = f"img-{self._counter:03d}-{digest}.{ext.replace('+xml', '')}"
        target = self.dir / filename
        try:
            data = base64.b64decode(b64, validate=False)
        except Exception:
            return f"[image decode failed for {fmt}]"
        self._ensure_dir()
        target.write_bytes(data)
        # Path from md file to image file
        try:
            rel = target.relative_to(self.md_dir).as_posix()
        except ValueError:
            # Compute manually using posix path
            try:
                from os.path import relpath
                rel = relpath(target, self.md_dir).replace("\\", "/")
            except Exception:
                rel = target.as_posix()
        self._cache[digest] = rel
        return rel

    def render(self, raw: str) -> str:
        """Replace data: URLs in `raw` with markdown image references."""
        if not raw or "data:image" not in raw:
            return raw

        def repl(match: re.Match[str]) -> str:
            fmt = match.group(1)
            b64 = match.group(2)
            rel = self.store(fmt, b64)
            return f"![image]({rel})"

        return _DATA_URL_RE.sub(repl, raw)

    def fenced_with_images(self, raw: str, lang: str = "") -> str:
        """Fenced code, but with embedded images lifted out of the fence."""
        if not raw or "data:image" not in raw:
            return fence(raw, lang)
        parts: list[str] = []
        last = 0
        for m in _DATA_URL_RE.finditer(raw):
            if last < m.start():
                segment = raw[last:m.start()]
                if segment.strip():
                    parts.append(fence(segment, lang))
            rel = self.store(m.group(1), m.group(2))
            parts.append(f"![image]({rel})")
            last = m.end()
        if last < len(raw):
            tail = raw[last:]
            if tail.strip():
                parts.append(fence(tail, lang))
        return "\n\n".join(parts)


class OutputExtractor:
    """Spill long tool outputs to sidecar text files; markdown keeps a preview + link."""

    def __init__(self, session_id: str, md_path: Path) -> None:
        self.session_id = session_id
        self.md_dir = md_path.parent
        self.dir = OUTPUTS_ROOT / session_id
        self._counter = 0

    def _ensure_dir(self) -> None:
        if not self.dir.exists():
            self.dir.mkdir(parents=True, exist_ok=True)

    def _rel(self, target: Path) -> str:
        try:
            return target.relative_to(self.md_dir).as_posix()
        except ValueError:
            try:
                from os.path import relpath
                return relpath(target, self.md_dir).replace("\\", "/")
            except Exception:
                return target.as_posix()

    def maybe_spill(
        self,
        body: str,
        *,
        kind: str = "out",
        call_id: str = "",
        lang: str = "",
    ) -> str:
        """If body is large, write it to disk and return preview + link markdown.

        Otherwise return a regular fenced block. `body` may contain embedded
        image references already (rendered text), in which case it's emitted
        verbatim if short.
        """
        if body is None:
            body = ""
        if not isinstance(body, str):
            body = str(body)

        line_count = body.count("\n") + 1
        byte_count = len(body.encode("utf-8", "ignore"))
        too_long = line_count > LONG_OUTPUT_LINES or byte_count > LONG_OUTPUT_BYTES

        if not too_long:
            return fence(body, lang)

        self._counter += 1
        safe_call = re.sub(r"[^A-Za-z0-9_.-]", "_", call_id)[:24] or "anon"
        filename = f"{kind}-{self._counter:03d}-{safe_call}.txt"
        target = self.dir / filename
        self._ensure_dir()
        target.write_text(body, encoding="utf-8")
        rel = self._rel(target)

        lines = body.splitlines()
        head = lines[:PREVIEW_HEAD_LINES]
        tail = lines[-PREVIEW_TAIL_LINES:] if len(lines) > PREVIEW_HEAD_LINES + PREVIEW_TAIL_LINES else []
        preview_parts = head[:]
        if tail:
            omitted = len(lines) - len(head) - len(tail)
            preview_parts.append(f"... [{omitted} more lines, see full output] ...")
            preview_parts.extend(tail)
        preview = "\n".join(preview_parts)

        size_kb = byte_count / 1024
        link_line = f"📄 完整内容（{line_count} 行 · {size_kb:.1f} KB）→ [`{filename}`]({rel})"
        return f"{link_line}\n\n{fence(preview, lang)}"


# ---------------------------------------------------------------------------
# Helpers


def fence(text: str, lang: str = "") -> str:
    """Wrap text in a fenced code block, escaping triple backticks if needed."""
    if text is None:
        text = ""
    if not isinstance(text, str):
        text = str(text)
    # Choose a fence longer than any sequence of backticks that appears.
    longest = 0
    for run in re.findall(r"`+", text):
        longest = max(longest, len(run))
    fence_marker = "`" * max(3, longest + 1)
    return f"{fence_marker}{lang}\n{text}\n{fence_marker}"


def short_iso(ts: str | None) -> str:
    if not ts:
        return ""
    try:
        # Strip trailing Z, parse, render compact
        clean = ts.replace("Z", "+00:00")
        dt = datetime.fromisoformat(clean)
        return dt.strftime("%Y-%m-%d %H:%M:%S UTC")
    except Exception:
        return ts


# Filename-illegal characters across Windows + POSIX, plus control chars.
_FILENAME_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def make_slug(text: str | None, max_chars: int = 40) -> str:
    """Turn the first user prompt into a filename-safe slug.

    Keeps Chinese / Unicode letters intact; only strips the chars that would
    upset Windows or POSIX filesystems. Trailing punctuation/whitespace is
    trimmed so the file looks tidy in a directory listing.
    """
    if not text:
        return ""
    text = text.strip()
    # Collapse all whitespace runs to a single space.
    text = re.sub(r"\s+", " ", text)
    # Drop filename-illegal characters.
    text = _FILENAME_BAD.sub("", text)
    # Some additional punctuation that commonly trails Chinese sentences and
    # makes filenames awkward.
    text = text.replace("`", "").replace("\t", " ")
    if len(text) > max_chars:
        text = text[:max_chars]
    return text.strip(" .。·—-_")


def extract_text_content(
    content: list[dict[str, Any]] | None,
    extractor: ImageExtractor | None = None,
) -> str:
    if not content:
        return ""
    chunks: list[str] = []
    for c in content:
        if not isinstance(c, dict):
            continue
        ctype = c.get("type")
        if ctype in ("input_text", "output_text", "text"):
            chunks.append(c.get("text", ""))
        elif ctype == "input_image":
            url = c.get("image_url") or c.get("url") or ""
            if extractor and isinstance(url, str) and url.startswith("data:image"):
                m = _DATA_URL_RE.match(url)
                if m:
                    rel = extractor.store(m.group(1), m.group(2))
                    chunks.append(f"![image]({rel})")
                    continue
            chunks.append(f"_[image: {url[:80]}…]_" if isinstance(url, str) else "_[image]_")
    return "\n\n".join(chunks).strip()


_HARNESS_PREFIXES = (
    "# AGENTS.md instructions",
    "<environment_context>",
    "<permissions instructions>",
    "<app-context>",
    "<turn_aborted>",
)


def is_harness_context(text: str) -> bool:
    if not text:
        return False
    head = text.lstrip()[:200]
    return any(head.startswith(p) or p in head[:60] for p in _HARNESS_PREFIXES)


def split_user_text(
    content: list[dict[str, Any]] | None,
    extractor: ImageExtractor | None = None,
) -> tuple[str, str]:
    """Return (real_user_text, harness_context_text). See module docstring."""
    if not content:
        return "", ""
    real, harness = [], []
    for c in content:
        if not isinstance(c, dict):
            continue
        ctype = c.get("type")
        if ctype == "input_image":
            url = c.get("image_url") or c.get("url") or ""
            if extractor and isinstance(url, str) and url.startswith("data:image"):
                m = _DATA_URL_RE.match(url)
                if m:
                    real.append(f"![image]({extractor.store(m.group(1), m.group(2))})")
                    continue
            real.append(f"_[image: {url[:80]}…]_" if isinstance(url, str) else "_[image]_")
            continue
        if ctype not in ("input_text", "output_text", "text"):
            continue
        text = c.get("text", "")
        if is_harness_context(text):
            harness.append(text)
        else:
            real.append(text)
    return "\n\n".join(real).strip(), "\n\n".join(harness).strip()


def render_function_args(args: Any) -> str:
    """Tool arguments arrive as JSON-encoded strings; pretty-print where possible."""
    if isinstance(args, str):
        try:
            obj = json.loads(args)
        except Exception:
            return args
        return json.dumps(obj, ensure_ascii=False, indent=2)
    return json.dumps(args, ensure_ascii=False, indent=2)


def render_function_output(output: Any) -> str:
    """Function call outputs are usually plain strings, sometimes JSON-encoded."""
    if isinstance(output, str):
        # Some outputs are JSON-encoded with {"output":"...","metadata":{...}}
        stripped = output.strip()
        if stripped.startswith("{") and '"output"' in stripped:
            try:
                obj = json.loads(stripped)
                if isinstance(obj, dict) and "output" in obj:
                    body = obj["output"]
                    meta = obj.get("metadata")
                    rendered = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False, indent=2)
                    if meta:
                        rendered = f"{rendered}\n\n_metadata_: `{json.dumps(meta, ensure_ascii=False)}`"
                    return rendered
            except Exception:
                pass
        return output
    return json.dumps(output, ensure_ascii=False, indent=2)


def render_tool_body(
    text: Any,
    image_extractor: ImageExtractor,
    output_extractor: "OutputExtractor",
    *,
    kind: str,
    call_id: str,
    lang: str = "",
) -> str:
    """Render a tool output: extract images, then either fence inline or spill to file."""
    if text is None:
        text = ""
    if not isinstance(text, str):
        text = str(text)
    line_count = text.count("\n") + 1
    byte_count = len(text.encode("utf-8", "ignore"))
    if line_count > LONG_OUTPUT_LINES or byte_count > LONG_OUTPUT_BYTES:
        rendered = image_extractor.render(text)
        return output_extractor.maybe_spill(
            rendered, kind=kind, call_id=call_id, lang=lang
        )
    return image_extractor.fenced_with_images(text, lang)


# ---------------------------------------------------------------------------
# Per-session conversion


def convert_session(jsonl_path: Path, md_path: Path) -> tuple[str, dict[str, Any]]:
    """Return (markdown, summary_dict) for a single session file.

    md_path is required so that any extracted images can be linked relative to
    where the markdown file will live on disk.

    Rendering policy:
      - User and assistant messages are always visible (the "core" conversation).
      - Tool calls, tool outputs, reasoning, web/MCP/dynamic-tool activity, and
        compaction events are accumulated into a buffer and emitted as a single
        collapsed <details> block whenever the next visible message arrives (or
        at end-of-session). The summary line lists how many of each happened.
    """

    meta: dict[str, Any] = {}
    out_lines: list[str] = []
    counters: Counter[str] = Counter()
    last_user_text = None
    last_agent_text = None
    first_user = None
    last_event_ts = None
    session_id = jsonl_path.stem
    extractor = ImageExtractor(session_id, md_path)
    out_ext = OutputExtractor(session_id, md_path)

    tool_buf: list[str] = []
    tool_counts: Counter[str] = Counter()

    def push_tool(category: str, body: str) -> None:
        tool_counts[category] += 1
        tool_buf.append(body)

    def flush_tools() -> None:
        if not tool_buf:
            return
        # Build a summary label from the categories we accumulated.
        order = [
            ("tool", "🔧", "工具调用"),
            ("reasoning", "💭", "次思考"),
            ("web", "🌐", "次搜索"),
            ("mcp", "🔌", "MCP 调用"),
            ("dynamic", "🧩", "动态工具"),
            ("compacted", "🗜️", "上下文压缩"),
            ("aborted", "⛔", "中断"),
            ("error", "❌", "错误"),
            ("rolled_back", "↩️", "回滚"),
            ("image_view", "🖼️", "图片查看"),
            ("turn", "•", "轮次标记"),
            ("other", "…", "其他事件"),
        ]
        parts = []
        for key, icon, label in order:
            n = tool_counts.get(key, 0)
            if n:
                parts.append(f"{icon} {n} {label}")
        summary_label = " · ".join(parts) if parts else "Background activity"

        out_lines.append(f"<details><summary>⚙️ {summary_label}</summary>\n")
        out_lines.append("\n".join(tool_buf).rstrip())
        out_lines.append("\n\n</details>\n")
        tool_buf.clear()
        tool_counts.clear()

    with jsonl_path.open("r", encoding="utf-8") as fh:
        for raw in fh:
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue

            ts = obj.get("timestamp")
            if ts:
                last_event_ts = ts
            rec_type = obj.get("type")
            payload = obj.get("payload") or {}
            ptype = payload.get("type") if isinstance(payload, dict) else None
            counters[f"{rec_type}:{ptype or '?'}"] += 1

            # Session metadata --------------------------------------------------
            if rec_type == "session_meta":
                meta = {
                    "id": payload.get("id"),
                    "started": payload.get("timestamp"),
                    "cwd": payload.get("cwd"),
                    "originator": payload.get("originator"),
                    "cli_version": payload.get("cli_version"),
                    "source": payload.get("source"),
                    "model_provider": payload.get("model_provider"),
                }
                if meta.get("id"):
                    extractor.session_id = meta["id"]
                    extractor.dir = IMAGES_ROOT / meta["id"]
                    out_ext.session_id = meta["id"]
                    out_ext.dir = OUTPUTS_ROOT / meta["id"]
                continue

            if rec_type == "turn_context":
                continue

            # response_item dispatch -------------------------------------------
            if rec_type == "response_item":
                if ptype == "message":
                    role = payload.get("role")
                    if role == "developer":
                        continue
                    if role == "user":
                        real, harness = split_user_text(payload.get("content"), extractor)
                        if harness:
                            harness_rendered = render_tool_body(
                                harness, extractor, out_ext,
                                kind="harness", call_id="ctx",
                            )
                            push_tool(
                                "other",
                                "**🛠️ Harness context (AGENTS.md / environment / permissions)**\n\n"
                                + harness_rendered,
                            )
                        if real:
                            flush_tools()
                            if first_user is None:
                                first_user = real[:120]
                            last_user_text = real
                            out_lines.append("### 👤 User\n")
                            out_lines.append(real + "\n")
                        continue
                    text = extract_text_content(payload.get("content"), extractor)
                    if not text:
                        continue
                    flush_tools()
                    if role == "assistant":
                        last_agent_text = text
                        out_lines.append("### 🤖 Assistant\n")
                        out_lines.append(text + "\n")
                    else:
                        out_lines.append(f"### ❓ Message ({role})\n")
                        out_lines.append(text + "\n")
                    continue

                if ptype == "reasoning":
                    push_tool("reasoning", "")
                    continue

                if ptype == "function_call":
                    name = payload.get("name", "?")
                    args = render_function_args(payload.get("arguments"))
                    call_id = payload.get("call_id", "")
                    rendered_args = render_tool_body(
                        args, extractor, out_ext,
                        kind="args", call_id=call_id, lang="json",
                    )
                    push_tool(
                        "tool",
                        f"**🔧 Tool call · `{name}`** _(call_id: `{call_id}`)_\n\n{rendered_args}",
                    )
                    continue

                if ptype == "function_call_output":
                    call_id = payload.get("call_id", "")
                    body = render_function_output(payload.get("output"))
                    rendered = render_tool_body(
                        body, extractor, out_ext, kind="out", call_id=call_id
                    )
                    push_tool(
                        "tool",
                        f"**↩️ Output** _(`{call_id}`)_\n\n{rendered}",
                    )
                    continue

                if ptype == "custom_tool_call":
                    name = payload.get("name", "?")
                    body = payload.get("input", "")
                    call_id = payload.get("call_id", "")
                    status = payload.get("status", "")
                    body_str = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False, indent=2)
                    rendered_input = render_tool_body(
                        body_str, extractor, out_ext, kind="custom_in", call_id=call_id
                    )
                    push_tool(
                        "tool",
                        f"**🛠️ Custom tool · `{name}` ({status})** _(call_id: `{call_id}`)_\n\n{rendered_input}",
                    )
                    continue

                if ptype == "custom_tool_call_output":
                    call_id = payload.get("call_id", "")
                    body = render_function_output(payload.get("output"))
                    rendered = render_tool_body(
                        body, extractor, out_ext, kind="custom_out", call_id=call_id
                    )
                    push_tool(
                        "tool",
                        f"**↩️ Custom tool output** _(`{call_id}`)_\n\n{rendered}",
                    )
                    continue

                if ptype == "web_search_call":
                    action = payload.get("action") or {}
                    push_tool("web", f"**🌐 Web search** · `{json.dumps(action, ensure_ascii=False)}`")
                    continue

                if ptype == "tool_search_call":
                    arguments = payload.get("arguments") or {}
                    query = arguments.get("query", "")
                    push_tool("other", f"**🔎 Tool search** · query=`{query}`")
                    continue

                if ptype == "tool_search_output":
                    tools = payload.get("tools") or []
                    push_tool("other", f"**↩️ Tool search returned** {len(tools)} namespace(s)")
                    continue

                # Unhandled response_item — emit minimal placeholder.
                push_tool(
                    "other",
                    f"**response_item / {ptype}**\n\n{fence(json.dumps(payload, ensure_ascii=False, indent=2), 'json')}",
                )
                continue

            # event_msg dispatch -----------------------------------------------
            if rec_type == "event_msg":
                if ptype == "user_message":
                    msg = payload.get("message", "")
                    images = payload.get("images") or []
                    local_images = payload.get("local_images") or []

                    rendered_msg = extractor.render(msg)
                    image_lines: list[str] = []
                    for url in list(images) + list(local_images):
                        if not isinstance(url, str):
                            continue
                        if url.startswith("data:image"):
                            m = _DATA_URL_RE.match(url)
                            if m:
                                rel = extractor.store(m.group(1), m.group(2))
                                image_lines.append(f"![image]({rel})")
                                continue
                        image_lines.append(f"_Attached image: `{url}`_")

                    if last_user_text and msg.strip() == last_user_text.strip():
                        for line in image_lines:
                            out_lines.append(line + "\n")
                        continue

                    flush_tools()
                    if first_user is None:
                        first_user = msg[:120]
                    out_lines.append("### 👤 User\n")
                    out_lines.append(rendered_msg.rstrip() + "\n")
                    for line in image_lines:
                        out_lines.append(line + "\n")
                    last_user_text = msg
                    continue

                if ptype == "agent_message":
                    continue

                if ptype == "task_started":
                    turn_id = payload.get("turn_id", "")
                    push_tool("turn", f"▶️ Turn started — `{turn_id}`")
                    continue

                if ptype == "task_complete":
                    push_tool("turn", "⏹️ Turn complete")
                    continue

                if ptype == "context_compacted":
                    push_tool("compacted", "**🗜️ Context compacted** — earlier turns were summarized to fit the context window.")
                    continue

                if ptype == "turn_aborted":
                    reason = payload.get("reason", "")
                    push_tool("aborted", f"**⛔ Turn aborted** — {reason}")
                    continue

                if ptype == "error":
                    msg = payload.get("message", "")
                    info = payload.get("codex_error_info", "")
                    push_tool("error", f"**❌ Error** — {msg}  \n_info: {info}_")
                    continue

                if ptype == "thread_rolled_back":
                    n = payload.get("num_turns")
                    push_tool("rolled_back", f"**↩️ Thread rolled back** — {n} turn(s)")
                    continue

                if ptype == "view_image_tool_call":
                    p = payload.get("path", "")
                    push_tool("image_view", f"🖼️ Viewed image: `{p}`")
                    continue

                if ptype == "mcp_tool_call_end":
                    inv = payload.get("invocation") or {}
                    server = inv.get("server", "?")
                    tool = inv.get("tool", "?")
                    args = inv.get("arguments")
                    body_parts = [f"**🔌 MCP tool · `{server}.{tool}`**"]
                    if args:
                        body_parts.append(fence(json.dumps(args, ensure_ascii=False, indent=2), "json"))
                    result = payload.get("result")
                    if result is not None:
                        result_str = json.dumps(result, ensure_ascii=False, indent=2)
                        rendered_result = render_tool_body(
                            result_str, extractor, out_ext,
                            kind="mcp", call_id=f"{server}_{tool}", lang="json",
                        )
                        body_parts.append("**Result:**")
                        body_parts.append(rendered_result)
                    push_tool("mcp", "\n\n".join(body_parts))
                    continue

                if ptype == "dynamic_tool_call_request":
                    tool = payload.get("tool", "?")
                    args = payload.get("arguments")
                    body_parts = [f"**🧩 Dynamic tool · `{tool}`**"]
                    if args:
                        body_parts.append(fence(json.dumps(args, ensure_ascii=False, indent=2), "json"))
                    push_tool("dynamic", "\n\n".join(body_parts))
                    continue

                if ptype == "dynamic_tool_call_response":
                    tool = payload.get("tool", "?")
                    items = payload.get("content_items") or []
                    chunks = []
                    for it in items:
                        if isinstance(it, dict) and "text" in it:
                            chunks.append(it.get("text", ""))
                    body = "\n\n".join(chunks)
                    body_parts = [f"**↩️ Dynamic tool response · `{tool}`**"]
                    if body:
                        rendered_body = render_tool_body(
                            body, extractor, out_ext, kind="dyn", call_id=tool
                        )
                        body_parts.append(rendered_body)
                    push_tool("dynamic", "\n\n".join(body_parts))
                    continue

                continue

            # compacted record ---------------------------------------------------
            if rec_type == "compacted":
                hist = payload.get("replacement_history") or []
                msg = payload.get("message", "")
                summary_block = ["**🗜️ Context compacted** — replacement history follows."]
                if msg:
                    summary_block.append(msg)
                for h in hist:
                    if not isinstance(h, dict):
                        continue
                    if h.get("type") == "message":
                        role = h.get("role", "?")
                        text = extract_text_content(h.get("content"), extractor)
                        if not text:
                            continue
                        summary_block.append(f"<details><summary>compacted {role} message</summary>\n\n{text}\n\n</details>")
                push_tool("compacted", "\n\n".join(summary_block))
                continue

        flush_tools()

    # ----- Build markdown ----------------------------------------------------

    header_lines = [
        f"# Codex Session `{meta.get('id', jsonl_path.stem)}`",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| Started | `{short_iso(meta.get('started'))}` |",
        f"| CWD | `{meta.get('cwd', '')}` |",
        f"| Originator | `{meta.get('originator', '')}` ({meta.get('source', '')}) |",
        f"| CLI version | `{meta.get('cli_version', '')}` |",
        f"| Model provider | `{meta.get('model_provider', '')}` |",
        f"| Source file | `{jsonl_path}` |",
        "",
    ]

    if first_user:
        snippet = first_user.replace("\n", " ").strip()
        header_lines.insert(2, f"_First user prompt:_ **{snippet}**\n")

    md = "\n".join(header_lines) + "\n" + "\n".join(out_lines).rstrip() + "\n"

    summary = {
        "id": meta.get("id") or jsonl_path.stem,
        "started": meta.get("started"),
        "ended": last_event_ts,
        "cwd": meta.get("cwd"),
        "originator": meta.get("originator"),
        "first_user": first_user,
        "events": dict(counters),
        "lines": sum(counters.values()),
    }
    return md, summary


# ---------------------------------------------------------------------------
# Top-level driver


def iter_session_files() -> Iterable[tuple[Path, Path]]:
    """Yield (input_path, output_path) pairs."""

    if SESSIONS_DIR.exists():
        for p in SESSIONS_DIR.rglob("rollout-*.jsonl"):
            rel = p.relative_to(SESSIONS_DIR)
            out = OUT_ROOT / rel.with_suffix(".md")
            yield p, out

    if ARCHIVED_DIR.exists():
        for p in ARCHIVED_DIR.glob("rollout-*.jsonl"):
            out = OUT_ROOT / "archived" / (p.stem + ".md")
            yield p, out


def write_index(rows: list[dict[str, Any]]) -> None:
    rows_sorted = sorted(rows, key=lambda r: r.get("started") or "", reverse=True)
    lines: list[str] = [
        "# Codex Sessions Index",
        "",
        f"_{len(rows_sorted)} sessions_  ·  generated {datetime.now().strftime('%Y-%m-%d %H:%M local')}",
        "",
        "| Started | First user prompt | CWD | File |",
        "|---|---|---|---|",
    ]
    for r in rows_sorted:
        first = (r.get("first_user") or "").replace("\n", " ").replace("|", "\\|").strip()
        if len(first) > 80:
            first = first[:77] + "…"
        rel = Path(r["md_path"]).relative_to(OUT_ROOT).as_posix()
        cwd = (r.get("cwd") or "").replace("|", "\\|")
        if len(cwd) > 50:
            cwd = "…" + cwd[-49:]
        lines.append(
            f"| `{short_iso(r.get('started'))}` | {first or '_(no user input)_'} | `{cwd}` | [{rel}](./{rel}) |"
        )
    (OUT_ROOT / "README.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv: list[str]) -> int:
    OUT_ROOT.mkdir(parents=True, exist_ok=True)
    targets = list(iter_session_files())
    if not targets:
        print("No session files found.", file=sys.stderr)
        return 1

    summaries: list[dict[str, Any]] = []
    for i, (src, dst) in enumerate(targets, 1):
        try:
            md, summary = convert_session(src, dst)
        except Exception as exc:  # pragma: no cover
            print(f"[{i}/{len(targets)}] FAILED {src}: {exc}", file=sys.stderr)
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)

        # Build a slug from the first real user prompt and rename the dst.
        slug = make_slug(summary.get("first_user"))
        if slug:
            # Original stem looks like:
            #   rollout-2026-05-01T01-19-01-019ddf66-abd8-7aa3-a78a-2a98c58a7e2c
            # We want to keep the timestamp + the first uuid segment, then
            # append "--{slug}" so files are unique, sortable, and readable.
            old_stem = dst.stem
            m = re.match(r"^(rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2})-([0-9a-f]{8})", old_stem)
            if m:
                new_stem = f"{m.group(1)}-{m.group(2)}--{slug}"
            else:
                new_stem = f"{old_stem}--{slug}"
            new_dst = dst.with_name(new_stem + ".md")
            # Avoid collisions if two prompts produce the same slug.
            if new_dst.exists() and new_dst != dst:
                new_dst = dst.with_name(f"{new_stem}-{i}.md")
            dst = new_dst

        dst.write_text(md, encoding="utf-8")
        summary["md_path"] = str(dst)
        summary["src_path"] = str(src)
        summaries.append(summary)
        if i % 25 == 0 or i == len(targets):
            print(f"[{i}/{len(targets)}] {dst.relative_to(OUT_ROOT)}")

    write_index(summaries)
    print(f"\nDone. {len(summaries)} sessions converted to {OUT_ROOT}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

"""Convert Kimi (Kimi Code CLI) session files into readable markdown.

Source layout:
    ~/.kimi/sessions/<project-hash>/<conversation-uuid>/
        context.jsonl   — chronological events (system_prompt/user/assistant/tool/_checkpoint/_usage)
        state.json      — { custom_title, archived, ... }
        wire.jsonl      — raw API wire log (usually a superset; we ignore)

Output:
    ~/.kimi/sessions_md/<project-hash>/<filename>.md
    ~/.kimi/sessions_md/README.md  (cross-project index)

Filename: kimi-{firstTimestamp-or-mtime}-{first8convUuid}--{slug}.md
- slug from state.json `custom_title` (preferred) else first user message
- collisions get suffixed with -N

Visible (always shown):
  - User messages (role=user)
  - Assistant text parts
Collapsed under <details>:
  - assistant `think` parts
  - assistant `tool_calls` (with arguments)
  - role=tool results (paired by tool_call_id)
  - role=_system_prompt (huge, system-injected)
"""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from sessions_md_lib import (  # noqa: E402
    ImageExtractor,
    OutputExtractor,
    fence,
    make_slug,
    render_function_args,
    render_function_output,
    render_tool_body,
    short_iso,
)

HOME = Path.home()
SESSIONS_DIR = HOME / ".kimi" / "sessions"
OUT_ROOT = HOME / ".kimi" / "sessions_md"
IMAGES_ROOT = OUT_ROOT / "images"
OUTPUTS_ROOT = OUT_ROOT / "outputs"


# ---------------------------------------------------------------------------
# Per-conversation conversion


def _read_state(state_path: Path) -> dict[str, Any]:
    if not state_path.exists():
        return {}
    try:
        return json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _ts_from_mtime(p: Path) -> str:
    try:
        return datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%dT%H:%M:%S")
    except Exception:
        return ""


def convert_session(conv_dir: Path, md_path: Path) -> tuple[str, dict[str, Any]]:
    """Return (markdown, summary_dict) for one Kimi conversation directory."""

    state = _read_state(conv_dir / "state.json")
    context_path = conv_dir / "context.jsonl"
    if not context_path.exists():
        raise FileNotFoundError(str(context_path))

    out_lines: list[str] = []
    counters: Counter[str] = Counter()
    first_user: str | None = None
    custom_title: str = state.get("custom_title") or ""
    session_id = conv_dir.name
    project_hash = conv_dir.parent.name

    extractor = ImageExtractor(session_id, md_path, IMAGES_ROOT)
    out_ext = OutputExtractor(session_id, md_path, OUTPUTS_ROOT)

    tool_buf: list[str] = []
    tool_counts: Counter[str] = Counter()

    # When an assistant turn emits tool_calls, the next role=tool messages are
    # the results. We resolve names by id so the result block can show what
    # tool ran.
    pending_tool_names: dict[str, str] = {}

    def push_tool(category: str, body: str) -> None:
        tool_counts[category] += 1
        tool_buf.append(body)

    def flush_tools() -> None:
        if not tool_buf:
            return
        order = [
            ("tool", "🔧", "工具调用"),
            ("thinking", "💭", "次思考"),
            ("system", "⚙️", "系统提示"),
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

    # First-event timestamp comes from the file's mtime as a fallback (Kimi
    # context records don't carry their own timestamps).
    first_event_ts = _ts_from_mtime(context_path)

    with context_path.open("r", encoding="utf-8") as fh:
        for raw in fh:
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue

            role = obj.get("role")
            counters[role or "?"] += 1

            # ---- skipped noise ----
            if role in ("_checkpoint", "_usage"):
                continue

            # ---- huge system prompt → collapsed harness ----
            if role == "_system_prompt":
                content = obj.get("content", "") or ""
                rendered = render_tool_body(
                    content, extractor, out_ext, kind="sysprompt", call_id="sys"
                )
                push_tool("system", f"**⚙️ Kimi system prompt**\n\n{rendered}")
                continue

            # ---- user message ----
            if role == "user":
                content = obj.get("content")
                if isinstance(content, list):
                    bits: list[str] = []
                    for it in content:
                        if isinstance(it, dict) and it.get("type") in ("text", "input_text"):
                            bits.append(it.get("text", "") or "")
                    text = "\n\n".join(b for b in bits if b)
                else:
                    text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
                if not text:
                    continue
                flush_tools()
                if first_user is None:
                    first_user = text[:120]
                out_lines.append("### 👤 User\n")
                out_lines.append(text + "\n")
                continue

            # ---- assistant message ----
            if role == "assistant":
                content = obj.get("content")
                tool_calls = obj.get("tool_calls") or []

                visible_text_parts: list[str] = []
                if isinstance(content, list):
                    for it in content:
                        if not isinstance(it, dict):
                            continue
                        t = it.get("type")
                        if t == "think":
                            think_text = it.get("think", "") or ""
                            if think_text.strip():
                                push_tool(
                                    "thinking",
                                    f"**💭 Thinking**\n\n{fence(think_text)}",
                                )
                        elif t in ("text", "output_text"):
                            txt = it.get("text", "") or ""
                            if txt.strip():
                                visible_text_parts.append(txt)
                elif isinstance(content, str) and content.strip():
                    visible_text_parts.append(content)

                # Tool calls always go into the activity log.
                for tc in tool_calls:
                    if not isinstance(tc, dict):
                        continue
                    fn = tc.get("function") or {}
                    name = fn.get("name", "?")
                    args = fn.get("arguments", "")
                    tid = tc.get("id", "")
                    if tid:
                        pending_tool_names[tid] = name
                    rendered_args = render_tool_body(
                        render_function_args(args),
                        extractor,
                        out_ext,
                        kind="args",
                        call_id=tid,
                        lang="json",
                    )
                    push_tool(
                        "tool",
                        f"**🔧 Tool call · `{name}`** _(id: `{tid}`)_\n\n{rendered_args}",
                    )

                if visible_text_parts:
                    flush_tools()
                    out_lines.append("### 🤖 Assistant\n")
                    out_lines.append("\n\n".join(visible_text_parts) + "\n")
                continue

            # ---- tool result ----
            if role == "tool":
                tid = obj.get("tool_call_id", "") or ""
                content = obj.get("content", "")
                body_str = (
                    content
                    if isinstance(content, str)
                    else json.dumps(content, ensure_ascii=False, indent=2)
                )
                rendered = render_tool_body(
                    render_function_output(body_str),
                    extractor,
                    out_ext,
                    kind="result",
                    call_id=tid,
                )
                name = pending_tool_names.get(tid, "?")
                push_tool(
                    "tool",
                    f"**↩️ Tool result · `{name}`** _(id: `{tid}`)_\n\n{rendered}",
                )
                continue

            # ---- anything else ----
            push_tool(
                "other",
                f"**event / role={role}**\n\n{fence(json.dumps(obj, ensure_ascii=False, indent=2)[:1000], 'json')}",
            )

        flush_tools()

    # ----- Build markdown ----------------------------------------------------

    title_for_header = custom_title or (first_user[:80] if first_user else session_id)
    header_lines = [
        f"# Kimi Session — {title_for_header}",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| Started (mtime) | `{first_event_ts}` |",
        f"| Project hash | `{project_hash}` |",
        f"| Session id | `{session_id}` |",
        f"| Custom title | `{custom_title}` |",
        f"| Archived | `{state.get('archived', False)}` |",
        f"| Source dir | `{conv_dir}` |",
        "",
    ]
    if first_user:
        snippet = first_user.replace("\n", " ").strip()
        header_lines.insert(2, f"_First user prompt:_ **{snippet}**\n")

    md = "\n".join(header_lines) + "\n" + "\n".join(out_lines).rstrip() + "\n"

    summary = {
        "id": session_id,
        "project_hash": project_hash,
        "started": first_event_ts,
        "ended": first_event_ts,  # we don't have per-event timestamps
        "custom_title": custom_title,
        "first_user": first_user,
        "archived": state.get("archived", False),
        "events": dict(counters),
        "lines": sum(counters.values()),
    }
    return md, summary


# ---------------------------------------------------------------------------
# Driver


def iter_session_dirs() -> Iterable[tuple[Path, Path]]:
    if not SESSIONS_DIR.exists():
        return
    for proj in sorted(SESSIONS_DIR.iterdir()):
        if not proj.is_dir():
            continue
        for conv in sorted(proj.iterdir()):
            if not conv.is_dir():
                continue
            if not (conv / "context.jsonl").exists():
                continue
            out = OUT_ROOT / proj.name / (conv.name + ".md")
            yield conv, out


def write_index(rows: list[dict[str, Any]]) -> None:
    rows_sorted = sorted(rows, key=lambda r: r.get("started") or "", reverse=True)
    lines: list[str] = [
        "# Kimi Sessions Index",
        "",
        f"_{len(rows_sorted)} conversations_  ·  generated {datetime.now().strftime('%Y-%m-%d %H:%M local')}",
        "",
        "| Started (mtime) | Title / first prompt | Project hash | File |",
        "|---|---|---|---|",
    ]
    for r in rows_sorted:
        title = (r.get("custom_title") or r.get("first_user") or "").replace("\n", " ").replace("|", "\\|").strip()
        if len(title) > 80:
            title = title[:77] + "…"
        rel = Path(r["md_path"]).relative_to(OUT_ROOT).as_posix()
        ph = (r.get("project_hash") or "")[:12]
        lines.append(
            f"| `{r.get('started') or ''}` | {title or '_(no user input)_'} | `{ph}` | [{rel}](./{rel}) |"
        )
    (OUT_ROOT / "README.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv: list[str]) -> int:
    OUT_ROOT.mkdir(parents=True, exist_ok=True)
    targets = list(iter_session_dirs())
    if not targets:
        print("No Kimi conversations found.", file=sys.stderr)
        return 1

    summaries: list[dict[str, Any]] = []
    for i, (src, dst) in enumerate(targets, 1):
        try:
            md, summary = convert_session(src, dst)
        except Exception as exc:
            print(f"[{i}/{len(targets)}] FAILED {src}: {exc}", file=sys.stderr)
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)

        # Slug + filename. Prefer custom_title.
        slug = make_slug(summary.get("custom_title") or summary.get("first_user"))
        ts = (summary.get("started") or "").replace(":", "-")
        ts_clean = ts[:19] if ts else ""
        first8 = src.name[:8]
        base = f"kimi-{ts_clean}-{first8}" if ts_clean else f"kimi-{first8}"
        new_stem = f"{base}--{slug}" if slug else base
        new_dst = dst.with_name(new_stem + ".md")
        # Clean up earlier slug variants for the same session so re-runs don't
        # leave orphans behind.
        for old in dst.parent.glob(f"{base}--*.md"):
            if old != new_dst:
                try:
                    old.unlink()
                except OSError:
                    pass
        dst = new_dst

        dst.write_text(md, encoding="utf-8")
        summary["md_path"] = str(dst)
        summary["src_dir"] = str(src)
        summaries.append(summary)
        if i % 10 == 0 or i == len(targets):
            print(f"[{i}/{len(targets)}] {dst.relative_to(OUT_ROOT)}")

    write_index(summaries)
    print(f"\nDone. {len(summaries)} conversations converted to {OUT_ROOT}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

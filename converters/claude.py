"""Convert Claude Code session JSONL files into readable markdown.

Reads:    ~/.claude/projects/<escaped-cwd>/<session-uuid>.jsonl
Writes:   ~/.claude/sessions_md/<escaped-cwd>/<filename>.md
          ~/.claude/sessions_md/README.md  (cross-project index)

Filename: claude-{startedTimestamp}-{first8uuid}--{slug}.md
- timestamp from first event's `timestamp`
- slug from the first non-meta user message
- collisions get suffixed with -N

Visible (always shown):
  - User and assistant text (the conversation)
Collapsed under <details>:
  - tool_use / tool_result pairs
  - assistant `thinking` blocks
  - system hook events, attachments (MCP delta etc)
  - isMeta=true user messages (skill loading payloads)
"""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

# Make the shared lib importable regardless of CWD.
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
SESSIONS_DIR = HOME / ".claude" / "projects"
OUT_ROOT = HOME / ".claude" / "sessions_md"
IMAGES_ROOT = OUT_ROOT / "images"
OUTPUTS_ROOT = OUT_ROOT / "outputs"


# ---------------------------------------------------------------------------
# Per-session conversion


def _content_text(item: dict[str, Any]) -> str:
    """Pull plain text out of a Claude content item."""
    if not isinstance(item, dict):
        return ""
    t = item.get("type")
    if t == "text":
        return item.get("text", "") or ""
    if t == "thinking":
        return item.get("thinking", "") or ""
    return ""


def _user_real_and_tool_results(content: Any) -> tuple[str, list[tuple[str, str]]]:
    """Return (real_user_text, [(tool_use_id, body_str), ...]).

    Claude's `user` events are overloaded — they hold either real human input
    or tool_result payloads. We separate them so tool results land in the
    collapsed activity log alongside their tool_use.
    """
    if isinstance(content, str):
        return content, []
    real_parts: list[str] = []
    results: list[tuple[str, str]] = []
    if isinstance(content, list):
        for item in content:
            if not isinstance(item, dict):
                continue
            t = item.get("type")
            if t == "text":
                real_parts.append(item.get("text", "") or "")
            elif t == "tool_result":
                tid = item.get("tool_use_id", "") or ""
                body = item.get("content", "")
                if isinstance(body, list):
                    chunks = []
                    for it in body:
                        if isinstance(it, dict):
                            if "text" in it:
                                chunks.append(it.get("text", "") or "")
                            elif it.get("type") == "image":
                                src = it.get("source", {}) or {}
                                chunks.append(f"_[image: {src.get('media_type', '')}]_")
                            else:
                                chunks.append(json.dumps(it, ensure_ascii=False))
                        else:
                            chunks.append(str(it))
                    body_str = "\n\n".join(chunks)
                else:
                    body_str = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
                results.append((tid, body_str))
    return "\n\n".join(p for p in real_parts if p).strip(), results


def convert_session(jsonl_path: Path, md_path: Path) -> tuple[str, dict[str, Any]]:
    """Return (markdown, summary_dict) for a single Claude Code session file."""

    out_lines: list[str] = []
    counters: Counter[str] = Counter()
    first_user = None
    first_event_ts = None
    last_event_ts = None
    cwd_seen: str = ""
    git_branch = ""
    version = ""
    session_id = jsonl_path.stem

    extractor = ImageExtractor(session_id, md_path, IMAGES_ROOT)
    out_ext = OutputExtractor(session_id, md_path, OUTPUTS_ROOT)

    tool_buf: list[str] = []
    tool_counts: Counter[str] = Counter()

    def push_tool(category: str, body: str) -> None:
        tool_counts[category] += 1
        tool_buf.append(body)

    def flush_tools() -> None:
        if not tool_buf:
            return
        order = [
            ("tool", "🔧", "工具调用"),
            ("thinking", "💭", "次思考"),
            ("system", "🪝", "系统/Hook"),
            ("attachment", "📎", "附件/MCP 注入"),
            ("meta", "🛠️", "Skill / Harness"),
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
                if first_event_ts is None:
                    first_event_ts = ts
            if not cwd_seen:
                cwd_seen = obj.get("cwd", "") or ""
            if not git_branch:
                git_branch = obj.get("gitBranch", "") or ""
            if not version:
                version = obj.get("version", "") or ""

            rec_type = obj.get("type")
            counters[rec_type or "?"] += 1

            # ---- noise: skip ----
            if rec_type in (
                "file-history-snapshot",
                "last-prompt",
                "permission-mode",
                "queue-operation",
            ):
                continue

            # ---- system: hook events etc, collapsed ----
            if rec_type == "system":
                subtype = obj.get("subtype", "")
                level = obj.get("level", "")
                push_tool(
                    "system",
                    f"**🪝 system / {subtype}** ({level})",
                )
                continue

            # ---- attachment: MCP/permission deltas etc, collapsed ----
            if rec_type == "attachment":
                att = obj.get("attachment") or {}
                att_type = att.get("type", "?") if isinstance(att, dict) else "?"
                if isinstance(att, dict):
                    summary_bits: list[str] = []
                    if "addedNames" in att:
                        names = att.get("addedNames") or []
                        summary_bits.append(f"added: {', '.join(names) or '—'}")
                    body_str = "; ".join(summary_bits) if summary_bits else att_type
                else:
                    body_str = str(att)[:200]
                push_tool("attachment", f"**📎 attachment / {att_type}** — {body_str}")
                continue

            msg = obj.get("message") or {}
            if not isinstance(msg, dict):
                continue

            # ---- user role ----
            if rec_type == "user":
                if obj.get("isMeta"):
                    # System-injected user message (skill loading, etc).
                    body = msg.get("content")
                    if isinstance(body, list):
                        bits: list[str] = []
                        for it in body:
                            if isinstance(it, dict) and "text" in it:
                                bits.append(it["text"])
                        text = "\n\n".join(bits)
                    elif isinstance(body, str):
                        text = body
                    else:
                        text = json.dumps(body, ensure_ascii=False)
                    rendered = render_tool_body(
                        text, extractor, out_ext, kind="meta", call_id="meta"
                    )
                    push_tool("meta", f"**🛠️ Meta context (skill / harness)**\n\n{rendered}")
                    continue

                real, tool_results = _user_real_and_tool_results(msg.get("content"))

                # Tool results always go into the activity log.
                for tid, body_str in tool_results:
                    rendered = render_tool_body(
                        render_function_output(body_str),
                        extractor,
                        out_ext,
                        kind="result",
                        call_id=tid,
                    )
                    push_tool(
                        "tool",
                        f"**↩️ Tool result** _(`{tid}`)_\n\n{rendered}",
                    )

                if real:
                    flush_tools()
                    if first_user is None:
                        first_user = real[:120]
                    out_lines.append("### 👤 User\n")
                    out_lines.append(real + "\n")
                continue

            # ---- assistant role ----
            if rec_type == "assistant":
                content = msg.get("content")
                if not isinstance(content, list):
                    continue
                visible_text_parts: list[str] = []
                for item in content:
                    if not isinstance(item, dict):
                        continue
                    t = item.get("type")
                    if t == "text":
                        text = item.get("text", "") or ""
                        if text.strip():
                            visible_text_parts.append(text)
                    elif t == "thinking":
                        thinking = item.get("thinking", "") or ""
                        if thinking.strip():
                            push_tool(
                                "thinking",
                                f"**💭 Thinking**\n\n{fence(thinking)}",
                            )
                    elif t == "tool_use":
                        name = item.get("name", "?")
                        tid = item.get("id", "")
                        args = item.get("input", {})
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
                    text = "\n\n".join(visible_text_parts)
                    out_lines.append("### 🤖 Assistant\n")
                    out_lines.append(text + "\n")
                continue

        flush_tools()

    # ----- Build markdown ----------------------------------------------------

    header_lines = [
        f"# Claude Code Session `{session_id}`",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| Started | `{short_iso(first_event_ts)}` |",
        f"| Ended | `{short_iso(last_event_ts)}` |",
        f"| CWD | `{cwd_seen}` |",
        f"| Git branch | `{git_branch}` |",
        f"| CLI version | `{version}` |",
        f"| Source file | `{jsonl_path}` |",
        "",
    ]
    if first_user:
        snippet = first_user.replace("\n", " ").strip()
        header_lines.insert(2, f"_First user prompt:_ **{snippet}**\n")

    md = "\n".join(header_lines) + "\n" + "\n".join(out_lines).rstrip() + "\n"

    summary = {
        "id": session_id,
        "started": first_event_ts,
        "ended": last_event_ts,
        "cwd": cwd_seen,
        "git_branch": git_branch,
        "version": version,
        "first_user": first_user,
        "events": dict(counters),
        "lines": sum(counters.values()),
    }
    return md, summary


# ---------------------------------------------------------------------------
# Driver


def iter_session_files() -> Iterable[tuple[Path, Path]]:
    if not SESSIONS_DIR.exists():
        return
    for project_dir in sorted(SESSIONS_DIR.iterdir()):
        if not project_dir.is_dir():
            continue
        for jsonl in sorted(project_dir.glob("*.jsonl")):
            out = OUT_ROOT / project_dir.name / (jsonl.stem + ".md")
            yield jsonl, out


def write_index(rows: list[dict[str, Any]]) -> None:
    rows_sorted = sorted(rows, key=lambda r: r.get("started") or "", reverse=True)
    lines: list[str] = [
        "# Claude Code Sessions Index",
        "",
        f"_{len(rows_sorted)} sessions_  ·  generated {datetime.now().strftime('%Y-%m-%d %H:%M local')}",
        "",
        "| Started | First user prompt | Project | File |",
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
        print("No Claude Code session files found.", file=sys.stderr)
        return 1

    summaries: list[dict[str, Any]] = []
    for i, (src, dst) in enumerate(targets, 1):
        try:
            md, summary = convert_session(src, dst)
        except Exception as exc:
            print(f"[{i}/{len(targets)}] FAILED {src}: {exc}", file=sys.stderr)
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)

        # Build a slug from the first real user prompt and rename dst.
        slug = make_slug(summary.get("first_user"))
        ts = (summary.get("started") or "").replace(":", "-").replace(".", "-")
        # Normalise to a Codex-like stem: rollout-YYYY-MM-DDTHH-MM-SS-FIRST8
        if ts:
            try:
                ts_clean = ts[:19]  # YYYY-MM-DDTHH-MM-SS
                # `started` is like "2026-03-27T02:13:02.740Z" (already colon-replaced above)
                base = f"claude-{ts_clean}-{src.stem[:8]}"
            except Exception:
                base = f"claude-{src.stem[:8]}"
        else:
            base = f"claude-{src.stem[:8]}"
        new_stem = f"{base}--{slug}" if slug else base
        new_dst = dst.with_name(new_stem + ".md")
        # Clean up any earlier slug variants for this same session so we don't
        # leave orphaned `<base>--<old-slug>.md` files lying around if the slug
        # changes (e.g. when the first user message is edited / re-derived).
        for old in dst.parent.glob(f"{base}--*.md"):
            if old != new_dst:
                try:
                    old.unlink()
                except OSError:
                    pass
        dst = new_dst

        dst.write_text(md, encoding="utf-8")
        summary["md_path"] = str(dst)
        summary["src_path"] = str(src)
        summaries.append(summary)
        if i % 10 == 0 or i == len(targets):
            print(f"[{i}/{len(targets)}] {dst.relative_to(OUT_ROOT)}")

    write_index(summaries)
    print(f"\nDone. {len(summaries)} sessions converted to {OUT_ROOT}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

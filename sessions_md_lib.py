"""Shared helpers for the three AI CLI session → markdown converters.

Exports:
- fence(text, lang)
- short_iso(ts)
- make_slug(text, max_chars=40)
- ImageExtractor (data: URL → standalone image files)
- OutputExtractor (long bodies → sidecar txt + preview/link)
- render_tool_body(text, image_extractor, output_extractor, *, kind, call_id, lang)
- render_function_args / render_function_output (JSON pretty helpers)
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

# Sidecar spill thresholds ----------------------------------------------------
LONG_OUTPUT_LINES = 80
LONG_OUTPUT_BYTES = 8 * 1024
PREVIEW_HEAD_LINES = 20
PREVIEW_TAIL_LINES = 5

_DATA_URL_RE = re.compile(r"data:image/([a-zA-Z0-9+.\-]+);base64,([A-Za-z0-9+/=]+)")
# Filename-illegal characters across Windows + POSIX, plus control chars.
_FILENAME_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def fence(text: str, lang: str = "") -> str:
    if text is None:
        text = ""
    if not isinstance(text, str):
        text = str(text)
    longest = 0
    for run in re.findall(r"`+", text):
        longest = max(longest, len(run))
    fence_marker = "`" * max(3, longest + 1)
    return f"{fence_marker}{lang}\n{text}\n{fence_marker}"


def short_iso(ts: str | None) -> str:
    if not ts:
        return ""
    try:
        clean = ts.replace("Z", "+00:00")
        dt = datetime.fromisoformat(clean)
        return dt.strftime("%Y-%m-%d %H:%M:%S UTC")
    except Exception:
        return ts


def make_slug(text: str | None, max_chars: int = 40) -> str:
    if not text:
        return ""
    text = text.strip()
    text = re.sub(r"\s+", " ", text)
    text = _FILENAME_BAD.sub("", text)
    text = text.replace("`", "").replace("\t", " ")
    if len(text) > max_chars:
        text = text[:max_chars]
    return text.strip(" .。·—-_")


def render_function_args(args: Any) -> str:
    if isinstance(args, str):
        try:
            obj = json.loads(args)
        except Exception:
            return args
        return json.dumps(obj, ensure_ascii=False, indent=2)
    return json.dumps(args, ensure_ascii=False, indent=2)


def render_function_output(output: Any) -> str:
    if isinstance(output, str):
        stripped = output.strip()
        if stripped.startswith("{") and '"output"' in stripped:
            try:
                obj = json.loads(stripped)
                if isinstance(obj, dict) and "output" in obj:
                    body = obj["output"]
                    meta = obj.get("metadata")
                    rendered = (
                        body
                        if isinstance(body, str)
                        else json.dumps(body, ensure_ascii=False, indent=2)
                    )
                    if meta:
                        rendered = f"{rendered}\n\n_metadata_: `{json.dumps(meta, ensure_ascii=False)}`"
                    return rendered
            except Exception:
                pass
        return output
    return json.dumps(output, ensure_ascii=False, indent=2)


class ImageExtractor:
    """Decode embedded data: URLs into standalone files keyed by content hash."""

    def __init__(self, session_id: str, md_path: Path, images_root: Path) -> None:
        self.session_id = session_id
        self.md_dir = md_path.parent
        self.dir = images_root / session_id
        self._counter = 0
        self._cache: dict[str, str] = {}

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
        try:
            rel = target.relative_to(self.md_dir).as_posix()
        except ValueError:
            from os.path import relpath
            rel = relpath(target, self.md_dir).replace("\\", "/")
        self._cache[digest] = rel
        return rel

    def render(self, raw: str) -> str:
        if not raw or "data:image" not in raw:
            return raw

        def repl(match: re.Match[str]) -> str:
            rel = self.store(match.group(1), match.group(2))
            return f"![image]({rel})"

        return _DATA_URL_RE.sub(repl, raw)

    def fenced_with_images(self, raw: str, lang: str = "") -> str:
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
    """Spill long tool outputs to sidecar text files; markdown keeps preview + link."""

    def __init__(self, session_id: str, md_path: Path, outputs_root: Path) -> None:
        self.session_id = session_id
        self.md_dir = md_path.parent
        self.dir = outputs_root / session_id
        self._counter = 0

    def _ensure_dir(self) -> None:
        if not self.dir.exists():
            self.dir.mkdir(parents=True, exist_ok=True)

    def _rel(self, target: Path) -> str:
        try:
            return target.relative_to(self.md_dir).as_posix()
        except ValueError:
            from os.path import relpath
            return relpath(target, self.md_dir).replace("\\", "/")

    def maybe_spill(
        self, body: str, *, kind: str = "out", call_id: str = "", lang: str = ""
    ) -> str:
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
        tail = (
            lines[-PREVIEW_TAIL_LINES:]
            if len(lines) > PREVIEW_HEAD_LINES + PREVIEW_TAIL_LINES
            else []
        )
        preview_parts = head[:]
        if tail:
            omitted = len(lines) - len(head) - len(tail)
            preview_parts.append(f"... [{omitted} more lines, see full output] ...")
            preview_parts.extend(tail)
        preview = "\n".join(preview_parts)
        size_kb = byte_count / 1024
        link_line = f"📄 完整内容（{line_count} 行 · {size_kb:.1f} KB）→ [`{filename}`]({rel})"
        return f"{link_line}\n\n{fence(preview, lang)}"


def render_tool_body(
    text: Any,
    image_extractor: ImageExtractor,
    output_extractor: OutputExtractor,
    *,
    kind: str,
    call_id: str,
    lang: str = "",
) -> str:
    """Either spill to sidecar (with preview + link) or fence inline."""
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

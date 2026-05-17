"""Tkinter GUI wrapper for chat_search.py.

Double-click to launch (use pythonw.exe on Windows so no console appears).
Reuses the search logic from the sibling chat_search module.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tkinter as tk
from argparse import Namespace
from pathlib import Path
from tkinter import ttk

# Make sibling chat_search importable regardless of CWD.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import chat_search as cs  # noqa: E402


CLI_OPTIONS = ["", "codex", "claude", "kimi"]
CLI_LABEL = {"": "全部", "codex": "🟦 Codex", "claude": "🟧 Claude", "kimi": "🟩 Kimi"}
BADGE = {"codex": "🟦 codex", "claude": "🟧 claude", "kimi": "🟩 kimi"}


class App:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        root.title("AI 对话搜索 · Codex / Claude Code / Kimi")
        root.geometry("1180x700")

        # ---- Top bar -------------------------------------------------------
        top = ttk.Frame(root, padding=10)
        top.pack(fill=tk.X)

        ttk.Label(top, text="搜索:").pack(side=tk.LEFT)
        self.query_var = tk.StringVar()
        entry = ttk.Entry(top, textvariable=self.query_var, width=42, font=("Microsoft YaHei", 12))
        entry.pack(side=tk.LEFT, padx=(4, 12))
        entry.bind("<Return>", lambda e: self.do_search())
        entry.focus()

        ttk.Label(top, text="CLI:").pack(side=tk.LEFT)
        self.cli_var = tk.StringVar(value="全部")
        cli_combo = ttk.Combobox(
            top,
            textvariable=self.cli_var,
            width=10,
            values=[CLI_LABEL[k] for k in CLI_OPTIONS],
            state="readonly",
        )
        cli_combo.pack(side=tk.LEFT, padx=(4, 12))

        self.name_only = tk.BooleanVar()
        ttk.Checkbutton(top, text="仅文件名", variable=self.name_only).pack(side=tk.LEFT, padx=4)

        self.fuzzy = tk.BooleanVar()
        ttk.Checkbutton(top, text="模糊匹配", variable=self.fuzzy).pack(side=tk.LEFT, padx=4)

        ttk.Label(top, text="日期 ≥").pack(side=tk.LEFT, padx=(12, 2))
        self.after_var = tk.StringVar()
        ttk.Entry(top, textvariable=self.after_var, width=11).pack(side=tk.LEFT)
        ttk.Label(top, text="≤").pack(side=tk.LEFT, padx=2)
        self.before_var = tk.StringVar()
        ttk.Entry(top, textvariable=self.before_var, width=11).pack(side=tk.LEFT)

        ttk.Button(top, text="搜索", command=self.do_search).pack(side=tk.LEFT, padx=12)

        # ---- Results tree --------------------------------------------------
        tree_frame = ttk.Frame(root, padding=(10, 0))
        tree_frame.pack(fill=tk.BOTH, expand=True)

        cols = ("badge", "ts", "score", "slug", "cwd")
        self.tree = ttk.Treeview(
            tree_frame, columns=cols, show="headings", selectmode="browse", height=15
        )
        self.tree.heading("badge", text="来源")
        self.tree.heading("ts", text="时间")
        self.tree.heading("score", text="得分")
        self.tree.heading("slug", text="标题 / 首条 prompt")
        self.tree.heading("cwd", text="cwd")
        self.tree.column("badge", width=110, anchor=tk.W)
        self.tree.column("ts", width=140, anchor=tk.W)
        self.tree.column("score", width=55, anchor=tk.E)
        self.tree.column("slug", width=560, anchor=tk.W)
        self.tree.column("cwd", width=260, anchor=tk.W)

        sb = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.LEFT, fill=tk.Y)

        self.tree.bind("<Double-Button-1>", lambda e: self.open_in_explorer())
        self.tree.bind("<<TreeviewSelect>>", self.on_select)

        # ---- Detail panel --------------------------------------------------
        detail = ttk.LabelFrame(root, text="详情", padding=8)
        detail.pack(fill=tk.X, padx=10, pady=10)

        self.detail_text = tk.Text(
            detail, height=8, wrap=tk.WORD, font=("Microsoft YaHei", 10)
        )
        self.detail_text.pack(fill=tk.X, side=tk.TOP)

        btns = ttk.Frame(detail)
        btns.pack(fill=tk.X, pady=(6, 0))

        ttk.Button(btns, text="📂 在 Explorer 显示", command=self.open_in_explorer).pack(side=tk.LEFT, padx=2)
        ttk.Button(btns, text="📝 打开 markdown", command=self.open_md).pack(side=tk.LEFT, padx=2)
        ttk.Button(btns, text="📋 复制 cd 命令", command=self.copy_cd).pack(side=tk.LEFT, padx=2)
        ttk.Button(btns, text="📋 复制 cwd", command=self.copy_cwd).pack(side=tk.LEFT, padx=2)
        ttk.Button(btns, text="🚀 在该 cwd 启动 cmd", command=self.open_cmd_at_cwd).pack(side=tk.LEFT, padx=2)

        # ---- Status --------------------------------------------------------
        self.status_var = tk.StringVar(value="准备就绪 · 输入关键词然后回车 (多个词为 AND)")
        ttk.Label(root, textvariable=self.status_var, anchor=tk.W, padding=6).pack(
            fill=tk.X, side=tk.BOTTOM
        )

        self.hits: list = []
        self.root_for = {cli: r for cli, r in cs.ROOTS}

    # -----------------------------------------------------------------------

    def _selected_cli_key(self) -> str | None:
        label = self.cli_var.get()
        for k, v in CLI_LABEL.items():
            if v == label:
                return k or None
        return None

    def do_search(self) -> None:
        q = self.query_var.get().strip()
        if not q:
            return
        tokens = q.split()
        args = Namespace(
            query=tokens,
            cli=self._selected_cli_key(),
            name_only=self.name_only.get(),
            content_only=False,
            fuzzy=self.fuzzy.get(),
            limit=50,
            snippet_len=120,
            after=(self.after_var.get().strip() or None),
            before=(self.before_var.get().strip() or None),
            verbose=False,
        )
        self.status_var.set(f"搜索中 · {' '.join(tokens)} ...")
        self.root.update_idletasks()
        try:
            hits = cs.search(args)
        except Exception as exc:
            self.status_var.set(f"出错: {exc}")
            return
        self.hits = hits
        self.tree.delete(*self.tree.get_children())
        for i, h in enumerate(hits):
            slug_disp = (h.slug or "(无 slug)")
            if len(slug_disp) > 90:
                slug_disp = slug_disp[:88] + "…"
            self.tree.insert(
                "",
                tk.END,
                iid=str(i),
                values=(
                    BADGE.get(h.cli, h.cli),
                    h.timestamp,
                    f"{h.score:.1f}",
                    slug_disp,
                    h.cwd,
                ),
            )
        self.status_var.set(
            f"找到 {len(hits)} 条 · 单击查看详情,双击在 Explorer 中显示"
        )
        self.detail_text.delete("1.0", tk.END)

    def _selected(self):
        sel = self.tree.selection()
        if not sel:
            return None
        try:
            return self.hits[int(sel[0])]
        except (ValueError, IndexError):
            return None

    def on_select(self, _event=None) -> None:
        h = self._selected()
        if not h:
            return
        self.detail_text.delete("1.0", tk.END)
        lines = [
            f"路径: {h.path}",
            f"cwd:  {h.cwd or '(未知)'}",
            f"CLI:  {h.cli}    时间: {h.timestamp}    得分: {h.score:.1f}",
        ]
        if h.name_hits:
            lines.append(f"文件名命中 token: {', '.join(h.name_hits)}")
        lines.append("")
        lines.append("--- 内容片段 ---")
        if h.content_hits:
            for snip, _ in h.content_hits[:3]:
                lines.append(f"• {snip}")
        else:
            lines.append("(无正文片段;只命中文件名)")
        self.detail_text.insert("1.0", "\n".join(lines))

    # ---- Actions -----------------------------------------------------------

    def open_in_explorer(self) -> None:
        h = self._selected()
        if not h:
            return
        subprocess.Popen(["explorer", f"/select,{h.path}"])

    def open_md(self) -> None:
        h = self._selected()
        if not h:
            return
        try:
            os.startfile(str(h.path))  # type: ignore[attr-defined]
        except OSError as exc:
            self.status_var.set(f"无法打开 markdown: {exc}")

    def copy_cd(self) -> None:
        h = self._selected()
        if not h:
            return
        if not h.cwd:
            self.status_var.set("该会话没有 cwd 信息")
            return
        cmd = f'cd "{h.cwd}"'
        self.root.clipboard_clear()
        self.root.clipboard_append(cmd)
        self.status_var.set(f"已复制: {cmd}")

    def copy_cwd(self) -> None:
        h = self._selected()
        if not h:
            return
        if not h.cwd:
            self.status_var.set("该会话没有 cwd 信息")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(h.cwd)
        self.status_var.set(f"已复制 cwd: {h.cwd}")

    def open_cmd_at_cwd(self) -> None:
        h = self._selected()
        if not h:
            return
        if not h.cwd:
            self.status_var.set("该会话没有 cwd 信息")
            return
        cwd = h.cwd
        if not Path(cwd).exists():
            self.status_var.set(f"目录不存在: {cwd}")
            return
        # Open a new cmd window starting in that directory
        subprocess.Popen(["cmd", "/K", f'cd /d "{cwd}"'], creationflags=0x00000010)
        self.status_var.set(f"已在 {cwd} 打开 cmd 窗口")


def main() -> None:
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista")
    except tk.TclError:
        pass
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()

"""Optional P2 stdlib Tkinter human review UI wrapping `closeout.review.HumanReviewSession`.

Unidirectionally imports `closeout`; core CLI remains fully usable on headless environments.
Never modifies Vault files or `USER.md`.
"""

from __future__ import annotations

import json
import sys
from typing import Any, Sequence

from closeout.boundaries import BoundaryError
from closeout.review import HumanReviewSession, ReviewError

from ._loopback import _SafeParser


class ReviewUIStateMachine:
    """Headless state controller enforcing inspect-before-decide review ordering."""

    def __init__(self, allowed_root: str, db_path: str) -> None:
        self.session = HumanReviewSession(allowed_root, db_path)
        self.items: list[dict[str, object]] = []
        self.selected_index: int | None = None
        self.inspected: set[str] = set()
        self.last_inspected: dict[str, object] | None = None
        self.refresh()

    def refresh(self) -> list[dict[str, object]]:
        view = self.session.grouped_view()
        self.items = list(view["candidate"]) + list(view["review"])
        if self.items:
            if self.selected_index is None or self.selected_index >= len(self.items):
                self.selected_index = 0
        else:
            self.selected_index = None
        return list(self.items)

    def current_item(self) -> dict[str, object] | None:
        if self.selected_index is None or not (0 <= self.selected_index < len(self.items)):
            return None
        return self.items[self.selected_index]

    def select(self, index: int) -> dict[str, object]:
        if isinstance(index, bool) or not isinstance(index, int) or index < 0 or index >= len(self.items):
            raise ReviewError("SELECTION_OUT_OF_RANGE")
        self.selected_index = index
        return dict(self.items[index])

    def is_current_inspected(self) -> bool:
        item = self.current_item()
        if item is None:
            return False
        fp = str(item.get("fingerprint") or "")
        return fp in self.inspected

    def inspect_current(self) -> dict[str, object]:
        item = self.current_item()
        if item is None:
            raise ReviewError("CANDIDATE_NOT_FOUND")
        fp = str(item["fingerprint"])
        record = self.session.inspect(fp)
        self.inspected.add(fp)
        self.last_inspected = record
        return dict(record)

    def decide_current(self, decision: str, note: str = "") -> dict[str, object]:
        item = self.current_item()
        if item is None:
            raise ReviewError("CANDIDATE_NOT_FOUND")
        fp = str(item["fingerprint"])
        rec = self.session.decide(fp, decision, note=note)
        self.refresh()
        out = dict(rec)
        out["vault_written"] = False
        return out

    def export_approved(
        self,
        export_dir: str,
        source_fingerprint: str,
        *,
        candidate_type: str = "preference",
        sensitivity: str = "internal",
        max_items: int = 5,
    ) -> dict[str, object]:
        return self.session.export_approved_batch(
            export_dir,
            source_fingerprint=source_fingerprint,
            candidate_type=candidate_type,
            sensitivity=sensitivity,
            max_items=max_items,
        )

    def counts(self) -> dict[str, int]:
        view = self.session.grouped_view()
        approved = self.session.approved_items()
        return {
            "candidate": len(view["candidate"]),
            "review": len(view["review"]),
            "pending": len(view["candidate"]) + len(view["review"]),
            "approved": len(approved),
        }


def build_tk_window(state: ReviewUIStateMachine, root: Any) -> dict[str, Any]:
    """Build standard-library Tkinter widgets bound to `state` (returns handles for tests)."""
    import tkinter as tk
    from tkinter import ttk

    root.title("PlainVault / 本心库 — 候选人工复核（仅隔离库，不写 Vault）")
    root.geometry("860x520")

    outer = ttk.Frame(root, padding=10)
    outer.pack(fill=tk.BOTH, expand=True)

    status_var = tk.StringVar(value="请先选中条目并点击“核对原文”，核对前禁止提交决定。")
    source_var = tk.StringVar(value="来源：—")
    note_var = tk.StringVar(value="")

    listbox = tk.Listbox(outer, width=34, exportselection=False)
    listbox.grid(row=0, column=0, rowspan=4, sticky="nsew", padx=(0, 10))

    ttk.Label(outer, textvariable=source_var).grid(row=0, column=1, sticky="w")
    preview = tk.Text(outer, wrap=tk.WORD, height=16, state=tk.DISABLED)
    preview.grid(row=1, column=1, sticky="nsew", pady=(4, 8))

    note_row = ttk.Frame(outer)
    note_row.grid(row=2, column=1, sticky="ew", pady=(0, 8))
    ttk.Label(note_row, text="人工备注：").pack(side=tk.LEFT)
    note_entry = ttk.Entry(note_row, textvariable=note_var)
    note_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)

    btn_row = ttk.Frame(outer)
    btn_row.grid(row=3, column=1, sticky="ew")

    btn_inspect = ttk.Button(btn_row, text="核对原文")
    btn_approve = ttk.Button(btn_row, text="批准候选", state=tk.DISABLED)
    btn_reject = ttk.Button(btn_row, text="驳回", state=tk.DISABLED)
    btn_needs = ttk.Button(btn_row, text="待补来源", state=tk.DISABLED)
    btn_refresh = ttk.Button(btn_row, text="刷新")

    for b in (btn_inspect, btn_approve, btn_reject, btn_needs, btn_refresh):
        b.pack(side=tk.LEFT, padx=(0, 6))

    ttk.Label(outer, textvariable=status_var).grid(row=4, column=0, columnspan=2, sticky="w", pady=(8, 0))

    outer.columnconfigure(1, weight=1)
    outer.rowconfigure(1, weight=1)

    def _set_preview(text: str) -> None:
        preview.configure(state=tk.NORMAL)
        preview.delete("1.0", tk.END)
        preview.insert("1.0", text)
        preview.configure(state=tk.DISABLED)

    def _sync_buttons() -> None:
        enabled = tk.NORMAL if state.is_current_inspected() else tk.DISABLED
        btn_approve.configure(state=enabled)
        btn_reject.configure(state=enabled)
        btn_needs.configure(state=enabled)

    def _reload_list() -> None:
        state.refresh()
        listbox.delete(0, tk.END)
        for idx, it in enumerate(state.items, start=1):
            label = f"[{it['status']}] {idx}. {str(it['provider'])}:{str(it['node'])}"
            listbox.insert(tk.END, label)
        cur = state.current_item()
        if cur is not None:
            listbox.selection_set(state.selected_index or 0)
            source_var.set(f"来源：{cur['source']}")
            _set_preview("（点击“核对原文”读取并锁定当前条目后，方可做出决定）")
        else:
            source_var.set("来源：—")
            _set_preview("当前没有待复核条目。")
        _sync_buttons()

    def on_select(_event: Any = None) -> None:
        sel = listbox.curselection()
        if not sel:
            return
        state.select(int(sel[0]))
        cur = state.current_item()
        if cur is not None:
            source_var.set(f"来源：{cur['source']}")
            if state.is_current_inspected():
                _set_preview(str(cur["raw"]))
            else:
                _set_preview("（点击“核对原文”读取并锁定当前条目后，方可做出决定）")
        _sync_buttons()

    def on_inspect() -> None:
        try:
            rec = state.inspect_current()
        except ReviewError as exc:
            status_var.set(f"核对失败：{exc}")
            return
        _set_preview(str(rec["text"]))
        status_var.set("已核对原文，可记录决定（不自动写入 Vault 或 USER.md）。")
        _sync_buttons()

    def _on_decide(decision: str) -> None:
        try:
            state.decide_current(decision, note=note_var.get())
        except ReviewError as exc:
            status_var.set(f"提交失败：{exc}")
            return
        note_var.set("")
        _reload_list()
        c = state.counts()
        status_var.set(f"已记录：{decision}（待复核 {c['pending']}，已批准 {c['approved']}，未写 Vault）。")

    btn_inspect.configure(command=on_inspect)
    btn_approve.configure(command=lambda: _on_decide("approved"))
    btn_reject.configure(command=lambda: _on_decide("rejected"))
    btn_needs.configure(command=lambda: _on_decide("needs_source"))
    btn_refresh.configure(command=_reload_list)
    listbox.bind("<<ListboxSelect>>", on_select)

    _reload_list()
    return {
        "listbox": listbox,
        "preview": preview,
        "note_entry": note_entry,
        "btn_inspect": btn_inspect,
        "btn_approve": btn_approve,
        "btn_reject": btn_reject,
        "btn_needs": btn_needs,
        "btn_refresh": btn_refresh,
        "status_var": status_var,
        "on_inspect": on_inspect,
        "on_approve": lambda: _on_decide("approved"),
    }


def launch_tk_ui(allowed_root: str, db_path: str) -> int:
    try:
        state = ReviewUIStateMachine(allowed_root, db_path)
    except (BoundaryError, ReviewError, ValueError) as exc:
        sys.stderr.write(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False) + "\n")
        return 1

    try:
        import tkinter as tk

        root = tk.Tk()
    except Exception:
        sys.stderr.write(
            json.dumps(
                {
                    "ok": False,
                    "error": "GUI_UNAVAILABLE",
                    "fallback_cli": "python -B -m closeout.cli review-list --root <dir> --db <path>",
                },
                ensure_ascii=False,
            )
            + "\n"
        )
        return 2

    build_tk_window(state, root)
    root.mainloop()
    return 0


def build_parser() -> _SafeParser:
    parser = _SafeParser(
        prog="extras.review_ui",
        description="Optional stdlib Tkinter UI for closeout human review (CLI fallback on headless).",
    )
    parser.add_argument("--root", required=True)
    parser.add_argument("--db", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    return launch_tk_ui(args.root, args.db)


if __name__ == "__main__":
    raise SystemExit(main())

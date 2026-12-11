"""Desktop file picker for the user-controlled research import."""

from __future__ import annotations

from pathlib import Path
from queue import Empty, Queue
import sqlite3
from threading import Thread

from .errors import AgentSyncError, UsageError
from .research_import import ARCHIVE_TYPES, TEXT_TYPES, ImportResult, import_report, research_destinations


def _entered_path(value: str) -> Path:
    value = value.strip()
    if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
        value = value[1:-1]
    return Path(value)


def launch(project: Path | None = None) -> None:
    try:
        import tkinter as tk
        from tkinter import filedialog, ttk
    except ImportError as exc:
        raise UsageError("The desktop import window needs Tk. Use moldarium research import FILE --project PATH instead.") from exc

    try:
        window = tk.Tk()
    except tk.TclError as exc:
        raise UsageError("Could not open the desktop window. Use moldarium research import FILE --project PATH instead.") from exc
    window.title("Moldarium · Import research")
    window.minsize(580, 280)
    window.columnconfigure(0, weight=1)
    body = ttk.Frame(window, padding=24)
    body.grid(sticky="nsew")
    body.columnconfigure(0, weight=1)

    status_text = "Text reports become searchable in the selected workspace."
    try:
        choices = research_destinations()
    except (AgentSyncError, OSError, ValueError):
        choices = []
        status_text = "Could not load workspace suggestions. Browse to an initialized workspace."
    if project is None and len(choices) == 1:
        project = choices[0]
    source_var = tk.StringVar()
    project_var = tk.StringVar(value=str(project) if project is not None else "")
    status = tk.StringVar(value=status_text)
    results: Queue[ImportResult | Exception] = Queue()
    running = False

    def pick_report() -> None:
        patterns = " ".join(f"*{suffix}" for suffix in TEXT_TYPES + ARCHIVE_TYPES)
        path = filedialog.askopenfilename(parent=window, title="Select report",
                                          filetypes=[("Research reports", patterns)])
        if path:
            source_var.set(path)

    def pick_workspace() -> None:
        path = filedialog.askdirectory(parent=window, title="Select initialized workspace")
        if path:
            project_var.set(path)

    def copy_and_index(source: Path, destination: Path) -> None:
        try:
            results.put(import_report(source, destination))
        except (AgentSyncError, OSError, RuntimeError, sqlite3.Error, ValueError) as exc:
            results.put(exc)

    def check_result() -> None:
        nonlocal running
        try:
            result = results.get_nowait()
        except Empty:
            window.after(100, check_result)
            return
        running = False
        for control in controls:
            control.configure(state="normal")
        status.set(result.message() if isinstance(result, ImportResult) else str(result))

    def start_import() -> None:
        nonlocal running
        if running:
            return
        if not source_var.get().strip() or not project_var.get().strip():
            status.set("Select a report and a destination workspace.")
            return
        source = _entered_path(source_var.get())
        destination = _entered_path(project_var.get())
        running = True
        for control in controls:
            control.configure(state="disabled")
        status.set("Importing report…")
        Thread(target=copy_and_index, args=(source, destination), daemon=False).start()
        window.after(100, check_result)

    ttk.Label(body, text="Import research", font=("TkDefaultFont", 18, "bold")).grid(
        row=0, column=0, columnspan=2, sticky="w", pady=(0, 16),
    )
    ttk.Label(body, text="Report file").grid(row=1, column=0, sticky="w")
    source_field = ttk.Entry(body, textvariable=source_var)
    source_field.grid(row=2, column=0, sticky="ew", pady=(4, 12))
    file_button = ttk.Button(body, text="Browse…", command=pick_report)
    file_button.grid(row=2, column=1, padx=(10, 0), pady=(4, 12))
    ttk.Label(body, text="Destination workspace").grid(row=3, column=0, sticky="w")
    project_field = ttk.Combobox(body, textvariable=project_var, values=[str(path) for path in choices])
    project_field.grid(row=4, column=0, sticky="ew", pady=(4, 16))
    folder_button = ttk.Button(body, text="Browse…", command=pick_workspace)
    folder_button.grid(row=4, column=1, padx=(10, 0), pady=(4, 16))
    import_button = ttk.Button(body, text="Import report", command=start_import)
    import_button.grid(row=5, column=0, columnspan=2, sticky="e")
    controls = (source_field, file_button, project_field, folder_button, import_button)
    ttk.Label(body, textvariable=status, wraplength=520).grid(
        row=6, column=0, columnspan=2, sticky="ew", pady=(12, 0),
    )
    source_field.focus_set()
    window.mainloop()

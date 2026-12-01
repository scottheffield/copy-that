"""The Import recording dialog (#45): name the meeting and check when it was recorded."""
from datetime import datetime
from pathlib import Path

import customtkinter as ctk

import meetings
from ui import theme
from ui.dialogs import _center, _owner, _set_icon

TIME_FORMATS = ("%b %d, %Y %I:%M %p", "%b %d %Y %I:%M %p", "%Y-%m-%d %I:%M %p", "%Y-%m-%d %H:%M",
                "%m/%d/%Y %I:%M %p", "%m/%d/%Y %H:%M", "%B %d, %Y %I:%M %p")


def when_text(started):
    """Dec 1, 2026 10:06 AM: no leading zeros, and one of the formats parse_when reads."""
    hour = started.hour % 12 or 12
    return f"{started:%b} {started.day}, {started.year} {hour}:{started:%M} {started:%p}"


def parse_when(text):
    """The datetime typed in the Recorded field, or None if it isn't one."""
    text = " ".join(str(text).replace(" at ", " ").split())
    for fmt in TIME_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def recorded_line(started, duration):
    line = when_text(started).replace(f"{started.year} ", f"{started.year} · ", 1)
    return f"{line} · {meetings.clock(duration)}" if duration else line


def import_dialog(root, path, info, on_import):
    """Ask for the new meeting's name; on_import(title, started) runs on Import.
    info: probe() of the file, {"started", "duration"}."""
    path = Path(path)
    owner = _owner(root)
    win = ctk.CTkToplevel(root)
    win.title("CopyThat · Import recording")
    win.resizable(False, False)
    win.configure(fg_color=theme.BG)
    win.attributes("-topmost", True)
    win.update_idletasks()
    theme.title_bar(win)
    _set_icon(win)
    state = {"started": info["started"], "editing": False}

    ctk.CTkLabel(win, text="Import recording", text_color=theme.TEXT,
                 font=ctk.CTkFont(size=18, weight="bold")).pack(anchor="w", padx=24, pady=(20, 12))
    ctk.CTkLabel(win, text="Name", text_color=theme.MUTED, anchor="w").pack(anchor="w", padx=24)
    name = ctk.CTkEntry(win, width=380, height=34, fg_color=theme.FIELD, border_color=theme.BORDER,
                        text_color=theme.TEXT)
    name.pack(anchor="w", padx=24, pady=(2, 14))
    name.insert(0, path.stem)

    details = ctk.CTkFrame(win, fg_color="transparent")
    details.pack(fill="x", padx=24)
    details.grid_columnconfigure(1, weight=1)
    ctk.CTkLabel(details, text="Recorded", text_color=theme.MUTED, anchor="w").grid(
        row=0, column=0, sticky="w", padx=(0, 16))
    recorded = ctk.CTkFrame(details, fg_color="transparent")
    recorded.grid(row=0, column=1, sticky="w")
    recorded_label = ctk.CTkLabel(recorded, text=recorded_line(state["started"], info.get("duration")),
                                  text_color=theme.TEXT, anchor="w")
    recorded_label.pack(side="left")
    when = ctk.CTkEntry(recorded, width=220, height=30, fg_color=theme.FIELD, border_color=theme.BORDER,
                        text_color=theme.TEXT)
    change = ctk.CTkLabel(recorded, text="Change", text_color=theme.ACCENT, cursor="hand2",
                          font=ctk.CTkFont(underline=True))
    change.pack(side="left", padx=(10, 0))
    ctk.CTkLabel(details, text="File", text_color=theme.MUTED, anchor="w").grid(
        row=1, column=0, sticky="w", padx=(0, 16), pady=(4, 0))
    ctk.CTkLabel(details, text=path.name, text_color=theme.TEXT, anchor="w").grid(
        row=1, column=1, sticky="w", pady=(4, 0))
    error = ctk.CTkLabel(win, text="", text_color=theme.ERROR, anchor="w")
    error.pack(anchor="w", padx=24)

    def edit_when(_event=None):
        state["editing"] = True
        recorded_label.pack_forget()
        change.pack_forget()
        when.pack(side="left")
        when.insert(0, when_text(state["started"]))
        when.focus_set()
        when.select_range(0, "end")

    change.bind("<Button-1>", edit_when)

    buttons = ctk.CTkFrame(win, fg_color="transparent")
    buttons.pack(fill="x", padx=24, pady=(8, 20))

    def do_import(_event=None):
        title = " ".join(name.get().split())
        if not title:
            error.configure(text="Give the meeting a name.")
            name.focus_set()
            return
        started = state["started"]
        if state["editing"]:
            started = parse_when(when.get())
            if started is None:
                error.configure(text="Type the time like Dec 1, 2026 10:06 AM.")
                when.focus_set()
                return
        win.destroy()
        on_import(title, started)

    ctk.CTkButton(buttons, text="Import", command=do_import, width=110,
                  fg_color=theme.ACCENT, hover_color=theme.ACCENT_HOVER,
                  text_color=theme.ON_ACCENT).pack(side="right", padx=(8, 0))
    ctk.CTkButton(buttons, text="Cancel", command=win.destroy, width=110,
                  fg_color=theme.SURFACE, hover_color=theme.SELECTED, text_color=theme.TEXT,
                  border_color=theme.BORDER, border_width=1).pack(side="right")
    win.bind("<Return>", do_import)
    win.bind("<Escape>", lambda _e: win.destroy())
    _center(win, owner)

    def focus_name():
        win.focus_force()
        name.focus_set()
        name.select_range(0, "end")

    win.after(50, focus_name)
    win._import = do_import  # For tests
    win._name, win._when, win._edit_when = name, when, edit_when
    return win

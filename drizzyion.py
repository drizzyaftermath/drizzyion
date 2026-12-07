"""
DrizzyIon - Aion 2 screen advisor with live overlay.

  F8  - scan the screen now, full advice in the main window
  F9  - start/stop LIVE mode (watches the screen, short tips in the overlay)
  F10 - lock/unlock the overlay (locked = clicks pass through to the game)

Also builds a step-by-step progression plan for your class and keeps the overlay
pointed at your current step.

Passive screenshots only - it never reads game memory or sends input to the game.
"""

import base64
import datetime as dt
import subprocess
import sys
import ctypes
import io
import json
import os
import queue
import re
import threading
import time
import tkinter as tk
from tkinter import ttk

import mss
from PIL import Image

MODEL = "claude-opus-5-5"
CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".drizzyion.json")
APP_DIR = os.path.dirname(os.path.abspath(__file__))
LIB_DIR = os.path.join(APP_DIR, "library")
MAX_IMG_SIDE = 1600       # downscale screenshots to save tokens
CHANGE_THRESHOLD = 6.0    # how different the screen must look before live mode calls Claude

CLASSES = [
    "Gladiator", "Templar", "Assassin", "Ranger",
    "Sorcerer", "Spiritmaster", "Cleric", "Chanter",
]

MODES = {
    "Auto (figure out what's on screen)":
        "Work out what screen this is (gear, item tooltip, skill tree, stigma, "
        "upgrade/enchant, shop, loot, stats, map, quest) and give the most useful advice for it.",
    "Gear / weapon comparison":
        "Compare the items shown (equipped vs. new, or the tooltips on screen). "
        "Say clearly which is better FOR MY CLASS AND BUILD and why, stat by stat, "
        "and whether it's worth swapping now.",
    "Upgrade / enchant priority":
        "Tell me what to upgrade/enchant/socket next and in what order, based on "
        "what's on screen. Flag anything that's a waste of materials.",
    "Skills / build / respec":
        "Review the skills / stigmas / talent / stat choices on screen for my class and "
        "playstyle. Recommend changes, a priority order, and whether I should reset/respec.",
    "Stats check":
        "Look at my character stats and tell me which stats I'm under/over-investing "
        "in for my class, and what to chase next.",
}

SYSTEM_PROMPT = """You are an expert Aion 2 (NCSoft, 2025) build and progression coach sitting next to the player.
You receive screenshots of their game plus their class, playstyle, goals and (sometimes) their progression plan.

Rules:
- Read the actual numbers and item names on screen. If something is unreadable or cut off, say so instead of guessing.
- Lead with what to DO. Verdict first, then short reasoning. Keep it skimmable - the player is mid-game.
- Tailor everything to their class and playstyle (PvE / PvP / both).
- If a skill/stat/stigma reset (respec) or a gear-path change would clearly help, say so explicitly and why.
- Keep advice consistent with their progression plan unless what you see shows the plan is wrong - then say so.
- You are given a LIBRARY of Aion 2 knowledge below (general systems, the player's class, and findings).
  Use it as your main reference. Findings override the guides. What you can read on screen overrides both.
- If the screen contradicts the library (different skill name, cap, cost, etc.), trust the screen and point it out.
- The library may lag behind patches. If web search is available and something seems outdated, check it.
- If the screen isn't an Aion 2 screen or has nothing useful, say so in one line.
"""

LIVE_INSTRUCTION = """LIVE MODE. This is a fresh screenshot of what I'm looking at right now.
Give me the overlay update as JSON:
- show: false if there's nothing new or useful to say about this screen (e.g. just running around, loading screen,
  not Aion 2). Then leave the other fields empty.
- do_now: the single most useful action for this exact screen, max ~12 words.
- tips: up to 3 very short tips (max ~12 words each) about what's on screen.
- reset: if I should reset/respec something or change gear path because of what's on screen, say what in a few
  words; otherwise empty string.
- step_done: true only if the screen clearly shows I've completed my CURRENT progression step.
- library_note: if the screen clearly shows a concrete game fact that is MISSING from or CONTRADICTS the library
  (exact skill/stigma name, enchant cap, cost, unlock level, stat cap...), state it in one short factual line.
  Otherwise empty string. Never put advice here."""

LIVE_SCHEMA = {
    "type": "object",
    "properties": {
        "show": {"type": "boolean"},
        "do_now": {"type": "string"},
        "tips": {"type": "array", "items": {"type": "string"}},
        "reset": {"type": "string"},
        "step_done": {"type": "boolean"},
        "library_note": {"type": "string"},
    },
    "required": ["show", "do_now", "tips", "reset", "step_done", "library_note"],
    "additionalProperties": False,
}

PLAN_INSTRUCTION = """Build me a progression plan for my character from where I am now (use the screenshot if it
shows my character/gear/level, plus my notes) to a strong endgame build for my class and focus.
Base it on the library (content gates, stat priorities, stigmas, spending rules).

Write a short intro (2-3 lines: target build + why), then the plan as a numbered list of 8-15 concrete steps,
in order, each ONE line starting with "1.", "2.", etc. Each step should be a clear goal I can check off
(e.g. "Reach level 30 via main story, keep skill points in X", "Farm Y dungeon for Z weapon, enchant to +10").
Include when to reset/respec skills or stats, if ever. After the list, add a short 'Avoid' section."""


# ---------------------------------------------------------------- helpers
def load_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except OSError:
        pass


def _read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def library_text(cls):
    """General + class + findings, as one block (stable per class so it caches well)."""
    meta = _read(os.path.join(LIB_DIR, "meta.json")).strip()
    parts = [f"=== LIBRARY meta: {meta} ===",
             _read(os.path.join(LIB_DIR, "general.md")),
             _read(os.path.join(LIB_DIR, "classes", f"{cls.lower()}.md")) or f"(no class file for {cls})",
             _read(os.path.join(LIB_DIR, "findings.md"))]
    return "\n\n".join(p for p in parts if p)


def add_finding(note, source):
    note = " ".join(note.split())
    path = os.path.join(LIB_DIR, "findings.md")
    existing = _read(path)
    if not note or note.lower() in existing.lower():
        return False
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"- [{dt.date.today().isoformat()}] [{source}] {note}\n")
    return True


def grab_image(monitor_index):
    with mss.mss() as sct:
        mons = sct.monitors  # [0] = all monitors, [1..] = each monitor
        idx = monitor_index if 0 < monitor_index < len(mons) else 1
        shot = sct.grab(mons[idx])
        return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")


def encode_image(img):
    img = img.copy()
    img.thumbnail((MAX_IMG_SIDE, MAX_IMG_SIDE))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return base64.standard_b64encode(buf.getvalue()).decode("ascii")


def fingerprint(img):
    return img.convert("L").resize((80, 45)).tobytes()


def screen_diff(a, b):
    if a is None or b is None:
        return 999.0
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


def image_block(b64):
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": b64}}


def hwnd_of(widget):
    widget.update_idletasks()
    return ctypes.windll.user32.GetParent(widget.winfo_id()) or widget.winfo_id()


def hide_from_capture(widget):
    """Keep our own windows out of screenshots (Windows 10 2004+), so Claude doesn't read its own tips."""
    try:
        ctypes.windll.user32.SetWindowDisplayAffinity(hwnd_of(widget), 0x11)  # WDA_EXCLUDEFROMCAPTURE
    except Exception:  # noqa: BLE001
        pass


def set_click_through(widget, enabled):
    try:
        u = ctypes.windll.user32
        h = hwnd_of(widget)
        style = u.GetWindowLongW(h, -20)  # GWL_EXSTYLE
        style |= 0x80000  # WS_EX_LAYERED
        style = style | 0x20 if enabled else style & ~0x20  # WS_EX_TRANSPARENT
        u.SetWindowLongW(h, -20, style)
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------- overlay
class Overlay:
    BG = "#111418"

    def __init__(self, root, cfg):
        self.win = tk.Toplevel(root)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.attributes("-alpha", cfg.get("overlay_alpha", 0.82))
        self.win.configure(bg=self.BG)
        self.win.geometry(cfg.get("overlay_geometry", "380x220+40+120"))
        self.locked = False

        self.header = tk.Label(self.win, text="DrizzyIon  -  F10 lock/unlock, drag to move",
                               bg="#1d2633", fg="#8fa6c2", font=("Segoe UI", 8), anchor="w", padx=6)
        self.header.pack(fill="x")
        self.step = tk.Label(self.win, text="", bg=self.BG, fg="#ffd166", font=("Segoe UI", 10, "bold"),
                             justify="left", anchor="w", wraplength=360, padx=8, pady=2)
        self.step.pack(fill="x")
        self.body = tk.Label(self.win, text="Press F9 for live tips, F8 to scan.", bg=self.BG, fg="#e8eef5",
                             font=("Segoe UI", 10), justify="left", anchor="nw", wraplength=360, padx=8, pady=4)
        self.body.pack(fill="both", expand=True)
        self.reset = tk.Label(self.win, text="", bg=self.BG, fg="#ff6b6b", font=("Segoe UI", 10, "bold"),
                              justify="left", anchor="w", wraplength=360, padx=8)
        self.reset.pack(fill="x")
        self.foot = tk.Label(self.win, text="", bg=self.BG, fg="#6c7a89", font=("Segoe UI", 8), anchor="e", padx=6)
        self.foot.pack(fill="x")

        for w in (self.win, self.header, self.step, self.body, self.reset, self.foot):
            w.bind("<ButtonPress-1>", self._start_drag)
            w.bind("<B1-Motion>", self._drag)
        self.win.bind("<Configure>", lambda e: self._rewrap())
        hide_from_capture(self.win)

    def _start_drag(self, e):
        self._dx, self._dy = e.x_root - self.win.winfo_x(), e.y_root - self.win.winfo_y()

    def _drag(self, e):
        self.win.geometry(f"+{e.x_root - self._dx}+{e.y_root - self._dy}")

    def _rewrap(self):
        w = max(self.win.winfo_width() - 20, 150)
        for lbl in (self.step, self.body, self.reset):
            lbl.config(wraplength=w)

    def toggle_lock(self):
        self.locked = not self.locked
        set_click_through(self.win, self.locked)
        self.header.config(text="DrizzyIon  -  locked (F10 to unlock)" if self.locked
                           else "DrizzyIon  -  F10 lock/unlock, drag to move")

    def set_step(self, text):
        self.step.config(text=text)

    def set_tips(self, do_now, tips, reset):
        lines = []
        if do_now:
            lines.append(f"> {do_now}")
        lines += [f"- {t}" for t in tips if t]
        self.body.config(text="\n".join(lines) or "...")
        self.reset.config(text=f"RESET: {reset}" if reset else "")
        self.foot.config(text=time.strftime("updated %H:%M:%S"))

    def set_status(self, text):
        self.foot.config(text=text)

    def show(self, visible):
        (self.win.deiconify if visible else self.win.withdraw)()


# ---------------------------------------------------------------- main app
class App:
    def __init__(self, root):
        self.root = root
        self.cfg = load_config()
        self.client = None
        self.messages = []          # main-window conversation (scan + follow-ups)
        self.busy = False           # a main-window request is running
        self.live_busy = False      # a live-overlay request is running
        self.live = False
        self.last_fp = None
        self.ui_q = queue.Queue()
        self.plan_steps = self.cfg.get("plan_steps", [])
        self.plan_idx = self.cfg.get("plan_idx", 0)
        self.pending_plan_text = None

        root.title("DrizzyIon - Aion 2 Advisor")
        root.geometry(self.cfg.get("geometry", "560x800"))
        root.attributes("-topmost", True)
        root.protocol("WM_DELETE_WINDOW", self.on_close)

        # --- character
        top = ttk.LabelFrame(root, text="Character", padding=6)
        top.pack(fill="x", padx=6, pady=(6, 0))
        ttk.Label(top, text="Class").grid(row=0, column=0, sticky="w")
        self.class_var = tk.StringVar(value=self.cfg.get("class", CLASSES[0]))
        ttk.Combobox(top, textvariable=self.class_var, values=CLASSES, width=14).grid(row=0, column=1, sticky="w")
        ttk.Label(top, text="Level").grid(row=0, column=2, sticky="e", padx=(8, 0))
        self.level_var = tk.StringVar(value=self.cfg.get("level", ""))
        ttk.Entry(top, textvariable=self.level_var, width=6).grid(row=0, column=3, sticky="w")
        ttk.Label(top, text="Focus").grid(row=1, column=0, sticky="w")
        self.focus_var = tk.StringVar(value=self.cfg.get("focus", "PvE"))
        ttk.Combobox(top, textvariable=self.focus_var, values=["PvE", "PvP", "Both"], width=14,
                     state="readonly").grid(row=1, column=1, sticky="w")
        ttk.Label(top, text="Monitor").grid(row=1, column=2, sticky="e", padx=(8, 0))
        self.mon_var = tk.StringVar(value=str(self.cfg.get("monitor", 1)))
        ttk.Spinbox(top, from_=1, to=6, textvariable=self.mon_var, width=4).grid(row=1, column=3, sticky="w")
        ttk.Label(top, text="Notes").grid(row=2, column=0, sticky="nw")
        self.notes = tk.Text(top, height=3, width=50, wrap="word")
        self.notes.grid(row=2, column=1, columnspan=3, sticky="we", pady=2)
        self.notes.insert("1.0", self.cfg.get("notes", "e.g. main weapon, stat goals, budget, what content I'm doing"))

        # --- progression
        prog = ttk.LabelFrame(root, text="Progression path", padding=6)
        prog.pack(fill="x", padx=6, pady=(6, 0))
        self.step_lbl = ttk.Label(prog, text="", wraplength=520, justify="left")
        self.step_lbl.pack(fill="x")
        pb = ttk.Frame(prog)
        pb.pack(fill="x", pady=(4, 0))
        ttk.Button(pb, text="Build / rebuild plan", command=self.build_plan).pack(side="left")
        ttk.Button(pb, text="< Prev", command=lambda: self.move_step(-1)).pack(side="left", padx=(8, 0))
        ttk.Button(pb, text="Step done  >", command=lambda: self.move_step(1)).pack(side="left", padx=4)
        ttk.Button(pb, text="Show all steps", command=self.show_plan).pack(side="left")

        # --- scanning / live
        scan = ttk.LabelFrame(root, text="Scan & live overlay", padding=6)
        scan.pack(fill="x", padx=6, pady=(6, 0))
        ttk.Label(scan, text="Scan mode").grid(row=0, column=0, sticky="w")
        self.mode_var = tk.StringVar(value=self.cfg.get("mode", list(MODES)[0]))
        ttk.Combobox(scan, textvariable=self.mode_var, values=list(MODES), width=42,
                     state="readonly").grid(row=0, column=1, columnspan=4, sticky="w")
        self.web_var = tk.BooleanVar(value=self.cfg.get("web", False))
        ttk.Checkbutton(scan, text="Also search the web (slower, costs more; library is used either way)",
                        variable=self.web_var).grid(row=1, column=1, columnspan=4, sticky="w")
        ttk.Label(scan, text="Live check every").grid(row=2, column=0, sticky="w")
        self.interval_var = tk.StringVar(value=str(self.cfg.get("interval", 8)))
        ttk.Spinbox(scan, from_=3, to=120, textvariable=self.interval_var, width=5).grid(row=2, column=1, sticky="w")
        ttk.Label(scan, text="sec (only calls Claude when the screen changes)").grid(row=2, column=2, columnspan=3,
                                                                                    sticky="w")
        self.overlay_var = tk.BooleanVar(value=self.cfg.get("overlay", True))
        ttk.Checkbutton(scan, text="Show overlay", variable=self.overlay_var,
                        command=lambda: self.overlay.show(self.overlay_var.get())).grid(row=3, column=1, sticky="w")

        btns = ttk.Frame(root, padding=(6, 6, 6, 0))
        btns.pack(fill="x")
        self.scan_btn = ttk.Button(btns, text="Scan now [F8]", command=self.scan)
        self.scan_btn.pack(side="left")
        self.live_btn = ttk.Button(btns, text="Start live [F9]", command=self.toggle_live)
        self.live_btn.pack(side="left", padx=4)
        ttk.Button(btns, text="Lock overlay [F10]", command=lambda: self.overlay.toggle_lock()).pack(side="left")
        ttk.Button(btns, text="Clear", command=self.clear).pack(side="left", padx=4)
        ttk.Button(btns, text="Update library", command=self.update_library).pack(side="left")
        self.status = ttk.Label(btns, text="Ready")
        self.status.pack(side="right")

        self.out = tk.Text(root, wrap="word", font=("Segoe UI", 10))
        self.out.pack(fill="both", expand=True, padx=6, pady=6)
        self.out.tag_configure("you", foreground="#2a6fdb", font=("Segoe UI", 10, "bold"))

        ask = ttk.Frame(root, padding=(6, 0, 6, 6))
        ask.pack(fill="x")
        self.ask_var = tk.StringVar()
        entry = ttk.Entry(ask, textvariable=self.ask_var)
        entry.pack(side="left", fill="x", expand=True)
        entry.bind("<Return>", lambda e: self.follow_up())
        ttk.Button(ask, text="Ask", command=self.follow_up).pack(side="left", padx=(4, 0))
        ttk.Button(ask, text="Save as finding", command=self.save_finding).pack(side="left", padx=(4, 0))

        self.overlay = Overlay(root, self.cfg)
        self.overlay.show(self.overlay_var.get())
        hide_from_capture(root)
        self.refresh_step()

        self.write(
            "1) Set your class/level/notes.  2) Hit 'Build / rebuild plan' for a progression path.\n"
            "3) F9 = live tips in the overlay, F8 = full scan here, F10 = lock overlay (click-through).\n"
            "Run Aion 2 in Borderless Windowed so the overlay shows over it and screenshots aren't black.\n\n"
        )
        self.setup_hotkeys()
        self.root.after(50, self.pump)

    # ---------- plumbing
    def setup_hotkeys(self):
        try:
            import keyboard
            keyboard.add_hotkey("f8", lambda: self.ui_q.put(("call", self.scan)))
            keyboard.add_hotkey("f9", lambda: self.ui_q.put(("call", self.toggle_live)))
            keyboard.add_hotkey("f10", lambda: self.ui_q.put(("call", self.overlay.toggle_lock)))
        except Exception as e:  # noqa: BLE001
            self.write(f"(Global hotkeys unavailable: {e}. Use the buttons, or run as admin.)\n\n")

    def write(self, text, tag=None):
        self.out.insert("end", text, tag)
        self.out.see("end")

    def pump(self):
        try:
            while True:
                kind, data = self.ui_q.get_nowait()
                if kind == "text":
                    self.write(data)
                elif kind == "status":
                    self.status.config(text=data)
                elif kind == "call":
                    data()
                elif kind == "done":
                    self.busy = False
                    self.scan_btn.state(["!disabled"])
                    self.status.config(text="Live" if self.live else "Ready")
                    self.write("\n\n" + "-" * 40 + "\n\n")
                    if self.pending_plan_text is not None:
                        self.finish_plan(self.pending_plan_text)
                        self.pending_plan_text = None
                elif kind == "live":
                    self.apply_live(data)
        except queue.Empty:
            pass
        self.root.after(50, self.pump)

    def get_client(self):
        if self.client is None:
            import anthropic  # loaded on first use (slow import)

            self.client = anthropic.Anthropic()
        return self.client

    def current_step_text(self):
        if not self.plan_steps:
            return ""
        i = min(self.plan_idx, len(self.plan_steps) - 1)
        return f"Step {i + 1}/{len(self.plan_steps)}: {self.plan_steps[i]}"

    def player_context(self):
        notes = self.notes.get("1.0", "end").strip()
        lvl = self.level_var.get().strip()
        ctx = (f"My class: {self.class_var.get()}" + (f", level {lvl}" if lvl else "")
               + f". Focus: {self.focus_var.get()}.\nNotes: {notes}")
        if self.plan_steps:
            plan = "\n".join(f"{n + 1}. {s}" for n, s in enumerate(self.plan_steps))
            ctx += f"\n\nMy progression plan:\n{plan}\nCURRENT {self.current_step_text()}"
        return ctx

    def system_blocks(self):
        return [
            {"type": "text", "text": SYSTEM_PROMPT},
            {"type": "text", "text": library_text(self.class_var.get()), "cache_control": {"type": "ephemeral"}},
        ]

    def clear(self):
        self.messages = []
        self.out.delete("1.0", "end")

    def capture(self):
        return grab_image(int(self.mon_var.get() or 1))

    # ---------- progression
    def refresh_step(self):
        txt = self.current_step_text() or "No plan yet - click 'Build / rebuild plan'."
        self.step_lbl.config(text=txt)
        self.overlay.set_step(self.current_step_text())

    def move_step(self, d):
        if not self.plan_steps:
            return
        self.plan_idx = max(0, min(len(self.plan_steps) - 1, self.plan_idx + d))
        self.refresh_step()
        self.save()

    def show_plan(self):
        if not self.plan_steps:
            self.write("No plan yet.\n\n")
            return
        self.write("Your progression plan:\n", "you")
        for n, s in enumerate(self.plan_steps):
            mark = ">>" if n == self.plan_idx else ("ok" if n < self.plan_idx else "  ")
            self.write(f" {mark} {n + 1}. {s}\n")
        self.write("\n")

    def build_plan(self):
        if self.busy:
            return
        self.save()
        try:
            img = encode_image(self.capture())
        except Exception as e:  # noqa: BLE001
            self.write(f"Screenshot failed: {e}\n\n")
            return
        notes = self.notes.get("1.0", "end").strip()
        lvl = self.level_var.get().strip()
        ctx = (f"My class: {self.class_var.get()}" + (f", level {lvl}" if lvl else "")
               + f". Focus: {self.focus_var.get()}.\nNotes: {notes}")
        self.messages = [{"role": "user", "content": [image_block(img), {"type": "text",
                          "text": f"{ctx}\n\n{PLAN_INSTRUCTION}"}]}]
        self.write("[Building progression plan]\n", "you")
        self.start_main_request(is_plan=True)

    def finish_plan(self, text):
        steps = [m.group(1).strip() for m in re.finditer(r"^\s*\d{1,2}[.)]\s+(.+)$", text, re.MULTILINE)]
        steps = [re.sub(r"\*\*", "", s) for s in steps]
        if len(steps) >= 3:
            self.plan_steps, self.plan_idx = steps, 0
            self.refresh_step()
            self.save()
            self.write(f"Saved {len(steps)} steps. Use 'Step done' to advance (live mode will also suggest it).\n\n")
        else:
            self.write("Couldn't pull numbered steps out of that answer - try 'Build / rebuild plan' again.\n\n")

    # ---------- full scan / chat (main window)
    def scan(self):
        if self.busy:
            return
        self.save()
        self.status.config(text="Capturing...")
        try:
            img = encode_image(self.capture())
        except Exception as e:  # noqa: BLE001
            self.write(f"Screenshot failed: {e}\n\n")
            self.status.config(text="Ready")
            return
        instruction = MODES.get(self.mode_var.get(), list(MODES.values())[0])
        self.messages = [{"role": "user", "content": [image_block(img), {"type": "text",
                          "text": f"{self.player_context()}\n\nTask: {instruction}"}]}]
        self.write(f"[Scan - {self.mode_var.get()}]\n", "you")
        self.start_main_request()

    def follow_up(self):
        q = self.ask_var.get().strip()
        if not q or self.busy:
            return
        self.ask_var.set("")
        if not self.messages:
            self.messages = [{"role": "user", "content": f"{self.player_context()}\n\n{q}"}]
        else:
            self.messages.append({"role": "user", "content": q})
        self.write(f"You: {q}\n", "you")
        self.start_main_request()

    def save_finding(self):
        note = self.ask_var.get().strip()
        if not note:
            self.write("Type something you confirmed in game into the box, then click 'Save as finding'.\n\n")
            return
        self.ask_var.set("")
        self.write(f"[Finding saved] {note}\n\n" if add_finding(note, "you") else "Already in findings.\n\n")

    def update_library(self):
        """Open the updater agent in its own console so you can watch and review it."""
        script = os.path.join(APP_DIR, "update_library.py")
        cmd = (f'"{sys.executable}" "{script}" & "{sys.executable}" "{script}" --diff & echo. & '
               f'echo Review above. Run:  python update_library.py --apply   (or --discard) & cmd /k')
        try:
            subprocess.Popen(["cmd", "/c", cmd], cwd=APP_DIR, creationflags=subprocess.CREATE_NEW_CONSOLE)
            self.write("Library updater started in a new window (takes a few minutes, ~$2-4 for everything).\n\n")
        except Exception as e:  # noqa: BLE001
            self.write(f"Couldn't start updater: {e}\n\n")

    def start_main_request(self, is_plan=False):
        self.busy = True
        self.scan_btn.state(["disabled"])
        self.status.config(text="Thinking...")
        self.main_system = self.system_blocks()
        threading.Thread(target=self.main_worker, args=(self.web_var.get(), is_plan), daemon=True).start()

    def main_worker(self, use_web, is_plan):
        collected = []
        try:
            client = self.get_client()
            tools = [{"type": "web_search_20260209", "name": "web_search", "max_uses": 4}] if use_web else []
            for _ in range(5):  # loops only on pause_turn (long web-search turns)
                kwargs = dict(
                    model=MODEL, max_tokens=16000, system=self.main_system,
                    thinking={"type": "adaptive"},
                    output_config={"effort": "high" if is_plan else "medium"},
                    betas=["server-side-fallback-2026-07-01"], fallbacks="default",
                    messages=self.messages,
                )
                if tools:
                    kwargs["tools"] = tools
                with client.beta.messages.stream(**kwargs) as stream:
                    for event in stream:
                        if event.type == "content_block_start":
                            if event.content_block.type == "server_tool_use":
                                self.ui_q.put(("status", "Searching web..."))
                            elif event.content_block.type == "text":
                                self.ui_q.put(("status", "Answering..."))
                        elif event.type == "content_block_delta" and event.delta.type == "text_delta":
                            collected.append(event.delta.text)
                            self.ui_q.put(("text", event.delta.text))
                    final = stream.get_final_message()
                self.messages.append({"role": "assistant", "content": final.content})
                if final.stop_reason == "pause_turn":
                    continue
                if final.stop_reason == "refusal":
                    self.ui_q.put(("text", "\n(Claude declined this one - try a different screen or question.)"))
                break
            if is_plan:
                self.pending_plan_text = "".join(collected)
        except Exception as e:  # noqa: BLE001
            self.ui_q.put(("text", "\n" + describe_error(e)))
        finally:
            self.ui_q.put(("done", None))

    # ---------- live overlay
    def toggle_live(self):
        self.live = not self.live
        self.live_btn.config(text="Stop live [F9]" if self.live else "Start live [F9]")
        self.status.config(text="Live" if self.live else "Ready")
        self.overlay.set_status("live: watching..." if self.live else "live off (F9)")
        if self.live:
            if not self.overlay_var.get():
                self.overlay_var.set(True)
                self.overlay.show(True)
            self.last_fp = None
            self.save()
            self.live_tick()

    def live_tick(self):
        if not self.live:
            return
        try:
            interval = max(3, int(self.interval_var.get() or 8))
        except ValueError:
            interval = 8
        if not self.live_busy:
            try:
                img = self.capture()
                fp = fingerprint(img)
                if screen_diff(fp, self.last_fp) >= CHANGE_THRESHOLD:
                    self.last_fp = fp
                    self.live_busy = True
                    self.overlay.set_status("live: reading screen...")
                    content = [image_block(encode_image(img)),
                               {"type": "text", "text": f"{self.player_context()}\n\n{LIVE_INSTRUCTION}"}]
                    threading.Thread(target=self.live_worker, args=(content, self.system_blocks()),
                                     daemon=True).start()
            except Exception as e:  # noqa: BLE001
                self.overlay.set_status(f"capture error: {e}")
        self.root.after(interval * 1000, self.live_tick)

    def live_worker(self, content, system):
        try:
            resp = self.get_client().beta.messages.create(
                model=MODEL, max_tokens=4000, system=system,
                thinking={"type": "adaptive"},
                output_config={"effort": "low", "format": {"type": "json_schema", "schema": LIVE_SCHEMA}},
                betas=["server-side-fallback-2026-07-01"], fallbacks="default",
                messages=[{"role": "user", "content": content}],
            )
            if resp.stop_reason == "refusal":
                self.ui_q.put(("live", {"error": "declined"}))
                return
            text = "".join(b.text for b in resp.content if b.type == "text")
            self.ui_q.put(("live", json.loads(text)))
        except Exception as e:  # noqa: BLE001
            self.ui_q.put(("live", {"error": describe_error(e)}))

    def apply_live(self, data):
        self.live_busy = False
        if "error" in data:
            self.overlay.set_status(f"live: {data['error'][:60]}")
            return
        if not data.get("show"):
            self.overlay.set_status(time.strftime("live: nothing new  %H:%M:%S"))
            return
        self.overlay.set_tips(data.get("do_now", ""), data.get("tips", [])[:3], data.get("reset", ""))
        note = (data.get("library_note") or "").strip()
        if note and add_finding(note, "advisor"):
            self.write(f"[New finding saved] {note}\n\n")
        if data.get("step_done") and self.plan_steps and self.plan_idx < len(self.plan_steps) - 1:
            self.overlay.set_step(self.current_step_text() + "   (looks done? click 'Step done')")

    # ---------- persistence
    def save(self):
        self.cfg.update({
            "class": self.class_var.get(), "level": self.level_var.get(), "focus": self.focus_var.get(),
            "monitor": int(self.mon_var.get() or 1), "notes": self.notes.get("1.0", "end").strip(),
            "mode": self.mode_var.get(), "web": self.web_var.get(), "overlay": self.overlay_var.get(),
            "interval": self.interval_var.get(), "geometry": self.root.geometry(),
            "overlay_geometry": self.overlay.win.geometry(),
            "plan_steps": self.plan_steps, "plan_idx": self.plan_idx,
        })
        save_config(self.cfg)

    def on_close(self):
        self.live = False
        self.save()
        self.root.destroy()


def describe_error(e):
    import anthropic

    if isinstance(e, anthropic.AuthenticationError) or "authentication method" in str(e):
        return "No valid API credentials. Set ANTHROPIC_API_KEY (see README) and restart."
    if isinstance(e, anthropic.RateLimitError):
        return "Rate limited - wait a moment and try again."
    if isinstance(e, anthropic.APIStatusError):
        return f"API error {e.status_code}: {e.message}"
    if isinstance(e, anthropic.APIConnectionError):
        return "Couldn't reach the API - check your internet."
    if isinstance(e, json.JSONDecodeError):
        return "Bad response format, will retry on next screen change."
    return f"Error: {e}"


def main():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # sharp text + correct coords on scaled displays
    except Exception:  # noqa: BLE001
        pass
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()

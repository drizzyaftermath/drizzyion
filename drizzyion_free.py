"""
DrizzyIon FREE - offline Aion 2 advisor. No API key, no cost.

Reads your screen with Windows' built-in OCR, figures out what you're looking at
(item tooltips / comparisons, enchant, Daevanion, stigmas, skills, shops, stats,
dismantle) and gives advice from the local library (library/*.md + rules.json).

  F8  - scan now (details in the main window)
  F9  - live mode (overlay updates when the screen changes)
  F10 - lock/unlock overlay (locked = click-through)

Passive screenshots only - never reads game memory or sends input to the game.
"""

import asyncio
import datetime as dt
import json
import os
import queue
import re
import threading
import time
import tkinter as tk
import urllib.request
from tkinter import ttk

from drizzyion import (CLASSES, LIB_DIR, Overlay, add_finding, fingerprint, grab_image, hide_from_capture,
                       load_config, save_config, screen_diff)

CHANGE_THRESHOLD = 4.0
REPO_RAW = "https://raw.githubusercontent.com/drizzyaftermath/drizzyion/main/library/"
LIB_FILES = ["meta.json", "rules.json", "general.md", "sources.md"] + [f"classes/{c.lower()}.md" for c in CLASSES]


# ---------------------------------------------------------------- OCR (Windows built-in)
class Ocr:
    def __init__(self):
        from winrt.windows.media.ocr import OcrEngine
        self.engine = OcrEngine.try_create_from_user_profile_languages()
        if self.engine is None:
            raise RuntimeError("Windows OCR has no language installed (Settings > Time & Language > Language)")

    async def _run(self, img):
        from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
        from winrt.windows.storage.streams import DataWriter
        rgba = img.convert("RGBA")
        w, h = rgba.size
        dw = DataWriter()
        dw.write_bytes(rgba.tobytes("raw", "BGRA"))
        bmp = SoftwareBitmap.create_copy_from_buffer(dw.detach_buffer(), BitmapPixelFormat.BGRA8, w, h,
                                                     BitmapAlphaMode.PREMULTIPLIED)
        result = await self.engine.recognize_async(bmp)
        lines = []
        for ln in result.lines:
            rects = [wd.bounding_rect for wd in ln.words]
            if not rects:
                continue
            x = min(r.x for r in rects)
            y = min(r.y for r in rects)
            x2 = max(r.x + r.width for r in rects)
            y2 = max(r.y + r.height for r in rects)
            lines.append({"text": ln.text, "x": x, "y": y, "w": x2 - x, "h": y2 - y})
        return lines

    def read(self, img, score=None):
        """OCR at 1x and 2x and keep the better reading of each line.
        2x catches small text (e.g. '52%') that 1x drops; 1x keeps ranges like '320-410' intact."""
        limit = 4800  # Windows OCR max dimension is 10000; keep 2x under it
        if max(img.size) > limit:
            img = img.copy()
            img.thumbnail((limit, limit))
        base = asyncio.run(self._run(img))
        if max(img.size) * 2 > 10000:
            return base, img.size
        big = asyncio.run(self._run(img.resize((img.width * 2, img.height * 2))))
        for ln in big:
            for k in ("x", "y", "w", "h"):
                ln[k] /= 2
        score = score or (lambda t: len(re.findall(r"\d", t)))
        merged, used = [], set()
        for ln in base:
            twin = None
            for i, b in enumerate(big):
                if i not in used and abs(b["y"] - ln["y"]) < max(ln["h"], 8) * 0.6 and abs(b["x"] - ln["x"]) < 40:
                    twin = i
                    break
            if twin is not None:
                used.add(twin)
                merged.append(big[twin] if score(big[twin]["text"]) > score(ln["text"]) else ln)
            else:
                merged.append(ln)
        merged += [b for i, b in enumerate(big) if i not in used]
        return merged, img.size


# ---------------------------------------------------------------- library
def read_text(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def load_rules():
    try:
        return json.loads(read_text(os.path.join(LIB_DIR, "rules.json")))
    except ValueError:
        return {}


def class_sheet(cls):
    """Parse '- **Label:** text' bullets of a class file into {label_lower: text}."""
    md = read_text(os.path.join(LIB_DIR, "classes", f"{cls.lower()}.md"))
    out = {}
    for m in re.finditer(r"^- \*\*(.+?):\*\*\s*(.+)$", md, re.M):
        out[m.group(1).strip().lower()] = m.group(2).strip()
    return out


def first_part(text, stop=("PvP", "At 45", "Options")):
    """Text up to the first 'PvP...' style sentence."""
    for s in stop:
        i = text.find(s)
        if i > 0:
            text = text[:i]
    return text.strip().rstrip(".;, ")


def next_weekly_reset(now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    days = (2 - now.weekday()) % 7  # Wednesday
    reset = (now + dt.timedelta(days=days)).replace(hour=7, minute=0, second=0, microsecond=0)
    if reset <= now:
        reset += dt.timedelta(days=7)
    return reset - now


# ---------------------------------------------------------------- advice engine
NUM = r"([+-]?\d[\d,]*(?:\.\d+)?)(?:\s*[-~]\s*(\d[\d,]*))?\s*(%)?"


class Advice:
    def __init__(self, kind, do_now="", tips=None, warn="", details=""):
        self.kind, self.do_now, self.tips, self.warn, self.details = kind, do_now, tips or [], warn, details


class Engine:
    def __init__(self):
        self.reload()

    def reload(self):
        self.rules = load_rules()
        aliases = []
        for canon, names in self.rules.get("stat_aliases", {}).items():
            for n in names:
                aliases.append((n, canon))
        aliases.sort(key=lambda a: -len(a[0]))  # longest first: "critical hit resist" before "critical hit"
        self.alias_re = [(re.compile(r"(?<![a-z])" + re.escape(n) + r"(?![a-z])\s*[:+]?\s*" + NUM, re.I), canon)
                         for n, canon in aliases]

    # ---- parsing
    def parse_stats(self, text):
        stats, taken = {}, []
        for rx, canon in self.alias_re:
            for m in rx.finditer(text):
                if any(a <= m.start() < b for a, b in taken):
                    continue
                taken.append((m.start(), m.end()))
                lo = float(m.group(1).replace(",", ""))
                hi = m.group(2)
                val = (lo + float(hi.replace(",", ""))) / 2 if hi else lo
                stats[canon] = stats.get(canon, 0) + val
        return stats

    def items_from_lines(self, lines, width):
        """Group OCR lines into columns (tooltips side by side), keep columns that contain stats."""
        if not lines:
            return []
        lines = sorted(lines, key=lambda l: l["x"])
        cols, cur = [], [lines[0]]
        for ln in lines[1:]:
            if ln["x"] - max(c["x"] for c in cur) > width * 0.12:
                cols.append(cur)
                cur = [ln]
            else:
                cur.append(ln)
        cols.append(cur)
        items = []
        for col in cols:
            col.sort(key=lambda l: l["y"])
            stats, name, equipped = {}, "", False
            for ln in col:
                s = self.parse_stats(ln["text"])
                if s:
                    for k, v in s.items():
                        stats[k] = stats.get(k, 0) + v
                elif (not name and len(ln["text"]) > 3 and not re.fullmatch(r"[\d\W]+", ln["text"])
                      and ln["text"].strip().lower() not in ("equipped", "currently equipped", "equipped item")):
                    name = ln["text"]
                if "equipped" in ln["text"].lower():
                    equipped = True
            if len(stats) >= 2:
                items.append({"name": name or "item", "stats": stats, "equipped": equipped,
                              "plus": int(m.group(1)) if (m := re.search(r"\+(\d{1,2})\b", name)) else None})
        return items

    # ---- helpers
    def weights(self, cls, focus):
        c = self.rules.get("classes", {}).get(cls, {})
        if focus == "PvP":
            return c.get("pvp", {})
        if focus == "Both":
            w = dict(c.get("pve", {}))
            for k, v in c.get("pvp", {}).items():
                w[k] = max(w.get(k, 0), v * 0.8)
            return w
        return c.get("pve", {})

    def weapon_mismatch(self, cls, name):
        n = name.lower()
        mine = self.rules.get("classes", {}).get(cls, {}).get("weapon", [])
        for other, data in self.rules.get("classes", {}).items():
            if other == cls:
                continue
            for w in data.get("weapon", []):
                if re.search(rf"\b{re.escape(w)}\b", n) and not any(m in n for m in mine):
                    return f"'{name}' looks like a {other} weapon ({w}) - not for {cls}"
        return ""

    # ---- screen handlers
    def compare(self, items, cls, focus):
        w = self.weights(cls, focus)
        eq = [i for i in items if i["equipped"]]
        cur = eq[0] if eq else items[0]
        new = next(i for i in items if i is not cur)
        score, parts = 0.0, []
        for stat in sorted(set(cur["stats"]) | set(new["stats"])):
            a, b = cur["stats"].get(stat, 0), new["stats"].get(stat, 0)
            if a == b:
                continue
            rel = max(-0.5, min(0.5, (b - a) / max(abs(a), abs(b), 1)))  # clip: one lost roll can't dominate
            wt = w.get(stat, 0.3)
            score += wt * rel
            parts.append((wt * rel, stat, a, b))
        parts.sort(key=lambda p: -abs(p[0]))
        label_cur = "equipped" if eq else "left"
        if score > 0.15:
            verdict = f"UPGRADE: '{new['name']}' beats {label_cur} for {cls} {focus}"
        elif score < -0.15:
            verdict = f"KEEP {label_cur} '{cur['name']}' - new one is worse for you"
        else:
            verdict = "SIDEGRADE: about even - pick the one with your #1 stat higher"
        tips = [f"{'+' if c > 0 else '-'} {s}: {a:g} -> {b:g}" for c, s, a, b in parts[:3]]
        warn = self.weapon_mismatch(cls, new["name"])
        top2 = sorted(w, key=lambda s: -w[s])[:2]
        lost = [s for s in top2 if cur["stats"].get(s, 0) > 0 and new["stats"].get(s, 0) == 0]
        if not warn and lost:
            warn = f"New item drops your key stat: {', '.join(lost)}"
        if not warn and new.get("plus") is None and (cur.get("plus") or 0) >= 10:
            warn = "Current item is enchanted: use a Transfer Stone instead of re-enchanting"
        details = "\n".join(f"  {s}: {a:g} -> {b:g}  (weight {w.get(s, 0.3):g})" for _, s, a, b in parts)
        return Advice("comparison", verdict, tips, warn, f"{verdict}\n{details}\nScore {score:+.2f}")

    def tooltip(self, item, cls, focus):
        w = self.weights(cls, focus)
        good = sorted((s for s in item["stats"] if w.get(s, 0) >= 3), key=lambda s: -w[s])
        meh = [s for s in item["stats"] if w.get(s, 0) < 2]
        warn = self.weapon_mismatch(cls, item["name"])
        if len(good) >= 2:
            do = f"Good stats for {cls}: {', '.join(good[:3])}"
        elif good:
            do = f"OK: has {good[0]}, but mostly off-stats for {cls}"
        else:
            do = f"Weak fit for {cls} - none of your key stats"
        tips = [f"Low value for you: {', '.join(meh[:3])}"] if meh else []
        top = sorted(w, key=lambda s: -w[s])[:4]
        tips.append("Your priority: " + " > ".join(top))
        return Advice("tooltip", do, tips, warn, f"{item['name']}\n{item['stats']}")

    def enchant(self, text, cls):
        e = self.rules.get("enchant", {})
        stop = e.get("stop_at", 10)
        plus = [int(p) for p in re.findall(r"\+(\d{1,2})\b", text) if int(p) <= 30]
        cur = max(plus) if plus else None
        tips = ["Failed attempts only cost mats (no break/downgrade)",
                "Enchant a cheap gold item and Transfer it later"]
        warn = ""
        if cur is None:
            do = f"Take gear you'll replace to +{stop}, then stop"
        elif cur < stop:
            do = f"Go ahead: +{cur} -> +{stop} is cheap/safe"
        else:
            do = f"At +{cur}: only continue on long-term pieces (weapon, bracelets)"
            warn = f"Past +{stop} costs climb fast - don't do this on leveling gear"
        return Advice("enchant", do, tips, warn)

    def daevanion(self, cls, sheet):
        d = first_part(sheet.get("daevanion", ""), stop=("At 45",))
        return Advice("daevanion", "Node order: " + (d[:120] or "see class file"),
                      ["Only take nodes for skills you actually use", "PvE board: Damage Boost > Tolerance",
                       "Respec = 500 Kinah per node (refund outer first)"])

    def stigma(self, cls, sheet, focus):
        key = "stigmas pve"
        s = sheet.get(key, "")
        pve = first_part(s)
        pvp = s[s.find("PvP"):] if "PvP" in s else ""
        do = ("PvP: " + pvp[:110]) if focus == "PvP" and pvp else ("Slot: " + pve[:120])
        return Advice("stigma", do, ["Level stigmas from day one, focus ONE PvE set",
                                     "Slots open Lv 22 / 27 / 32 / 37"],
                      "Stigma reset cost unconfirmed on Global - don't spread shards" if focus == "Both" else "")

    def skills(self, cls, sheet):
        return Advice("skills", "Core: " + first_part(sheet.get("core skills", ""))[:120],
                      ["Skill point reset is FREE - use PvE/PvP presets",
                       "Pick an effect in every unlocked specialty slot (Lv 8/12/20)",
                       "Skill points cap at Lv 10; Daevanion adds +4"])

    def shop(self, text):
        low = text.lower()
        hits = []
        for r in self.rules.get("shop_rules", []):
            if any(m in low for m in r["match"]):
                hits.append(f"{r['verdict']}: {r['match'][0]} - {r['why']}")
        do = hits[0] if hits else "Priority: Daevanion crystals > stigma shards > enchant stones"
        return Advice("shop", do, hits[1:4], "Don't spend Abyss Points on early PvP gear")

    def stats_screen(self, text, cls, focus):
        stats = self.parse_stats(text)
        caps = self.rules.get("stat_caps", {})
        tips, warn = [], ""
        for stat, cap in caps.items():
            m = re.search(re.escape(stat) + r"\D{0,6}(\d+(?:\.\d+)?)\s*%", text, re.I)
            if m:
                v = float(m.group(1))
                if v >= cap:
                    warn = f"{stat} {v:g}% is at/over the {cap}% cap - move stats elsewhere"
                else:
                    tips.append(f"{stat} {v:g}% (cap {cap}%)")
        w = self.weights(cls, focus)
        top = " > ".join(sorted(w, key=lambda s: -w[s])[:5])
        return Advice("stats", f"Chase: {top}", tips[:3], warn, f"Parsed: {stats}")

    def dismantle(self):
        return Advice("dismantle", "Check filters before mass-dismantling",
                      ["Extraction returns mats, NOT the Kinah spent", "Keep Arcana cards as donors",
                       "Keep unusable yellow items (100% soul-bind reroll)", "PvP necklaces/earrings refund ~90% AP"])

    def gates(self, text):
        m = re.search(r"(?:item level|battle power|combat power|\bIL\b)\D{0,8}(\d{3,4})", text, re.I)
        if not m:
            return ""
        il = int(m.group(1))
        nxt = [g for g in self.rules.get("content_gates", []) if g["il"] > il]
        open_now = [g for g in self.rules.get("content_gates", []) if g["il"] <= il]
        msg = f"IL {il}: "
        if open_now:
            msg += f"you can run {open_now[-1]['what']}. "
        if nxt:
            msg += f"Next at {nxt[0]['il']}: {nxt[0]['what']}"
        return msg

    def findings_for(self, text):
        low = text.lower()
        out = []
        for line in read_text(os.path.join(LIB_DIR, "findings.md")).splitlines():
            if not line.startswith("- ["):
                continue
            words = [w for w in re.findall(r"[a-z]{5,}", line.lower()) if w not in ("advisor", "global")]
            if sum(1 for w in set(words) if w in low) >= 2:
                out.append(re.sub(r"^- \[[^\]]*\] \[[^\]]*\] ", "", line))
        return out[:2]

    # ---- main entry
    def analyze(self, lines, size, cls, focus):
        text = "\n".join(l["text"] for l in lines)
        low = text.lower()
        sheet = class_sheet(cls)
        items = self.items_from_lines(lines, size[0])
        scores = {k: sum(low.count(w) for w in kws) for k, kws in self.rules.get("screens", {}).items()}
        best = max(scores, key=scores.get) if scores else None
        if best and scores[best] == 0:
            best = None

        if best == "enchant":
            adv = self.enchant(text, cls)
        elif len(items) >= 2:
            adv = self.compare(items[:2], cls, focus)
        elif best == "daevanion":
            adv = self.daevanion(cls, sheet)
        elif best == "stigma":
            adv = self.stigma(cls, sheet, focus)
        elif best == "skills":
            adv = self.skills(cls, sheet)
        elif best == "shop":
            adv = self.shop(text)
        elif best == "dismantle":
            adv = self.dismantle()
        elif best == "stats":
            adv = self.stats_screen(text, cls, focus)
        elif len(items) == 1:
            adv = self.tooltip(items[0], cls, focus)
        else:
            return None
        gate = self.gates(text)
        if gate and len(adv.tips) < 3:
            adv.tips.append(gate)
        for f in self.findings_for(text):
            adv.tips.insert(0, "Finding: " + f)
        adv.tips = adv.tips[:3]
        return adv

    def plan(self, cls):
        sheet = class_sheet(cls)
        weapon = sheet.get("weapon", "")
        bis = re.search(r"Best in slot:\s*([^(.]+)", weapon)
        fields = {
            "core_skills": re.sub(r"\s*\([^)]*\)", "", first_part(sheet.get("core skills", "your core skills")))[:110],
            "stigmas_pve": first_part(sheet.get("stigmas pve", "your PvE stigmas"))[:110],
            "daevanion": first_part(sheet.get("daevanion", "class nodes"), stop=("At 45",))[:110],
            "gear": first_part(sheet.get("gear", "your class set"))[:90],
            "bis": bis.group(1).strip() if bis else "your best-in-slot weapon",
        }
        return [s.format(**fields) for s in self.rules.get("plan_template", [])]


# ---------------------------------------------------------------- app
class FreeApp:
    def __init__(self, root):
        self.root = root
        self.cfg = load_config()
        self.engine = Engine()
        self.ocr = None
        self.ocr_error = ""
        self.live = False
        self.busy = False
        self.last_fp = None
        self.last_lines = []
        self.q = queue.Queue()
        self.plan_idx = self.cfg.get("free_plan_idx", 0)

        root.title("DrizzyIon FREE - Aion 2 Advisor (offline)")
        root.geometry(self.cfg.get("free_geometry", "540x720"))
        root.attributes("-topmost", True)
        root.protocol("WM_DELETE_WINDOW", self.on_close)

        top = ttk.LabelFrame(root, text="Character", padding=6)
        top.pack(fill="x", padx=6, pady=(6, 0))
        ttk.Label(top, text="Class").grid(row=0, column=0, sticky="w")
        self.class_var = tk.StringVar(value=self.cfg.get("class", CLASSES[0]))
        cb = ttk.Combobox(top, textvariable=self.class_var, values=CLASSES, width=14, state="readonly")
        cb.grid(row=0, column=1, sticky="w")
        cb.bind("<<ComboboxSelected>>", lambda e: self.class_changed())
        ttk.Label(top, text="Focus").grid(row=0, column=2, sticky="e", padx=(8, 0))
        self.focus_var = tk.StringVar(value=self.cfg.get("focus", "PvE"))
        ttk.Combobox(top, textvariable=self.focus_var, values=["PvE", "PvP", "Both"], width=6,
                     state="readonly").grid(row=0, column=3, sticky="w")
        ttk.Label(top, text="Monitor").grid(row=1, column=0, sticky="w")
        self.mon_var = tk.StringVar(value=str(self.cfg.get("monitor", 1)))
        ttk.Spinbox(top, from_=1, to=6, textvariable=self.mon_var, width=4).grid(row=1, column=1, sticky="w")
        ttk.Label(top, text="Live every").grid(row=1, column=2, sticky="e", padx=(8, 0))
        self.interval_var = tk.StringVar(value=str(self.cfg.get("free_interval", 3)))
        ttk.Spinbox(top, from_=1, to=60, textvariable=self.interval_var, width=4).grid(row=1, column=3, sticky="w")

        prog = ttk.LabelFrame(root, text="Progression path", padding=6)
        prog.pack(fill="x", padx=6, pady=(6, 0))
        self.step_lbl = ttk.Label(prog, text="", wraplength=500, justify="left")
        self.step_lbl.pack(fill="x")
        pb = ttk.Frame(prog)
        pb.pack(fill="x", pady=(4, 0))
        ttk.Button(pb, text="< Prev", command=lambda: self.move_step(-1)).pack(side="left")
        ttk.Button(pb, text="Step done  >", command=lambda: self.move_step(1)).pack(side="left", padx=4)
        ttk.Button(pb, text="Show plan", command=self.show_plan).pack(side="left")
        ttk.Button(pb, text="Class sheet", command=self.show_sheet).pack(side="left", padx=4)

        btns = ttk.Frame(root, padding=(6, 6, 6, 0))
        btns.pack(fill="x")
        ttk.Button(btns, text="Scan [F8]", command=self.scan).pack(side="left")
        self.live_btn = ttk.Button(btns, text="Start live [F9]", command=self.toggle_live)
        self.live_btn.pack(side="left", padx=4)
        ttk.Button(btns, text="Lock overlay [F10]", command=lambda: self.overlay.toggle_lock()).pack(side="left")
        ttk.Button(btns, text="Get latest library", command=self.update_library).pack(side="left", padx=4)
        self.status = ttk.Label(btns, text="Ready")
        self.status.pack(side="right")

        self.out = tk.Text(root, wrap="word", font=("Segoe UI", 10))
        self.out.pack(fill="both", expand=True, padx=6, pady=6)
        self.out.tag_configure("h", foreground="#2a6fdb", font=("Segoe UI", 10, "bold"))
        self.out.tag_configure("warn", foreground="#d03030", font=("Segoe UI", 10, "bold"))

        fb = ttk.Frame(root, padding=(6, 0, 6, 6))
        fb.pack(fill="x")
        self.find_var = tk.StringVar()
        ttk.Entry(fb, textvariable=self.find_var).pack(side="left", fill="x", expand=True)
        ttk.Button(fb, text="Save as finding", command=self.save_finding).pack(side="left", padx=(4, 0))
        ttk.Button(fb, text="Save OCR text", command=self.dump_ocr).pack(side="left", padx=(4, 0))

        self.overlay = Overlay(root, self.cfg)
        hide_from_capture(root)
        self.refresh_step()
        self.write("FREE mode: everything runs on your PC with Windows OCR + the local library. No key, no cost.\n"
                   "Open a tooltip / enchant / stigma / Daevanion / shop / stats screen and press F8, or F9 for live.\n"
                   "Run the game in Borderless Windowed. Game language should be English for best results.\n\n")
        threading.Thread(target=self.init_ocr, daemon=True).start()
        self.setup_hotkeys()
        self.tick_clock()
        root.after(50, self.pump)

    # ---------- plumbing
    def init_ocr(self):
        try:
            self.ocr = Ocr()
            self.q.put(("status", "Ready (OCR loaded)"))
        except Exception as e:  # noqa: BLE001
            self.ocr_error = str(e)
            self.q.put(("text", (f"OCR unavailable: {e}\nInstall with: pip install -r requirements-free.txt\n\n", "warn")))

    def setup_hotkeys(self):
        try:
            import keyboard
            keyboard.add_hotkey("f8", lambda: self.q.put(("call", self.scan)))
            keyboard.add_hotkey("f9", lambda: self.q.put(("call", self.toggle_live)))
            keyboard.add_hotkey("f10", lambda: self.q.put(("call", self.overlay.toggle_lock)))
        except Exception as e:  # noqa: BLE001
            self.write(f"(Global hotkeys unavailable: {e}. Use the buttons, or run as admin.)\n\n")

    def write(self, text, tag=None):
        self.out.insert("end", text, tag)
        self.out.see("end")

    def pump(self):
        try:
            while True:
                kind, data = self.q.get_nowait()
                if kind == "text":
                    self.write(*data) if isinstance(data, tuple) else self.write(data)
                elif kind == "status":
                    self.status.config(text=data)
                elif kind == "call":
                    data()
                elif kind == "result":
                    self.show_result(*data)
        except queue.Empty:
            pass
        self.root.after(50, self.pump)

    def tick_clock(self):
        left = next_weekly_reset()
        h = int(left.total_seconds() // 3600)
        self.overlay.header.config(text=f"DrizzyIon FREE  -  weekly reset in {h // 24}d {h % 24}h"
                                   + ("  (locked)" if self.overlay.locked else ""))
        self.root.after(60_000, self.tick_clock)

    # ---------- progression
    def class_changed(self):
        self.plan_idx = 0
        self.refresh_step()
        self.save()

    def plan_steps(self):
        return self.engine.plan(self.class_var.get())

    def refresh_step(self):
        steps = self.plan_steps()
        if not steps:
            return
        self.plan_idx = max(0, min(self.plan_idx, len(steps) - 1))
        txt = f"Step {self.plan_idx + 1}/{len(steps)}: {steps[self.plan_idx]}"
        self.step_lbl.config(text=txt)
        self.overlay.set_step(txt)

    def move_step(self, d):
        self.plan_idx += d
        self.refresh_step()
        self.save()

    def show_plan(self):
        self.write(f"{self.class_var.get()} progression plan\n", "h")
        for n, s in enumerate(self.plan_steps()):
            mark = ">>" if n == self.plan_idx else ("ok" if n < self.plan_idx else "  ")
            self.write(f" {mark} {n + 1}. {s}\n")
        self.write("\nWeekly routine:\n", "h")
        for r in self.engine.rules.get("routine", []):
            self.write(f" - {r}\n")
        self.write("\n")

    def show_sheet(self):
        self.write(f"{self.class_var.get()} class sheet\n", "h")
        for k, v in class_sheet(self.class_var.get()).items():
            self.write(f"{k.title()}: ", "h")
            self.write(v + "\n")
        self.write("\n")

    # ---------- scanning
    def capture(self):
        return grab_image(int(self.mon_var.get() or 1))

    def scan(self):
        self.run_scan(self.capture(), manual=True)

    def run_scan(self, img, manual):
        if self.busy:
            if manual:  # a live read is in flight; try again shortly
                self.root.after(300, lambda: self.run_scan(img, manual))
            return
        if self.ocr is None:
            if manual:
                self.write(f"OCR not ready{': ' + self.ocr_error if self.ocr_error else ' yet'}\n\n", "warn")
            return
        self.busy = True
        self.status.config(text="Reading screen...")
        cls, focus = self.class_var.get(), self.focus_var.get()

        def work():
            try:
                lines, size = self.ocr.read(img, score=lambda t: len(self.engine.parse_stats(t)))
                adv = self.engine.analyze(lines, size, cls, focus)
                self.q.put(("result", (lines, adv, manual)))
            except Exception as e:  # noqa: BLE001
                self.q.put(("text", (f"Scan error: {e}\n\n", "warn")))
                self.q.put(("result", ([], None, False)))

        threading.Thread(target=work, daemon=True).start()

    def show_result(self, lines, adv, manual):
        self.busy = False
        self.status.config(text="Live" if self.live else "Ready")
        self.last_lines = lines
        if adv is None:
            if manual:
                self.write(f"Nothing recognized ({len(lines)} text lines read). Open a tooltip, enchant, stigma, "
                           "Daevanion, shop or stats window. 'Save OCR text' helps tune detection.\n\n")
            else:
                self.overlay.set_status(time.strftime("live: nothing to say  %H:%M:%S"))
            return
        self.overlay.set_tips(adv.do_now, adv.tips, adv.warn)
        if manual:
            self.write(f"[{adv.kind}] {adv.do_now}\n", "h")
            for t in adv.tips:
                self.write(f"  - {t}\n")
            if adv.warn:
                self.write(f"  ! {adv.warn}\n", "warn")
            if adv.details:
                self.write(adv.details + "\n")
            self.write("\n")

    def toggle_live(self):
        self.live = not self.live
        self.live_btn.config(text="Stop live [F9]" if self.live else "Start live [F9]")
        self.status.config(text="Live" if self.live else "Ready")
        self.overlay.set_status("live: watching..." if self.live else "live off (F9)")
        if self.live:
            self.last_fp = None
            self.live_tick()

    def live_tick(self):
        if not self.live:
            return
        try:
            interval = max(1, int(self.interval_var.get() or 3))
        except ValueError:
            interval = 3
        if not self.busy:
            try:
                img = self.capture()
                fp = fingerprint(img)
                if screen_diff(fp, self.last_fp) >= CHANGE_THRESHOLD:
                    self.last_fp = fp
                    self.run_scan(img, manual=False)
            except Exception as e:  # noqa: BLE001
                self.overlay.set_status(f"capture error: {e}")
        self.root.after(interval * 1000, self.live_tick)

    # ---------- findings / library
    def save_finding(self):
        note = self.find_var.get().strip()
        if not note:
            self.write("Type something you confirmed in game, then click 'Save as finding'.\n\n")
            return
        self.find_var.set("")
        self.write(f"[Finding saved] {note}\n\n" if add_finding(note, "you") else "Already in findings.\n\n")

    def dump_ocr(self):
        path = os.path.join(LIB_DIR, "..", "ocr_dumps", time.strftime("ocr_%Y%m%d_%H%M%S.txt"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            for ln in self.last_lines:
                f.write(f"{ln['x']:.0f},{ln['y']:.0f}\t{ln['text']}\n")
        self.write(f"Saved last OCR read to {os.path.normpath(path)}\n\n")

    def update_library(self):
        self.status.config(text="Checking library...")

        def work():
            try:
                def get(rel):
                    with urllib.request.urlopen(REPO_RAW + rel, timeout=15) as r:
                        return r.read().decode("utf-8")
                remote = json.loads(get("meta.json"))
                local = json.loads(read_text(os.path.join(LIB_DIR, "meta.json")) or "{}")
                if remote.get("version", 0) <= local.get("version", 0):
                    self.q.put(("text", f"Library is up to date (v{local.get('version')}, "
                                        f"{local.get('patch_covered')}).\n\n"))
                    return
                files = {rel: get(rel) for rel in LIB_FILES}
                json.loads(files["rules.json"])  # validate before writing anything
                for rel, body in files.items():
                    with open(os.path.join(LIB_DIR, rel), "w", encoding="utf-8") as f:
                        f.write(body)
                self.q.put(("call", self.after_library_update))
                self.q.put(("text", f"Library updated to v{remote.get('version')} "
                                    f"({remote.get('patch_covered')}). Your findings were kept.\n\n"))
            except Exception as e:  # noqa: BLE001
                self.q.put(("text", (f"Library update failed: {e}\n\n", "warn")))
            finally:
                self.q.put(("status", "Ready"))

        threading.Thread(target=work, daemon=True).start()

    def after_library_update(self):
        self.engine.reload()
        self.refresh_step()

    def save(self):
        self.cfg.update({
            "class": self.class_var.get(), "focus": self.focus_var.get(),
            "monitor": int(self.mon_var.get() or 1), "free_interval": self.interval_var.get(),
            "free_plan_idx": self.plan_idx, "free_geometry": self.root.geometry(),
            "overlay_geometry": self.overlay.win.geometry(),
        })
        save_config(self.cfg)

    def on_close(self):
        self.live = False
        self.save()
        self.root.destroy()


def main():
    import ctypes
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:  # noqa: BLE001
        pass
    root = tk.Tk()
    FreeApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()

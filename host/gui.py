"""Diffy pick control panel. Run with  python gui.py"""

import math
import queue
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from tkinter.scrolledtext import ScrolledText

import serial.tools.list_ports

import guitar
import frets
from guitar import Demos, Guitar, MidiIn, merged
from link import RobotError

BG, PANEL, FIELD, LINE = "#0b0b0f", "#15141c", "#211e2c", "#2c2938"
FG, MUTED, PURPLE, PURPLE_HI = "#e6e3f0", "#8a86a0", "#7c4dff", "#b39dff"
RED, ORANGE, GRAY, UNKNOWN = "#ef4444", "#f59e0b", "#5f5b70", "#5f5b70"
RAIL, PICK, BAND, STRING = "#3a3747", PURPLE_HI, "#16151d", "#c9a24a"
ARM_MM, STOP_DEG = 45, 45  # drawing only

class App:
    def __init__(self, root):
        self.root = root
        root.title("Diffy pick")
        root.geometry("1220x820")
        self.cfg, self.cal = guitar.load()
        self.link = None
        self.log_q = queue.Queue()
        self.task, self.task_name = None, ""
        self.cancel = threading.Event()
        self.unlocked = False
        self.dirty = False
        self.jog_target, self.jog_time = None, 0.0
        self.jog_side = -1  # which way the pick leans when a height jog lifts it from straight down
        self.midi = None
        self._build()
        self.refresh_ports()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(50, self.tick)

    # ------------------------------------------------------------ layout
    def _frame(self, parent, title):
        f = ttk.LabelFrame(parent, text=title, padding=6)
        f.pack(fill="x", pady=(8, 0))
        return f

    def _label(self, parent, text):
        lab = ttk.Label(parent, text=text)
        lab.pack(side="left")
        return lab

    def _row(self, parent):
        r = ttk.Frame(parent)
        r.pack(fill="x", pady=2)
        return r

    def _buttons(self, parent, items):
        r = self._row(parent)
        out = []
        for text, cmd in items:
            b = ttk.Button(r, text=text, command=cmd)
            b.pack(side="left", padx=(0, 4))
            out.append(b)
        return out

    def _build(self):
        top = ttk.Frame(self.root, padding=6)
        top.pack(fill="x")
        ttk.Label(top, text="Port").pack(side="left")
        self.port_var = tk.StringVar(value=merged(self.cfg, self.cal, "port") or "")
        self.port_box = ttk.Combobox(top, textvariable=self.port_var, width=30)
        self.port_box.pack(side="left", padx=4)
        ttk.Button(top, text="Refresh", command=self.refresh_ports).pack(side="left")
        self.conn_btn = ttk.Button(top, text="Connect", command=self.toggle_connect)
        self.conn_btn.pack(side="left", padx=6)
        self.conn_var = tk.StringVar(value="Not connected")
        ttk.Label(top, textvariable=self.conn_var).pack(side="left", padx=6)
        ttk.Label(top, text="Frets").pack(side="left", padx=(12, 0))
        self.fport_var = tk.StringVar(value=self.cal.get("fret_port", ""))
        self.fport_box = ttk.Combobox(top, textvariable=self.fport_var, width=8,
                                      postcommand=lambda: self.fport_box.configure(
                                          values=[p.device for p in serial.tools.list_ports.comports()]))
        self.fport_box.pack(side="left", padx=4)
        ttk.Button(top, text="Connect", command=self.fret_connect).pack(side="left")
        tk.Button(top, text="E-STOP", command=self.estop, bg=RED, fg="white", activebackground="#b91c1c", relief="flat",
                  font=("TkDefaultFont", 10, "bold"), padx=10).pack(side="right")
        ttk.Button(top, text="Stop", command=self.stop).pack(side="right", padx=6)
        self.save_btn = ttk.Button(top, text="Save calibration", command=self.save)
        self.save_btn.pack(side="right", padx=12)

        body = ttk.Frame(self.root, padding=(6, 0, 6, 6))
        body.pack(fill="both", expand=True)
        left = ttk.Frame(body)
        left.pack(side="left", fill="both", expand=True)
        self.canvas = tk.Canvas(left, width=720, height=360, bg=BG, highlightthickness=1,
                                highlightbackground=LINE)
        self.canvas.pack(fill="both", expand=True)
        self.fcanvas = tk.Canvas(left, width=720, height=200, bg=BG, highlightthickness=1, highlightbackground=LINE)
        self.fcanvas.pack(fill="x", pady=(4, 0))
        self.log = ScrolledText(left, height=10, font=("TkFixedFont", 9), state="disabled", bg=PANEL, fg=FG,
                                relief="flat", highlightthickness=1, highlightbackground=LINE)
        self.log.vbar.config(bg=PANEL, troughcolor=BG, activebackground=PURPLE, relief="flat")
        self.log.pack(fill="x")

        nb = self.nb = ttk.Notebook(body, width=440)
        nb.pack(side="right", fill="y", padx=(8, 0))
        self._build_setup(nb)
        self._build_jog(nb)
        self._build_play(nb)
        self._build_frets(nb)

        keys = {"<Left>": (-1, 0), "<Right>": (1, 0), "<Shift-Left>": (-10, 0), "<Shift-Right>": (10, 0)}
        for key, (dx, dphi) in keys.items():
            self.root.bind(key, lambda e, dx=dx, dphi=dphi: self.key_jog(e, dx, dphi))
        for key, dy in (("<Up>", 0.1), ("<Down>", -0.1), ("<Shift-Up>", 0.5), ("<Shift-Down>", -0.5)):
            self.root.bind(key, lambda e, dy=dy: self.key_jog(e, 0, 0, dy))

    def _scroll_tab(self, nb, text):
        """A notebook tab that scrolls when its contents are taller than the window."""
        outer = ttk.Frame(nb)
        nb.add(outer, text=text)
        cv = tk.Canvas(outer, bg=BG, highlightthickness=0, yscrollincrement=20)
        sb = ttk.Scrollbar(outer, orient="vertical", command=cv.yview)
        cv.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        cv.pack(side="left", fill="both", expand=True)
        f = ttk.Frame(cv, padding=8)
        win = cv.create_window(0, 0, window=f, anchor="nw")
        f.bind("<Configure>", lambda e: cv.configure(scrollregion=cv.bbox("all")))
        cv.bind("<Configure>", lambda e: cv.itemconfigure(win, width=e.width))

        def wheel(e):
            try:
                w = self.root.winfo_containing(e.x_root, e.y_root)
            except (KeyError, tk.TclError):
                return
            while w is not None and w is not cv:
                w = w.master
            if w is None or f.winfo_reqheight() <= cv.winfo_height():
                return
            cv.yview_scroll(-3 if (e.num == 4 or e.delta > 0) else 3, "units")
        for ev in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.root.bind_all(ev, wheel, add="+")
        return f

    def _build_frets(self, nb):
        f = self._scroll_tab(nb, "Frets")
        self.fl, self.fmap = None, frets.FretMap(self.cal, self.cfg)
        row = ttk.Frame(f)
        row.pack(fill="x")
        ttk.Button(row, text="Home all", command=lambda: self.fret_send("H")).pack(side="left")
        ttk.Button(row, text="Home driver", command=self.fret_home_one).pack(side="left", padx=4)
        self.fdrv_var = tk.StringVar(value="0")
        ttk.Spinbox(row, from_=0, to=5, width=3, textvariable=self.fdrv_var).pack(side="left")
        row = ttk.Frame(f)
        row.pack(fill="x", pady=6)
        ttk.Label(row, text="String").pack(side="left")
        self.fstr_var = tk.StringVar(value="1")
        ttk.Spinbox(row, from_=1, to=6, width=3, textvariable=self.fstr_var).pack(side="left", padx=4)
        ttk.Label(row, text="Fret").pack(side="left")
        self.ffret_var = tk.StringVar(value="0")
        ttk.Spinbox(row, from_=0, to=24, width=3, textvariable=self.ffret_var).pack(side="left", padx=4)
        ttk.Button(row, text="Go to", command=self.fret_goto).pack(side="left")
        ttk.Button(row, text="Set here", command=self.fret_teach).pack(side="left", padx=4)
        ttk.Button(row, text="Unset", command=self.fret_unset).pack(side="left")
        row = ttk.Frame(f)
        row.pack(fill="x", pady=(0, 6))
        ttk.Label(row, text="BPM").pack(side="left")
        self.fbpm_var = tk.StringVar(value="80")
        ttk.Spinbox(row, from_=30, to=240, width=4, textvariable=self.fbpm_var).pack(side="left", padx=4)
        ttk.Button(row, text="Scale", command=self.fret_scale).pack(side="left")
        self.fscale_status = tk.StringVar()
        ttk.Label(row, textvariable=self.fscale_status, foreground=MUTED).pack(side="left", padx=4)
        row = ttk.Frame(f)
        row.pack(fill="x", pady=(0, 6))
        fs = self.cal.get("fret_speed", {})
        self.fspeed_var = tk.StringVar(value=str(fs.get("speed", 90)))
        self.faccel_var = tk.StringVar(value=str(fs.get("accel", 900)))
        ttk.Label(row, text="Speed mm/s").pack(side="left")
        ttk.Spinbox(row, from_=10, to=400, increment=10, width=5, textvariable=self.fspeed_var).pack(side="left", padx=4)
        ttk.Label(row, text="Accel mm/s²").pack(side="left")
        ttk.Spinbox(row, from_=100, to=5000, increment=100, width=6, textvariable=self.faccel_var).pack(side="left", padx=4)
        ttk.Button(row, text="Apply", command=self.fret_speed).pack(side="left")
        row = ttk.Frame(f)
        row.pack(fill="x", pady=(0, 6))
        self.fring_var = tk.StringVar(value=f"{self.fret_ring():g}")
        ttk.Label(row, text="Move delay s").pack(side="left")
        ttk.Spinbox(row, from_=0, to=2.0, increment=0.05, width=5, textvariable=self.fring_var,
                    command=self.fret_ring_changed).pack(side="left", padx=(4, 10))
        self.fring_var.trace_add("write", lambda *_: self.fret_ring_changed())
        row = ttk.Frame(f)
        row.pack(fill="x")
        for mm in (-5, -1, -0.2, 0.2, 1, 5):
            ttk.Button(row, text=f"{mm:+g}", width=5,
                       command=lambda mm=mm: self.fret_jog(mm)).pack(side="left", padx=1)
        ttk.Label(row, text="mm").pack(side="left", padx=4)
        ttk.Button(f, text="Measure drop", command=self.fret_drop).pack(anchor="w", pady=6)
        self.root.after(100, self.draw_frets)

    def fret_connect(self):
        port = self.fport_var.get()
        old, self.fl = self.fl, None

        def work():  # the Mega resets on connect, so keep the 2 s wait off the window
            try:
                if old:
                    old.close()
                fl = frets.FretLink(port)
            except Exception as e:  # noqa: BLE001
                self.root.after(0, lambda e=e: self.error(f"Fret Mega: {e}"))
                return
            def done():
                self.fl = fl
                self.cal["fret_port"] = port
                self.mark_dirty()
                self.log_line(f"frets connected on {port}")
                self.fret_speed(quiet=True)
            self.root.after(0, done)
        threading.Thread(target=work, daemon=True).start()

    def fret_ring(self):
        """Seconds a string rings after its pluck before its carriage moves on, in songs."""
        return float(self.cal.get("fret_timing", {}).get("ring", self.cfg.get("frets", {}).get("ring", 0.5)))

    def fret_ring_changed(self):
        try:
            self.cal["fret_timing"] = {"ring": float(self.fring_var.get())}
            self.mark_dirty()
        except ValueError:
            pass

    def fret_speed(self, quiet=False):
        try:
            v, a = float(self.fspeed_var.get()), float(self.faccel_var.get())
        except ValueError:
            return self.error("Speed and acceleration need numbers.")
        self.cal["fret_speed"] = {"speed": v, "accel": a}
        self.mark_dirty()
        if self.fl:
            self.fret_send("V", round(v * frets.STEPS_MM), round(a * frets.STEPS_MM))
            if not quiet:
                self.log_line(f"frets at {v:g} mm/s, {a:g} mm/s²")

    def fret_send(self, *parts):
        if not self.fl:
            return self.error("Connect the fret Mega first.")
        try:
            self.fl.send(*parts)
        except Exception as e:  # noqa: BLE001
            self.error(f"The fret Mega stopped taking commands ({e}). Unplug its USB, plug it back in and reconnect.")

    def fret_next(self, step):
        """Select the next string with a carriage, left or right."""
        have = [n for n in range(1, 7) if self.fmap.carriage(n) is not None]
        n = int(self.fstr_var.get())
        if have:
            i = have.index(n) if n in have else 0
            self.fstr_var.set(str(have[(i + step) % len(have)]))

    def fret_home_one(self):
        self.fret_send("H", int(self.fdrv_var.get()))

    def fret_pick(self):
        n = int(self.fstr_var.get())
        c = self.fmap.carriage(n)
        if c is None:
            self.error(f"String {n} has no carriage.")
        return n, c

    def fret_goto(self):
        n, c = self.fret_pick()
        if c is None:
            return
        fr = int(self.ffret_var.get())
        st = self.fmap.steps(n, fr)
        if st is None:
            return self.error(f"Fret {fr} on string {n} isn't taught.")
        self.fret_send("M", c, st)

    def fret_jog(self, mm):
        n, c = self.fret_pick()
        if c is not None:
            self.fret_send("J", c, round(mm * frets.STEPS_MM))

    def fret_teach(self):
        n, c = self.fret_pick()
        if c is None or not self.fl:
            return
        fr = int(self.ffret_var.get())
        self.fmap.teach(n, fr, self.fl.pos[c])
        self.mark_dirty()
        self.log_line(f"string {n} fret {fr} at {self.fl.pos[c] / frets.STEPS_MM:.1f} mm")

    def fret_now(self, n):
        """Fret the carriage on string n is pressing, 0 when open or unknown."""
        car = self.fmap.carriage(n)
        if car is None or not self.fl or not self.fl.homed >> car & 1:
            return 0.0
        return float(self.fmap.fret_at(n, self.fl.pos[car]) or 0)

    def fret_drop_mm(self, n):
        """How far fretting lowers string n's top under the pick. Grows like 2^(fret/12) - 1."""
        k = float((self.cal.get("fret_drop") or {}).get(n, (self.cal.get("fret_drop") or {}).get(str(n), 0.0)))
        k = min(k, 2.0)  # no string drops more than this at fret 12
        return min(max(k * (2 ** (self.fret_now(n) / 12) - 1), 0.0), 2.0)  # never more than 2 mm

    def fret_drop(self):
        if not (self.need_hold() and self.link.pose):
            return
        n = int(self.fstr_var.get())
        fr = self.fret_now(n)
        base = (self.cal.get("string_heights") or {}).get(n)
        if fr < 5 or base is None:
            return self.error("Measure drop at fret 5 or higher, after setting this string's height. "
                              "Lower frets drop too little to measure, and small errors blow up.")
        top = self.guitar().height(self.link.pose[1])
        k = (float(base) - top) / (2 ** (fr / 12) - 1)
        self.cal.setdefault("fret_drop", {})[n] = round(k, 3)
        self.mark_dirty()
        self.log_line(f"string {n} drops {base - top:.2f} mm at fret {fr:.1f}, {k:.2f} mm at fret 12")

    def fret_wait(self, car, target, timeout=3.0):
        """Wait until the Mega reports the carriage at its target. False if it never gets there."""
        end = time.time() + timeout
        while time.time() < end and not self.cancel.is_set():
            if self.fl and self.fl.pos[car] == target:
                return True
            time.sleep(0.01)
        return False

    def fret_scale(self):
        """Up the taught frets on one string and back down, plucking each note."""
        if not self.need_homed() or not self.fl:
            return self.error("Connect the fret board.") if self.link and self.link.homed else None
        n, car = self.fret_pick()
        if car is None:
            return
        t = self.fmap.taught(n)
        if not t:
            return self.error(f"String {n} has no taught frets.")
        if not self.fl.homed >> car & 1:
            return self.error(f"Home the carriage on string {n} first.")
        frs = sorted(t)
        order = frs + frs[-2::-1]
        beat = 60.0 / max(float(self.fbpm_var.get() or 80), 1)

        def work():
            g = self.guitar()
            nxt = time.time()
            for fr in order:
                if self.cancel.is_set():
                    break
                self.root.after(0, lambda fr=fr: self.fscale_status.set(f"fret {fr}"))
                self.fl.send("M", car, t[fr])
                if not self.fret_wait(car, t[fr]):
                    raise RuntimeError(f"carriage on string {n} didn't reach fret {fr}")
                time.sleep(0.03)  # let it settle on the string
                wait = nxt - time.time()
                if wait > 0:
                    time.sleep(wait)
                elif wait < -0.02:  # behind, so restart the beat from now
                    nxt = time.time()
                g.pluck(n)
                nxt += beat
            self.root.after(0, lambda: self.fscale_status.set("done"))
        self.run_bg(f"scale on string {n}", work)

    def fret_unset(self):
        n, fr = int(self.fstr_var.get()), int(self.ffret_var.get())
        if self.fmap.unteach(n, fr):
            self.mark_dirty()
            self.log_line(f"string {n} fret {fr} unset")
        else:
            self.log_line(f"string {n} fret {fr} wasn't set")

    def draw_frets(self):
        try:
            self._draw_frets()
        finally:
            self.root.after(100, self.draw_frets)

    def _draw_frets(self):
        c = self.fcanvas
        H = max(c.winfo_height(), 120)
        c.delete("all")
        X = getattr(self, "main_X", None)
        if X is None:
            return
        span = max([v for n in range(1, 7) for v in self.fmap.taught(n).values()] + [2000]) * 1.1
        Y = lambda st: H - 14 - st / span * (H - 36)  # noqa: E731  nut at the top, home switch at the bottom
        xs = {int(k): v for k, v in (self.cal.get("strings") or {}).items()}
        sw = getattr(self.fl, "switches", 0) if self.fl else 0
        tun = guitar.parse_tuning(self.tuning())
        for n in range(1, 7):
            if n not in xs:
                continue
            x = X(xs[n])
            car = self.fmap.carriage(n)
            c.create_line(x, 16, x, Y(0), fill=STRING if car is not None else GRAY, width=1 + (n > 3))
            c.create_text(x, 8, text=str(n), fill=MUTED, font=("TkDefaultFont", 8))
            for fr in range(25):
                st = self.fmap.steps(n, fr)
                if st is not None:
                    c.create_line(x - 7, Y(st), x + 7, Y(st), fill=FG)
                    c.create_text(x - 9, Y(st), anchor="e", text=str(fr), fill=MUTED, font=("TkDefaultFont", 7))
            if car is None or not self.fl:
                continue
            on = sw >> car & 1
            c.create_oval(x - 4, Y(0) + 1, x + 4, Y(0) + 9, fill=RED if on else BG, outline=RED if on else GRAY)
            p = self.fl.pos[car]
            homed = self.fl.homed >> car & 1
            col = PURPLE_HI if homed else ORANGE
            c.create_rectangle(x - 6, Y(p) - 4, x + 6, Y(p) + 4, fill=col, outline="")
            fr = self.fmap.fret_at(n, p)
            d = self.fret_drop_mm(n)
            txt = "?" if not homed else "" if fr is None else \
                f"{fr} {guitar.note_name(tun[n - 1] + fr)}" + (f" -{d:.2f}" if d >= 0.01 else "")
            c.create_text(x + 9, Y(p), anchor="w", font=("TkDefaultFont", 8), fill=col, text=txt)

    def _build_setup(self, nb):
        f = self._scroll_tab(nb, "Setup")
        d = self._frame(f, "1. Drivers")
        self._buttons(d, (("Free drive", lambda: self.set_free(True)), ("Hold", lambda: self.set_free(False))))

        p = self._frame(f, "2. Pick zero")
        self._buttons(p, (("Set pick zero here", self.do_pick_zero), ("Flip direction", self.do_flip)))

        c = self._frame(f, "3. Carriage")
        self._buttons(c, (("Home on switch", self.do_home), ("Unlock far end", self.do_unlock),
                          ("Set far end here", self.do_far)))

    def _build_jog(self, nb):
        f = ttk.Frame(nb, padding=8)
        nb.add(f, text="Jog")
        c = self._frame(f, "Carriage, mm")
        r = self._row(c)
        for d in (-10, -1, -0.1, 0.1, 1, 10):
            ttk.Button(r, text=f"{d:+g}", width=5, command=lambda d=d: self.jog(d, 0)).pack(side="left", padx=1)
        h = self._frame(f, "Tip height, mm")
        r = self._row(h)
        for d in (-1, -0.5, -0.1, 0.1, 0.5, 1):
            ttk.Button(r, text=f"{d:+g}", width=5, command=lambda d=d: self.jog_y(d)).pack(side="left", padx=1)
        p = self._frame(f, "Pick, degrees")
        r = self._row(p)
        for d in (-5, -1, -0.2, 0.2, 1, 5):
            ttk.Button(r, text=f"{d:+g}", width=5, command=lambda d=d: self.jog(0, d)).pack(side="left", padx=1)
        g = self._frame(f, "Go to")
        r = self._row(g)
        ttk.Label(r, text="x").pack(side="left")
        self.go_x = ttk.Entry(r, width=8)
        self.go_x.pack(side="left", padx=(2, 8))
        ttk.Label(r, text="pick").pack(side="left")
        self.go_phi = ttk.Entry(r, width=8)
        self.go_phi.pack(side="left", padx=(2, 8))
        ttk.Button(r, text="Go", command=self.go_to).pack(side="left")
        s = self._frame(f, "Speed")
        self.speed_var = tk.DoubleVar(value=0.5)
        tk.Scale(s, variable=self.speed_var, from_=0.05, to=1.0, resolution=0.05, orient="horizontal",
                 command=lambda v: self.set_speed(), bg=BG, fg=FG, troughcolor=PANEL, activebackground=PURPLE_HI,
                 highlightthickness=0, sliderrelief="flat").pack(fill="x")

    def _build_play(self, nb):
        f = self._scroll_tab(nb, "Play")
        s = self._frame(f, "Strings")
        r = self._row(s)
        ttk.Label(r, text="String").pack(side="left")
        self.string_var = tk.StringVar(value="6")
        ttk.Combobox(r, textvariable=self.string_var, values=[str(n) for n in range(6, 0, -1)], width=3,
                     state="readonly").pack(side="left", padx=4)
        for text, cmd in (("Go to", self.go_string), ("Pluck", self.pluck_string)):
            ttk.Button(r, text=text, command=cmd).pack(side="left", padx=(0, 4))
        r = self._row(s)
        for text, cmd in (("Set here", self.set_string), ("Set height", lambda: self.set_string(height_only=True))):
            ttk.Button(r, text=text, command=cmd).pack(side="left", padx=(0, 4))
        self.strings_var = tk.StringVar()
        ttk.Label(s, textvariable=self.strings_var, font=("TkFixedFont", 9), justify="left").pack(anchor="w", pady=4)

        a = self._frame(f, "Pluck and strum")
        g = guitar.gestures(self.cfg, self.cal)
        self.clear_var = tk.DoubleVar(value=float(g.get("clear_mm", 1.2)))
        self.dig_var = tk.DoubleVar(value=float(g.get("dig_mm", 1.3)))
        self.strum_dig_var = tk.DoubleVar(value=float(g.get("strum_dig_mm", 1.0)))
        self.width_var = tk.DoubleVar(value=float(g.get("pluck_width", 0.6)))
        self.radius_var = tk.DoubleVar(value=float(g.get("tip_radius", 51.6)))
        r = self._row(a)
        for label, var, lo, hi, inc in (("Clear", self.clear_var, 0.2, 10, 0.1), ("Dig", self.dig_var, 0, 5, 0.1)):
            self._label(r, label)
            sb = ttk.Spinbox(r, textvariable=var, from_=lo, to=hi, increment=inc, width=5, command=self.angles_changed)
            sb.pack(side="left", padx=(4, 10))
            sb.bind("<Return>", lambda e: self.angles_changed())
            sb.bind("<FocusOut>", lambda e: self.angles_changed())
        r = self._row(a)
        self._label(r, "Lean")
        self.lean_var = tk.StringVar(value=str(g.get("pluck_lean", "lead")))
        cb = ttk.Combobox(r, textvariable=self.lean_var, values=["lead", "hop", "trail", "fixed"], width=6, state="readonly")
        cb.pack(side="left", padx=(4, 10))
        cb.bind("<<ComboboxSelected>>", lambda e: self.angles_changed())
        r = self._row(a)
        for label, var, lo, hi, inc in (("Width", self.width_var, 0.2, 1.0, 0.05),
                                        ("Strum dig", self.strum_dig_var, 0, 5, 0.1)):
            self._label(r, label)
            sb = ttk.Spinbox(r, textvariable=var, from_=lo, to=hi, increment=inc, width=5, command=self.angles_changed)
            sb.pack(side="left", padx=(4, 10))
            sb.bind("<Return>", lambda e: self.angles_changed())
            sb.bind("<FocusOut>", lambda e: self.angles_changed())

        p = self._frame(f, "Pulley center difference")
        r = self._row(p)
        sb = ttk.Spinbox(r, textvariable=self.radius_var, from_=5, to=120, increment=0.5, width=6,
                         command=self.angles_changed)
        sb.pack(side="left")
        sb.bind("<Return>", lambda e: self.angles_changed())
        sb.bind("<FocusOut>", lambda e: self.angles_changed())
        ttk.Label(r, text="mm").pack(side="left", padx=(2, 10))

        d = self._frame(f, "Demos")
        names = Demos.NAMES
        for i in range(0, len(names), 3):
            r = self._row(d)
            for n in names[i:i + 3]:
                ttk.Button(r, text=n.capitalize(), width=12, command=lambda n=n: self.run_demo(n)).pack(side="left", padx=1)

        so = self._frame(f, "Songs")
        r = self._row(so)
        self.song_var = tk.StringVar(value=next((p.name for p in guitar.song_files()), ""))
        self.song_box = ttk.Combobox(r, textvariable=self.song_var, values=[p.name for p in guitar.song_files()],
                                     width=20, state="readonly", postcommand=self.refresh_songs)
        self.song_box.pack(side="left")
        self.song_box.bind("<<ComboboxSelected>>", lambda e: self.song_selected())
        ttk.Label(r, text="BPM").pack(side="left", padx=(8, 0))
        self.bpm_var = tk.DoubleVar(value=90)
        ttk.Spinbox(r, textvariable=self.bpm_var, from_=20, to=240, increment=5, width=5).pack(side="left", padx=4)
        ttk.Button(r, text="Play", command=self.play_song).pack(side="left", padx=(4, 0))
        self.song_selected()

        m = self._frame(f, "MIDI from Ableton")
        r = self._row(m)
        self.midi_var = tk.StringVar()
        self.midi_box = ttk.Combobox(r, textvariable=self.midi_var, width=28)
        self.midi_box.pack(side="left")
        ttk.Button(r, text="Refresh", command=self.refresh_midi).pack(side="left", padx=4)
        self.listen_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(self._row(m), text="Listen", variable=self.listen_var,
                        command=self.midi_toggled).pack(side="left")
        self.midi_status = tk.StringVar(value="Off")
        ttk.Label(m, textvariable=self.midi_status).pack(anchor="w", pady=(4, 0))
        self.update_strings_label()
        self.refresh_midi()

    # ------------------------------------------------------------ plumbing
    def log_line(self, text):
        self.log_q.put(text)

    def _on_line(self, line):
        if not line.startswith(("<", "ok", "$")):
            self.log_q.put(line)

    def error(self, msg):
        self.root.after(0, lambda: messagebox.showerror("Diffy pick", msg))

    def need_link(self):
        if not self.link:
            messagebox.showinfo("Diffy pick", "Connect first.")
        return bool(self.link)

    def need_hold(self):
        if not self.need_link():
            return False
        if not self.link.enabled:
            messagebox.showinfo("Diffy pick", "Press Hold first.")
            return False
        return True

    def need_homed(self):
        """Gestures plan from the carriage's homed position. Unhomed, a move can run the carriage into its end."""
        if not self.need_hold():
            return False
        if not (self.link.homed and self.link.zeroed):
            messagebox.showinfo("Diffy pick", "Home the carriage and zero the pick first.")
            return False
        return True

    def busy(self):
        return bool(self.task and self.task.is_alive())

    def run_bg(self, name, fn, then=None, retry=False):
        if self.busy():
            if retry:
                self.root.after(100, lambda: self.run_bg(name, fn, then, retry))
            else:
                self.log_line(f"busy with {self.task_name}, ignoring {name}")
            return
        self.cancel.clear()
        self.task_name = name

        def work():
            try:
                fn()
                if then:
                    self.root.after(0, then)
            except RobotError as e:
                self.log_line(f"{name}: {e}")
                if "stopped" not in str(e):
                    self.error(f"{name} failed. {e}")
            except Exception as e:  # keep the GUI alive
                self.log_line(f"{name}: {e}")
                self.error(f"{name} failed. {e}")

        self.task = threading.Thread(target=work, daemon=True)
        self.task.start()

    def mark_dirty(self):
        self.dirty = True

    # ------------------------------------------------------------ connection
    def refresh_ports(self):
        ports = [p.device for p in serial.tools.list_ports.comports()]
        self.port_box["values"] = ports
        if ports and not self.port_var.get():
            self.port_var.set(ports[0])

    def toggle_connect(self):
        if self.link:
            self.link.close()
            self.link = None
            self.conn_var.set("Not connected")
            self.conn_btn.config(text="Connect")
            return
        port = self.port_var.get().strip()
        if not port:
            messagebox.showinfo("Diffy pick", "Pick a serial port first.")
            return
        self.conn_var.set(f"Connecting to {port}...")

        def connect():
            try:
                link = guitar.connect(port, self.cfg, self.cal)
            except Exception:
                self.root.after(0, lambda: self.conn_var.set("Not connected"))
                raise
            link.listeners.append(self._on_line)
            link.speed = self.speed_var.get()
            self.link = link

        def done():
            self.cal["port"] = port
            self.conn_var.set(f"Connected to {port}")
            self.conn_btn.config(text="Disconnect")
            self.log_line("connected")

        self.run_bg("connect", connect, done)

    def on_close(self):
        if self.midi:
            self.midi.alive = False
            self.midi.close()
        if self.link:
            self.link.close()
        self.root.destroy()

    # ------------------------------------------------------------ setup actions
    def stop(self):
        self.cancel.set()
        if self.link:
            try:
                self.link.stop()
            except RobotError as e:
                self.log_line(f"stop: {e}")

    def estop(self):
        self.cancel.set()
        if self.link:
            try:
                self.link.estop()
            except RobotError:
                pass
            self.log_line("E-STOP")

    def set_free(self, free):
        if not self.need_link():
            return
        try:
            self.link.enable(not free)
        except RobotError as e:
            return self.error(str(e))
        self.log_line("free drive" if free else "holding")

    def do_pick_zero(self):
        if not self.need_hold():
            return
        if not messagebox.askokcancel("Diffy pick", "Is the pick pointing straight down?"):
            return
        try:
            self.link.set_zero()
            self.link.zeroed = True
            self.log_line("pick zero set")
        except RobotError as e:
            self.error(str(e))

    def do_flip(self):
        if not self.need_link():
            return
        signs = list(merged(self.cfg, self.cal, "signs"))
        signs[2] = -signs[2]
        try:
            self.link.set_signs(*signs)
        except RobotError as e:
            return self.error(str(e))
        self.cal["signs"] = signs
        self.mark_dirty()
        messagebox.showinfo("Diffy pick", "Flipped. Zero and home again.")

    def do_home(self):
        if self.need_hold():
            self.run_bg("home carriage", self.link.home)

    def do_unlock(self):
        if not self.need_hold():
            return
        if not self.link.homed:
            return messagebox.showinfo("Diffy pick", "Home the carriage first.")
        if messagebox.askokcancel("Diffy pick", "Remove the far-end limit? Jog slowly."):
            self.link.travel = 2000.0
            self.unlocked = True

    def do_far(self):
        if not self.need_hold():
            return
        if not self.link.homed:
            return messagebox.showinfo("Diffy pick", "Home the carriage first.")
        travel = round(self.link.pose[0] + 5, 1)  # link.py keeps 5 mm clear of each end
        self.link.travel = float(travel)
        self.link.travel = travel
        self.cal["travel"] = travel
        self.unlocked = False
        self.mark_dirty()
        self.log_line(f"far end set at {travel} mm")

    def save(self):
        self.angles_changed()
        guitar.save_calibration(self.cal)
        self.dirty = False
        self.log_line(f"saved {guitar.CALIBRATION.name}")

    # ------------------------------------------------------------ jog
    def set_speed(self):
        if self.link:
            self.link.speed = self.speed_var.get()

    def jog(self, dx, dphi):
        lk = self.link
        if not lk or not lk.pose or not lk.enabled or self.busy():  # a jog mid task would jam its moves
            return
        now = time.time()
        base = self.jog_target if self.jog_target and now - self.jog_time < 1.0 else lk.pose
        self.jog_target, self.jog_time = (base[0] + dx, base[1] + dphi), now
        try:
            lk.move(*self.jog_target, wait=False)
        except RobotError as e:
            self.log_line(f"jog: {e}")

    def jog_y(self, dy):
        """Raise or lower the tip by dy mm, with the carriage keeping it over the same spot."""
        lk = self.link
        if not lk or not lk.pose or not lk.enabled or self.busy():
            return
        if not lk.zeroed:
            return
        try:
            R = float(self.radius_var.get())
        except (tk.TclError, ValueError):
            return
        now = time.time()
        x, phi = self.jog_target if self.jog_target and now - self.jog_time < 1.0 else lk.pose
        if abs(phi) > 0.05:
            self.jog_side = 1 if phi > 0 else -1
        tip = x + R * math.sin(math.radians(phi))
        h = R * (1 - math.cos(math.radians(phi))) + dy
        h = min(max(h, 0.0), R * (1 - math.cos(math.radians(guitar.PHI_MAX))))
        new = self.jog_side * math.degrees(math.acos(1 - h / R))
        self.jog_target, self.jog_time = (tip - R * math.sin(math.radians(new)), new), now
        try:
            lk.move(*self.jog_target, wait=False)
        except RobotError as e:
            self.log_line(f"jog: {e}")

    def key_jog(self, event, dx, dphi, dy=0.0):
        if isinstance(event.widget, (tk.Entry, ttk.Entry, ttk.Spinbox, ttk.Combobox)):
            return
        if self.nb.tab(self.nb.select(), "text") == "Frets":
            if dy:  # up the screen is toward the nut, as the neck view draws it
                self.fret_jog(dy * 2)
            else:
                self.fret_next(1 if dx > 0 else -1)
            return
        if dy:
            self.jog_y(dy)
        else:
            self.jog(dx, dphi)

    def go_to(self):
        if not self.need_hold():
            return
        try:
            x = float(self.go_x.get() or self.link.pose[0])
            phi = float(self.go_phi.get() or self.link.pose[1])
        except ValueError:
            return messagebox.showinfo("Diffy pick", "Enter numbers for x and pick.")
        self.link.move(x, phi, wait=False)

    # ------------------------------------------------------------ play
    def guitar(self, drop=True):
        return Guitar(self.link, self.cfg, self.cal, cancel=self.cancel,
                      drop=self.fret_drop_mm if drop else None)

    def update_strings_label(self):
        s, h = self.cal.get("strings") or {}, self.cal.get("string_heights") or {}
        rows = [(f"{n}: {float(s[n]):6.1f} mm" if n in s else f"{n}:   not set ")
                + (f" top {float(h[n]):4.2f}" if n in h else " top  -  ") for n in range(6, 0, -1)]
        self.strings_var.set("   ".join(rows[:3]) + "\n" + "   ".join(rows[3:]))

    def go_string(self):
        if self.need_homed():
            n = int(self.string_var.get())
            self.run_bg(f"go to {n}", lambda: self.guitar(drop=False).hover(n))  # open heights, as Set height records

    def set_string(self, height_only=False):
        if not (self.need_hold() and self.link.pose):
            return
        g, n = self.guitar(), int(self.string_var.get())
        tip, top = round(g.tip_x(*self.link.pose), 2), round(g.height(self.link.pose[1]), 2)
        tilted = top >= 0.05  # straight down says nothing about the height
        if not height_only:
            self.cal.setdefault("strings", {})[n] = tip
        if tilted:
            self.cal.setdefault("string_heights", {})[n] = round(top, 2)
        msg = [] if height_only else [f"string {n} at {tip:.2f} mm"]
        if tilted and g.lean_mode in ("hop", "fixed") and (1 if self.link.pose[1] > 0 else -1) != g.play_side():
            msg.append("leaning the other way from how it plays, so the height may be off. Go to puts it on the right side")
        msg.append(f"top {top:.2f} mm" if tilted else "height unchanged, tilt until the tip rests on the string")
        hs = {int(k): float(v) for k, v in (self.cal.get("string_heights") or {}).items()}
        near = [hs[m] for m in (n - 1, n + 1) if m in hs]
        if tilted and near and abs(top - sum(near) / len(near)) > 0.8:
            msg.append(f"that's {top - sum(near) / len(near):+.1f} mm from its neighbours, so check it")
        self.log_line(", ".join(msg))
        self.mark_dirty()
        self.update_strings_label()

    def pluck_string(self):
        if self.need_homed():
            n = int(self.string_var.get())
            self.run_bg(f"pluck {n}", lambda: self.guitar().pluck(n))

    def angles_changed(self):
        g = self.cal.setdefault("gestures", {})
        try:
            clear, dig, strum_dig, width, R = (float(v.get()) for v in (self.clear_var, self.dig_var, self.strum_dig_var,
                                                                        self.width_var, self.radius_var))
        except (tk.TclError, ValueError):
            return  # half-typed number
        if not 5 <= R <= 120:
            return
        g.update(clear_mm=clear, dig_mm=dig, strum_dig_mm=strum_dig, pluck_width=width, tip_radius=R,
                 pluck_lean=self.lean_var.get())
        self.mark_dirty()

    def run_demo(self, name):
        if not self.need_homed():
            return
        self.angles_changed()
        demos = Demos(self.link, self.cfg, self.cal, self.cancel, scale=self.speed_var.get(),
                      drop=self.fret_drop_mm)
        self.run_bg(name, lambda: demos.run(name))

    def refresh_songs(self):
        self.song_box["values"] = [p.name for p in guitar.song_files()]

    def song_selected(self):
        p = guitar.SONGS / self.song_var.get()
        if p.is_file():
            try:
                bpm = guitar.song_bpm(p)
            except Exception as e:  # a broken file or no mido
                return self.log_line(f"cannot read {p.name}. {e}")
            if bpm:
                self.bpm_var.set(bpm)

    def tuning(self):
        return merged(self.cfg, self.cal, "tuning") or guitar.STANDARD

    def play_song(self):
        if not self.need_hold():
            return
        p = guitar.SONGS / self.song_var.get()
        if not p.is_file():
            return messagebox.showinfo("Diffy pick", "Pick a song. MIDI files go in the songs folder.")
        try:
            bpm = float(self.bpm_var.get())
        except (tk.TclError, ValueError):
            return
        try:
            fm = self.fret_song_map()
            events = guitar.load_song(p, max(bpm, 1.0), self.tuning(), frets=fm, fret_ring=self.fret_ring())
        except Exception as e:  # a broken file or no mido
            return messagebox.showinfo("Diffy pick", f"Cannot read {p.name}. {e}")
        if not events:
            return messagebox.showinfo("Diffy pick", "That song has nothing to play.")
        if not (self.link.homed and self.link.zeroed):
            return messagebox.showinfo("Diffy pick", "Home the carriage and zero the pick first.")
        self.angles_changed()
        g = self.guitar()
        self.log_line(f"{p.name} at {bpm:g} BPM")

        def work():
            guitar.play_song(g, events, log=self.log_line, frets=self.fret_player() if fm else None)
            g.straighten()
        self.run_bg(f"song {p.stem}", work)

    def fret_song_map(self):
        """{string: {fret: steps}} for every homed carriage, or None when the fret Mega isn't in use."""
        if not self.fl:
            return None
        out = {}
        for n in range(1, 7):
            car = self.fmap.carriage(n)
            t = self.fmap.taught(n)
            if car is None or not t and not self.fl.homed >> car & 1:
                continue  # no motor there yet, so it plays open
            out[n] = t if self.fl.homed >> car & 1 else {}
        return out or None

    def fret_player(self):
        app = self

        class Player:
            ring = app.fret_ring()

            def move(self, n, fr):
                car = app.fmap.carriage(n)
                if app.fl.pos[car] == app.fmap.steps(n, fr):
                    return  # already there
                app.fl.send("M", car, app.fmap.steps(n, fr))

            def there(self, n, fr):
                return app.fl.pos[app.fmap.carriage(n)] == app.fmap.steps(n, fr)

            def dist(self, n, fr):
                return abs(app.fmap.steps(n, fr) - app.fl.pos[app.fmap.carriage(n)])
        return Player()

    def refresh_midi(self):
        try:
            names = guitar.midi_inputs()
        except Exception:  # no MIDI backend installed
            names = []
            self.midi_status.set("MIDI unavailable. Install python-rtmidi")
        self.midi_box["values"] = names
        want = merged(self.cfg, self.cal, "midi").get("input") or ""
        if not self.midi_var.get():
            self.midi_var.set(next((n for n in names if want.lower() in n.lower()), names[0] if names else ""))

    def midi_toggled(self):
        if not self.listen_var.get():
            if self.midi:
                self.midi.close()
            self.midi_status.set("Off")
            return
        name = self.midi_var.get()
        if not name:
            self.listen_var.set(False)
            return messagebox.showinfo("Diffy pick", "Pick a MIDI input first.")
        if not self.midi:
            self.midi = MidiIn(self.link, self.cfg, self.cal, can_play=lambda: not self.busy(),
                               drop=self.fret_drop_mm, fret_map=self.fret_song_map, fret_player=self.fret_player)
        try:
            self.midi.open(name)
        except Exception as e:
            self.listen_var.set(False)
            return self.error(f"Could not open {name}. {e}")
        self.midi_status.set("Listening")

    # ------------------------------------------------------------ refresh
    def tick(self):
        try:
            self._drain_log()
            if self.link:
                if self.midi:
                    self.midi.link = self.link
                    if self.listen_var.get():
                        ready = self.link.homed and self.link.zeroed and self.link.enabled
                        self.midi_status.set(("Listening" if ready else "Home and zero first") +
                                             (f". {self.midi.last}" if self.midi.last else ""))
            self._update_status()
            self._draw()
        finally:
            self.root.after(50, self.tick)

    def _drain_log(self):
        lines = []
        while not self.log_q.empty():
            lines.append(self.log_q.get_nowait())
        if lines:
            self.log.config(state="normal")
            self.log.insert("end", "\n".join(lines) + "\n")
            extra = int(self.log.index("end-1c").split(".")[0]) - 2000
            if extra > 0:  # a long message list slows the window down
                self.log.delete("1.0", f"{extra + 1}.0")
            self.log.see("end")
            self.log.config(state="disabled")
        base = self.conn_var.get().split("  |")[0]
        self.conn_var.set(f"{base}  |  {self.task_name}..." if self.busy() else base)

    def _update_status(self):
        self.save_btn.config(text="Save calibration *" if self.dirty else "Save calibration")

    # ------------------------------------------------------------ drawing
    def _draw(self):
        c = self.canvas
        c.delete("all")
        W, H = max(c.winfo_width(), 400), max(c.winfo_height(), 250)
        lk = self.link
        travel = self.link.travel if lk and lk.travel < 1000 else float(self.cal.get("travel", 125))
        lo = -20.0
        s = (W - 40) / max(travel + 40.0, 160.0)

        def X(mm):
            return 20 + (mm - lo) * s
        self.main_X = X

        ry = 100
        arm = min(ARM_MM * s, H - ry - 70)

        # soft limit bands, rail, switch, far end
        c.create_rectangle(X(0), ry - 40, X(5), ry + arm + 20, fill=BAND, outline="")
        c.create_rectangle(X(travel - 5), ry - 40, X(travel), ry + arm + 20, fill=BAND, outline="")
        c.create_line(X(-4), ry - 26, X(travel + 4), ry - 26, width=4, fill=RAIL)
        pressed = bool(lk and lk.sw)
        c.create_rectangle(X(-6), ry - 40, X(-1), ry - 12, fill=RED if pressed else RAIL, outline="")
        fc = ORANGE if self.unlocked else MUTED
        c.create_line(X(travel), ry - 40, X(travel), ry + arm + 20, dash=(4, 3), fill=fc)

        # strings
        gs = merged(self.cfg, self.cal, "gestures")
        rmm = float(gs.get("tip_radius", 25))
        rx = X(rmm) - X(0)  # tip radius to scale
        hs = self.cal.get("string_heights") or {}
        for n, sx in (self.cal.get("strings") or {}).items():
            top = float(hs.get(n, hs.get(str(n), gs.get("string_height", 1.3))))
            sy = ry + arm - top * arm / rmm + 4  # top of the string at its measured height
            c.create_oval(X(sx) - 4, sy - 4, X(sx) + 4, sy + 4, fill=STRING, outline="")

        if not lk or lk.pose is None:
            return

        def carriage(x, phi, col, dash=None, width=2, x_known=True, phi_known=True):
            cx = X(x)
            bc, bd = (col, dash) if x_known else (UNKNOWN, (3, 3))
            c.create_rectangle(cx - 18, ry - 20, cx + 18, ry + 20, outline=bc, width=width, dash=bd)
            c.create_oval(cx - 11, ry - 11, cx + 11, ry + 11, outline=bc, width=width, dash=bd)
            ac, ad = (col, dash) if phi_known else (UNKNOWN, (3, 3))
            a = math.radians(phi)
            tip = (cx + rx * math.sin(a), ry + arm * math.cos(a))
            c.create_line(cx, ry, *tip, fill=ac, width=width + 2, dash=ad, capstyle="round")
            return cx, tip

        cx = X(lk.pose[0])
        for sgn in (-1, 1):
            a = math.radians(sgn * STOP_DEG)
            c.create_line(cx, ry, cx + arm * 0.55 * math.sin(a), ry + arm * 0.55 * math.cos(a), fill=LINE,
                          dash=(2, 3))
        zc = RAIL if lk.zeroed else ORANGE  # where zero is
        c.create_line(cx, ry + 22, cx, ry + arm + 12, fill=zc, dash=(4, 4))

        carriage(lk.pose[0], lk.pose[1], PICK if lk.enabled else ORANGE, x_known=lk.homed, phi_known=lk.zeroed)


def dark_theme(root):
    st = ttk.Style(root)
    st.theme_use("clam")  # the only built-in theme that takes custom colours everywhere
    root.configure(bg=BG)
    root.option_add("*TCombobox*Listbox.background", FIELD)
    root.option_add("*TCombobox*Listbox.foreground", FG)
    root.option_add("*TCombobox*Listbox.selectBackground", PURPLE)
    st.configure(".", background=BG, foreground=FG, fieldbackground=FIELD, bordercolor=LINE,
                 darkcolor=BG, lightcolor=BG, troughcolor=PANEL, focuscolor=PURPLE,
                 selectbackground=PURPLE, selectforeground="white", insertcolor=FG)
    st.configure("TLabelframe", background=BG, bordercolor=LINE)
    st.configure("TLabelframe.Label", background=BG, foreground=PURPLE_HI)
    st.configure("TButton", background=PANEL, foreground=FG, bordercolor=LINE, padding=(4, 2))
    st.map("TButton", background=[("pressed", PURPLE), ("active", "#2a2140"), ("disabled", BG)],
           foreground=[("disabled", GRAY)], bordercolor=[("active", PURPLE)])
    st.configure("TCheckbutton", background=BG, foreground=FG, indicatorbackground=FIELD,
                 indicatorforeground=PURPLE_HI)
    st.map("TCheckbutton", background=[("active", BG)], indicatorbackground=[("selected", PURPLE)])
    for w in ("TCombobox", "TEntry", "TSpinbox"):
        st.configure(w, fieldbackground=FIELD, foreground=FG, background=PANEL, arrowcolor=PURPLE_HI)
        st.map(w, fieldbackground=[("readonly", FIELD)], foreground=[("readonly", FG)],
               bordercolor=[("focus", PURPLE)])
    st.configure("TNotebook", background=BG, bordercolor=LINE, tabmargins=(0, 4, 0, 0))
    st.configure("TNotebook.Tab", background=PANEL, foreground=MUTED, padding=(12, 4), bordercolor=LINE)
    st.map("TNotebook.Tab", background=[("selected", PURPLE)], foreground=[("selected", "white")])
    st.configure("Vertical.TScrollbar", background=PANEL, arrowcolor=MUTED)


def main():
    root = tk.Tk()
    dark_theme(root)
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()

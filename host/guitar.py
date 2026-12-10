"""Settings, pick gestures, demos and MIDI input."""

import math
import queue
import re
import sys
import threading
import time
from pathlib import Path

import yaml

from link import Link, RobotError

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "config.yaml"
CALIBRATION = HERE / "calibration.yaml"
SONGS = HERE / "songs"

if sys.platform == "win32":  # Windows sleeps in 15.6 ms steps unless asked for 1 ms
    try:
        import ctypes
        ctypes.windll.winmm.timeBeginPeriod(1)
    except Exception:
        pass


# ---------------------------------------------------------------- settings
def load():
    cfg = yaml.safe_load(CONFIG.read_text()) or {}
    cal = yaml.safe_load(CALIBRATION.read_text()) if CALIBRATION.exists() else None
    return cfg, cal or {}


def save_calibration(cal):
    CALIBRATION.write_text("# Written by the GUI. Overrides config.yaml\n" + yaml.safe_dump(cal, sort_keys=False))


def merged(cfg, cal, key):
    """A section from config.yaml with any calibrated values on top."""
    base = cfg.get(key, {})
    over = cal.get(key)
    if isinstance(base, dict):
        return {**base, **(over or {})}
    return base if over is None else over


def connect(port, cfg, cal):
    link = Link(port)
    apply(link, cfg, cal)
    return link


def apply(link, cfg, cal):
    lim = merged(cfg, cal, "limits")
    link.set_limits(lim["vx"], lim["ax"], lim["vphi"], lim["aphi"])
    link.set_signs(*merged(cfg, cal, "signs"))
    link.travel = float(merged(cfg, cal, "travel"))


# ---------------------------------------------------------------- gestures
MM_PER_DEG = 90 / 360  # belt per degree of pick
MARGIN = 0.9           # share of each speed limit that planned motion uses
A_MARGIN = 0.8         # share of each acceleration limit, lower so GRBL keeps up on curves
PHI_MAX = 40.0  # most tilt any gesture asks for, inside link.py's 42


def gestures(cfg, cal):
    """Gesture settings with calibration on top."""
    return {**(cfg.get("gestures") or {}), **(cal.get("gestures") or {})}


class Tops(dict):
    """Open string tops, lowered by how far each fret carriage pulls its string down."""

    def __init__(self, base, drop):
        super().__init__(base)
        self.drop = drop

    def __getitem__(self, n):
        return super().__getitem__(n) - self.drop(n)

    def values(self):
        return [self[n] for n in self]

    def items(self):
        return [(n, self[n]) for n in self]

    def get(self, n, default=None):
        return self[n] if n in self else default


class Guitar:
    """Tip math and gestures. Heights are mm above the tip's lowest point, with the pick straight down. Tilting by
    phi raises the tip R(1 - cos phi) and moves it R sin(phi) sideways, so the carriage shifts to keep the tip
    in place. Motion near the strings goes out as one streamed path."""

    def __init__(self, link, cfg, cal, cancel=None, drop=None):
        g = gestures(cfg, cal)
        self.link, self.cancel = link, cancel
        self.R = float(g.get("tip_radius", 51.6))
        hmax = self.R * (1 - math.cos(math.radians(PHI_MAX)))
        self.clear = max(float(g.get("clear_mm", 1.2)), 0.2)
        self.dig = max(float(g.get("dig_mm", 1.3)), 0.0)
        self.strum_dig = max(float(g.get("strum_dig_mm", 1.0)), 0.0)
        h0 = float(g.get("string_height", 1.3))
        hs = {int(k): float(v) for k, v in (cal.get("string_heights") or {}).items()}
        self.heights = {n: hs.get(n, h0) for n in range(1, 7)}  # string tops, mm above the lowest tip point
        if drop:
            self.heights = Tops(self.heights, drop)
        self.open_heights = {n: hs.get(n, h0) for n in range(1, 7)}
        self.lift = min(max(self.open_heights.values()) + self.clear, hmax)  # open heights, so it stays put
        self.up = self.deg(self.lift)  # lifted tilt
        self.margin = float(g["string_margin"])
        self.end_zone = float(g["end_zone"])
        self.width = float(g.get("pluck_width", 0.6))
        self.pluck_time = float(g.get("pluck_time", 0))
        self.ready_wait = float(g.get("ready_wait", 1.0))
        self.tilt_trim = float(g.get("tilt_trim", 0.4))
        self.lean_mode = str(g.get("pluck_lean", "lead")).lower()  # lead, trail or fixed
        self.lim = merged(cfg, cal, "limits")
        self.strings = {int(k): float(v) for k, v in (cal.get("strings") or {}).items()}
        if len(self.strings) < 6:  # guess the rest from the spacing
            mid = link.travel / 2
            for n in range(1, 7):
                self.strings.setdefault(n, mid + (n - 3.5) * float(g["string_spacing"]))
        self.side = 1     # which way the pick leans while lifted
        self.tip = None   # tip x where the last gesture ended
        self.tip_h = None  # tip height when resting on a string, None when lifted

    # ------------------------------------------------------------ geometry
    def deg(self, h):
        """Tilt that puts the tip h mm above its lowest point."""
        return math.degrees(math.acos(min(max(1 - h / self.R, -1.0), 1.0)))

    def height(self, phi):
        return self.R * (1 - math.cos(math.radians(phi)))

    def floor_at(self, h):
        """Bottom of a pluck on a string whose top is h."""
        return min(max(h - self.dig, 0.0), self.lift - 0.2)

    def strum_at(self, h):
        return min(max(h - self.strum_dig, 0.0), self.lift - 0.1)

    def tip_x(self, x, phi):
        return x + self.R * math.sin(math.radians(phi))

    def carriage_x(self, tip, phi):
        return tip - self.R * math.sin(math.radians(phi))

    def spacing(self):
        xs = sorted(self.strings.values())
        gaps = sorted(b - a for a, b in zip(xs, xs[1:]))
        return gaps[len(gaps) // 2] if gaps else 10.0

    def x_range(self):
        """Carriage range where a tilted pick can't reach the frame."""
        return self.end_zone, self.link.travel - self.end_zone

    def lean(self):
        """Lift side that keeps the carriage inside its travel for every string. 1 or -1."""
        xs = sorted(self.strings.values())
        a = self.width * self.spacing() / 2
        lo, hi = xs[0] - max(a, self.margin), xs[-1] + max(a, self.margin)
        lim_lo, lim_hi = 5.0, self.link.travel - 5.0

        def overflow(side):
            off = self.R * math.sin(math.radians(side * self.up))
            return max(0, lim_lo - (lo - off)) + max(0, (hi - off) - lim_hi)
        return min((1, -1), key=lambda sd: (overflow(sd), sd != self.side))

    def _fits(self, tip, phi):
        """Whether the carriage can put the tip at tip with the pick at phi."""
        return 5.0 <= self.carriage_x(tip, phi) <= self.link.travel - 5.0

    # ------------------------------------------------------------ motion
    def _check(self):
        if self.cancel is not None and self.cancel.is_set():
            raise RobotError("stopped")

    def _profile(self, at, n=160):
        """Fastest way along at(e) inside the carriage, pick and belt limits. Returns the time at each of n+1
        evenly spaced e, and de/dt there."""
        k = max(float(self.link.speed), 0.05)  # the speed slider
        lim = self.lim
        vl = (MARGIN * k * lim["vx"], MARGIN * k * lim["vphi"]) + (MARGIN * k * float(lim.get("vbelt", 250)),) * 2
        al = (A_MARGIN * k * k * lim["ax"], A_MARGIN * k * k * lim["aphi"])
        q = []
        for i in range(n + 1):
            tip, phi = at(i / n)
            x = self.carriage_x(tip, phi)
            q.append((x, phi, x - MM_PER_DEG * phi, x + MM_PER_DEG * phi))  # carriage, pick, belt A, belt B
        h = 1.0 / n
        d1 = [[(q[min(i + 1, n)][j] - q[max(i - 1, 0)][j]) / ((min(i + 1, n) - max(i - 1, 0)) * h) for j in range(4)]
              for i in range(n + 1)]
        d2 = [[(q[i + 1][j] - 2 * q[i][j] + q[i - 1][j]) / (h * h) if 0 < i < n else 0.0 for j in range(2)]
              for i in range(n + 1)]
        top = []  # most (de/dt)^2 allowed at each sample
        for i in range(n + 1):
            c = [(vl[j] / abs(d1[i][j])) ** 2 for j in range(4) if abs(d1[i][j]) > 1e-9]
            # on a curve each axis needs some acceleration just to keep to the path, so speed is capped there too
            moving = [j for j in range(2) if abs(d1[i][j]) > 1e-9]
            c += [al[j] / abs(d2[i][j]) for j in range(2) if j not in moving and abs(d2[i][j]) > 1e-9]
            if len(moving) == 2:
                gap = abs(d2[i][0] / d1[i][0] - d2[i][1] / d1[i][1])
                if gap > 1e-9:
                    c.append((al[0] / abs(d1[i][0]) + al[1] / abs(d1[i][1])) / gap)
            top.append(min(c, default=1e12))

        def accel(i, u, hi):
            """Most (hi) or least path acceleration the axis acceleration limits allow at speed^2 u."""
            lo_b, hi_b = -1e12, 1e12
            for j in range(2):
                a, b = d1[i][j], d2[i][j] * u
                if abs(a) > 1e-9:
                    r1, r2 = (-al[j] - b) / a, (al[j] - b) / a
                    lo_b, hi_b = max(lo_b, min(r1, r2)), min(hi_b, max(r1, r2))
            if lo_b > hi_b:
                return 0.0
            return hi_b if hi else lo_b

        u = [0.0] * (n + 1)
        for i in range(n):
            u[i + 1] = min(top[i + 1], max(0.0, u[i] + 2 * h * accel(i, u[i], True)))
        u[n] = 0.0
        for i in range(n, 0, -1):
            u[i - 1] = min(u[i - 1], max(0.0, u[i] - 2 * h * accel(i, u[i], False)))
        t = [0.0]
        for i in range(n):
            t.append(t[-1] + h / max((math.sqrt(u[i]) + math.sqrt(u[i + 1])) / 2, 1e-6))
        return t, [math.sqrt(v) for v in u], [r[:2] for r in d1]

    def _duration(self, at):
        return max(self._profile(at)[0][-1], 0.02)

    def _stream(self, at, target=0.0, slow=1.0):
        """Follow at(e) from e = 0 to 1, stretched to target and slowed by slow. Sent as G1 segments about 10 ms
        long. Returns just before it ends, so the next gesture blends in."""
        t, v, d1 = self._profile(at)
        T0 = max(t[-1], 0.02)
        scale = max(target, T0) / T0 * slow
        n = len(t) - 1
        segs, last = [], 0.0
        for i in range(1, n + 1):
            if (t[i] - last) * scale < 0.01 and i < n:
                continue
            tip, phi = at(i / n)
            # one driver trails the other by about 2 ms, which tips the pick with carriage speed
            trim = -self.tilt_trim * d1[i][0] * v[i] / scale / 100.0
            segs.append((self.carriage_x(tip, phi), phi + trim, (t[i] - last) * scale))
            last = t[i]
        self._check()
        end = self.link.stream(segs)
        while time.time() < end - 0.03:
            self._check()
            time.sleep(min(0.01, max(end - 0.03 - time.time(), 0)))
        return T0 * scale

    def _k(self, speed=1.0):
        """Speed scale that keeps a carriage move under vbelt. Faster and the drivers lag unevenly, which wobbles
        the tip."""
        slider = max(float(getattr(self.link, "speed", 1.0)), 0.05)
        cap = MARGIN * float(self.lim.get("vbelt", 250)) / (float(self.lim["vx"]) * slider)
        return min(max(speed, 0.1), 1.0, cap)

    def _move_lifted(self, tip, speed=1.0):
        """Carriage move with the tilt held at the lifted angle. The tip stays at lift height."""
        self._check()
        phi = self.side * self.up
        self.link.move(self.carriage_x(tip, phi), phi, speed=self._k(speed))

    def _travel(self, tip):
        """Lifted travel that puts the tip at tip, streamed so it blends into the next motion."""
        if self.tip is None:
            self._move_lifted(tip)
            self.tip = tip
            return
        if self.tip_h is not None:
            self._raise()
        start, phi = self.tip, self.side * self.up
        if abs(tip - start) > 0.01:
            self._check()
            self.link.wait_idle()
            self._stream(lambda e: (start + (tip - start) * e, phi))
        self.tip = tip

    def _raise(self):
        """Lift the tip straight up from where it rests."""
        tip, lo, up = self.tip, self.side * self.deg(self.tip_h), self.side * self.up
        self._stream(lambda e: (tip, lo + (up - lo) * e))
        self.tip_h = None

    def lift_here(self):
        """Raise the tip to lift height where it is now, keeping the side it already leans."""
        self.link.wait_idle()
        x, phi = self.link.pose
        here = self.tip_x(x, phi)
        if abs(phi) > 1:
            self.side = 1 if phi > 0 else -1
        else:  # straight down, so either side works. Take one the carriage can reach
            fits = [sd for sd in (self.side, -self.side)
                    if 5.0 <= self.carriage_x(here, sd * self.up) <= self.link.travel - 5.0]
            self.side = fits[0] if fits else self.side
        up = self.side * self.up
        if abs(phi - up) > 0.2 and not self._fits(here, up):
            # too near the end of travel to lift all the way on this side. Lift as far as the carriage allows,
            # then finish lifting while the tip moves away from the end, if that first lift clears the strings
            lim = 5.0 if self.side > 0 else self.link.travel - 5.0
            room = (here - lim) * self.side / self.R
            part = self.side * math.degrees(math.asin(min(max(room, 0.0), 1.0)))
            away = lim + self.side * self.R * math.sin(math.radians(self.up))
            lo, hi = sorted((here, away))
            near = [self.heights[k] for k, xk in self.strings.items() if lo - 1.0 <= xk <= hi + 1.0]
            if self.height(part) >= max(near, default=0.0) + 0.3:
                if abs(part) > abs(phi):
                    self._stream(lambda e: (here, phi + (part - phi) * e))
                    phi = part
                self._stream(lambda e, p=phi: (here + (away - here) * e, p + (up - p) * e))
                self.tip, self.tip_h = away, None
                return
        if abs(phi - up) > 0.2:
            self._stream(lambda e: (here, phi + (up - phi) * e))
        self.tip, self.tip_h = here, None

    def flip(self, at_x, want):
        """Change the lean side with the tip held at at_x, which must be clear of the strings."""
        if want == self.side:
            return
        self._travel(at_x)
        old, new = self.side * self.up, want * self.up
        self._stream(lambda e: (at_x, old + (new - old) * e))
        self.side, self.tip = want, at_x

    def ready(self, pause=True):
        """Lift, travel to just past the highest string, take the first pluck's lean, and pause."""
        self.lift_here()
        if self.lean_mode in ("lead", "trail"):
            want = -1 if self.lean_mode == "lead" else 1  # the first pluck heads left
        else:
            want = self.play_side()
        ends = [max(self.strings.values()) + self.margin, min(self.strings.values()) - self.margin]
        both = [p for p in ends if self._fits(p, want * self.up) and self._fits(p, self.side * self.up)]
        park = (both or [p for p in ends if self._fits(p, want * self.up)] or ends)[0]  # past the strings, in reach
        self._travel(park)
        self.flip(park, want)
        if pause:
            time.sleep(self.ready_wait)
        self.tip = park

    def play_side(self):
        """The lean hop and fixed play with. Left leaning unless the carriage can't."""
        now, self.side = self.side, -1
        want = self.lean()
        self.side = now
        return want

    def hover(self, string):
        """Rest the tip on top of a string at its recorded height, to check where it is. Uses the playing lean, so
        a small pick zero error cancels out."""
        if self.tip is None:
            self.lift_here()
        xs = self.strings[string]
        want = self.play_side()
        if not self._fits(xs, want * self.up):
            want = -want
        if want != self.side:
            self.flip(self._flip_spot(xs), want)  # change lean in a gap, clear of the strings
        self._travel(xs)
        up, on = self.side * self.up, self.side * self.deg(self.heights[string])
        self._stream(lambda e: (xs, up + (on - up) * e))
        self.tip_h = self.heights[string]

    def _flip_spot(self, near):
        """A spot clear of the strings where the pick can lean either way, nearest near."""
        xs = sorted(self.strings.values())
        spots = [(a + b) / 2 for a, b in zip(xs, xs[1:])] + [xs[0] - self.margin, xs[-1] + self.margin]
        ok = [p for p in spots if self._fits(p, self.up) and self._fits(p, -self.up)] or spots
        return min(ok, key=lambda p: abs(p - near))

    def straighten(self):
        """Park past the highest string and bring the pick straight down there."""
        self.ready(pause=False)
        tip, up = self.tip, self.side * self.up
        self._stream(lambda e: (tip, up * (1 - e)))
        self.tip = self.tip_h = None  # no longer lifted

    # ------------------------------------------------------------ gestures
    def _set_lean(self, xs, d):
        """Lead tilts the tip toward the sweep, trail away from it. The flip happens in the gap before the string,
        where the tip can pass straight down."""
        if self.lean_mode not in ("lead", "trail"):
            return
        want = d if self.lean_mode == "lead" else -d
        if want == self.side:
            return
        others = [v for v in self.strings.values() if (v - xs) * d < 0]
        if others:
            gap = (xs + min(others, key=lambda v: abs(v - xs))) / 2
        else:  # outside the outer string, pulled in if the carriage can't reach both tilts there
            reach = self.R * math.sin(math.radians(self.up)) + 5.0
            gap = min(max(xs - d * self.margin, reach), self.link.travel - reach)
            if abs(gap - xs) < 3:
                gap = xs - d * self.margin
        self.flip(gap, want)

    def pluck_path(self, xs, d, floor):
        """One curve from lifted on the near side, under the string, to lifted on the far side."""
        a = self.width * self.spacing() / 2
        pu, pf, s = self.up, self.deg(floor), self.side
        return lambda e: (xs - d * a * math.cos(math.pi * e), s * (pf + (pu - pf) * (1 - math.sin(math.pi * e))))

    def pluck(self, string, speed=1.0, wait=True):
        """Travel lifted to the near side of the string, pass under it, and lift on the far side."""
        if self.tip is None:
            self.ready()
        xs = self.strings[string]
        if self.lean_mode == "hop":
            d = self.side  # always sweep the way the tip leans, crossing over the string lifted if needed
        else:
            d = 1 if xs >= self.tip else -1
            self._set_lean(xs, d)
        slow = 1 / min(max(speed, 0.1), 1.0)
        a = self.width * self.spacing() / 2
        floor = self.floor_at(self.heights[string])
        self._travel(xs - d * a)
        self._stream(self.pluck_path(xs, d, floor), self.pluck_time, slow)
        self.tip = xs + d * a

    def beyond(self, n, d):
        """Halfway from string n to its neighbour in direction d (+1 is higher x), or past it if none."""
        xs = self.strings[n]
        nxt = [x for x in self.strings.values() if (x - xs) * d > 0.5]
        return (xs + min(nxt, key=lambda x: abs(x - xs))) / 2 if nxt else xs + d * self.margin

    def strum(self, down=True, speed=1.0, wait=True, first=None, last=None):
        """Lower just outside the first string, drag to the last with the tip trailing, and lift just past it.
        A down strum goes from string 6 toward string 1. Without first and last it covers all six."""
        if first is None:
            first, last = (6, 1) if down else (1, 6)
        if self.tip is None:
            self.lift_here()
        xa, xb = self.strings[first], self.strings[last]
        d = 1 if xb > xa else -1
        start, end = self.beyond(first, -d), self.beyond(last, d)
        pts = sorted((self.strings[n], self.strum_at(self.heights[n])) for n in range(1, 7))

        def size(x):
            """Strum tilt, following the string tops, flat past the outer strings."""
            if x <= pts[0][0]:
                return self.deg(pts[0][1])
            for (xa, ha), (xb, hb) in zip(pts, pts[1:]):
                if x <= xb:
                    return self.deg(ha + (hb - ha) * (x - xa) / max(xb - xa, 1e-9))
            return self.deg(pts[-1][1])

        sign = -math.copysign(1.0, end - start)  # tip trails the motion, unless the carriage can't reach that way
        if not all(self._fits(x, sign * size(x)) for x in (start, end)):
            sign = -sign

        def tilt(x):
            return sign * size(x)

        self._travel(start)
        fits = [sd for sd in (self.side, -self.side) if all(self._fits(x, sd * self.up) for x in (start, end))]
        self.side = fits[0] if fits else self.lean()
        up = self.side * self.up
        self.flip(start, self.side)
        t0, t1 = tilt(start), tilt(end)
        self._stream(lambda e: (start, up + (t0 - up) * e))
        drag = lambda e: (start + (end - start) * e, tilt(start + (end - start) * e))  # noqa: E731
        self._stream(drag, slow=1 / min(max(speed, 0.1), 1.0))
        self._stream(lambda e: (end, t1 + (up - t1) * e))
        self.tip = end

    def lead(self, kind, a, b=None):
        """Roughly how long after a gesture starts its first string sounds, in seconds. Ignores lean flips."""
        if self.tip is None:
            return 0.0
        if kind == "pluck":
            xs = self.strings[a]
            d = self.side if self.lean_mode == "hop" else (1 if xs >= self.tip else -1)
            start = xs - d * self.width * self.spacing() / 2
            t = max(self._duration(self.pluck_path(xs, d, self.floor_at(self.heights[a]))), self.pluck_time) / 2
        else:
            xa, xb = self.strings[a], self.strings[b]
            start = self.beyond(a, -1 if xb > xa else 1)
            t = 0.15
        tip, phi = self.tip, self.side * self.up
        if self.tip_h is not None:  # rises off the string first
            lo = self.side * self.deg(self.tip_h)
            t += self._duration(lambda e: (tip, lo + (phi - lo) * e))
        if abs(start - tip) > 0.05:
            t += self._duration(lambda e: (tip + (start - tip) * e, phi))
        return t


# ---------------------------------------------------------------- songs
NOTE_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
STANDARD = "E2 A2 D3 G3 B3 E4"


def song_files():
    if not SONGS.exists():
        return []
    return sorted(p for p in SONGS.iterdir() if p.suffix.lower() in (".mid", ".midi"))


def note_name(n):
    return f"{NOTE_NAMES[n % 12]}{n // 12 - 1}"


def note_number(name):
    """C4 is 60. Sharps with # and flats with b."""
    m = re.fullmatch(r"([A-Ga-g])([#b]?)(-?\d)", name.strip())
    if not m:
        raise ValueError(f"{name} is not a note like E2 or C#4")
    n = NOTE_NAMES.index(m.group(1).upper()) + (m.group(2) == "#") - (m.group(2) == "b")
    return n + 12 * (int(m.group(3)) + 1)


def parse_tuning(text):
    """Six notes from the low string up, like E2 A2 D3 G3 B3 E4. Returns the notes of strings 1 to 6."""
    notes = [note_number(t) for t in (text or STANDARD).split()]
    if len(notes) != 6:
        raise ValueError("a tuning needs six notes, low string first")
    return notes[::-1]


def string_for(note, tuning):
    """The string to play a note on. Exact pitch first, then the same note an octave away, then the nearest."""
    return min(range(1, 7), key=lambda s: (tuning[s - 1] != note, (tuning[s - 1] - note) % 12 != 0,
                                           abs(tuning[s - 1] - note)))


def midi_notes(path):
    """Note starts as (seconds, [notes]), with notes within 30 ms of each other as one chord, and the
    file's first tempo in BPM. Drums on channel 10 are left out."""
    import mido
    mf = mido.MidiFile(str(path))
    bpm = next((mido.tempo2bpm(m.tempo) for tr in mf.tracks for m in tr if m.type == "set_tempo"), 120.0)
    t, groups = 0.0, []
    for msg in mf:
        t += msg.time
        if msg.type == "note_on" and msg.velocity > 0 and msg.channel != 9:
            if groups and t - groups[-1][0] < 0.03:
                groups[-1][1].append(msg.note)
            else:
                groups.append((t, [msg.note]))
    return groups, bpm


def song_bpm(path):
    return round(midi_notes(path)[1], 1)


def fret_choices(note, tun, frets):
    """(score, string, fret) for every way to play a note. 0 exact, 1 an octave off, else 2 + semitones off.
    A string with a carriage only plays its taught frets. One without plays open."""
    out = []
    for s, p in enumerate(tun, 1):
        for f in (frets[s] if s in frets else {0: None}):  # a carriage with nothing taught can't play
            d = p + f - note
            out.append((0 if d == 0 else 1 if d % 12 == 0 else 2 + abs(d), s, f))
    return out


def assign_frets(groups, tun, frets, ring=0.0):
    """Picks a string and fret for every note, one chord at a time. Exact pitch matters most, then not
    moving a carriage before its string has rung for `ring` seconds, then moving less.
    Returns [(t, {string: fret})]."""
    pos, last = {}, {}  # string -> fret its carriage is at, when the string last sounded
    out = []
    for t, notes in groups:
        used = {}
        for n in sorted(notes):
            best = None
            for score, st, f in fret_choices(n, tun, frets):
                if st in used:
                    continue
                moves = st in frets and pos.get(st, f) != f
                key = (score, moves and t - last.get(st, -1e9) < ring,
                       abs(frets[st][f] - frets[st][pos[st]]) if moves else 0)
                if best is None or key < best[0]:
                    best = (key, st, f)
            if best:  # else no free string for this chord note
                used[best[1]] = best[2]
        for st, f in used.items():
            last[st] = t
            if st in frets:
                pos[st] = f
        if used:
            out.append((t, used))
    return out


def load_song(path, bpm=None, tuning=STANDARD, frets=None, fret_ring=0.0):
    """Timed events (seconds, kind, first, last, speed) from a MIDI file.
    Notes go to the string tuned closest to them. A chord strums from its lowest string to its highest."""
    groups, file_bpm = midi_notes(path)
    scale = file_bpm / bpm if bpm else 1.0
    tun = parse_tuning(tuning)
    if frets:
        return _fretted_events(groups, scale, tun, frets, fret_ring)
    events = []
    for t, notes in groups:
        strs = {string_for(n, tun) for n in notes}
        lo, hi = max(strs), min(strs)
        if lo == hi:
            events.append((t * scale, "pluck", lo, None, 1.0))
        else:
            events.append((t * scale, "chord", lo, hi, 1.0))
    return events


def _fretted_events(groups, scale, tun, frets, ring=0.0):
    """Events like load_song's, each with a sixth item, {string: fret} for the carriages it needs.
    frets maps a string to {fret: steps}."""
    timed = [(t * scale, notes) for t, notes in groups]
    events = []
    for t, used in assign_frets(timed, tun, frets, ring):
        strs = sorted(used, reverse=True)
        need = {s: f for s, f in used.items() if s in frets}
        if len(strs) == 1:
            events.append((t, "pluck", strs[0], None, 1.0, need))
        else:
            events.append((t, "chord", strs[0], strs[-1], 1.0, need))
    return events


def play_song(g, events, log=print, frets=None):
    """Starts each gesture early so its first string sounds on time, or as soon as it can. With frets, each
    carriage moves to its next fret once its string has rung."""
    if not events:
        return
    g.ready()
    nxt = {}  # string -> (song time, fret) it needs next, filled from the back
    upcoming = []
    for e in reversed(events):
        need = e[5] if len(e) > 5 else {}
        upcoming.append(dict(nxt))
        nxt.update({s: (e[0], f) for s, f in need.items()})
    upcoming.reverse()
    if frets:
        for s, (_, f) in nxt.items():
            frets.move(s, f)
    queued = []  # (wall time, string, fret) moves held back while a string rings

    def service():
        for q in [q for q in queued if q[0] <= time.time()]:
            queued.remove(q)
            frets.move(q[1], q[2])
    def lead(kind, a, b):
        return g.lead("strum" if kind == "chord" else kind, a, b)

    t0 = time.time() + 0.1 + lead(*events[0][1:4]) - events[0][0]
    for i, (t, kind, a, b, speed, *rest) in enumerate(events):
        need = rest[0] if rest else {}
        if kind == "chord" and (g.strings[b] - g.strings[a]) * g.side > 0:
            a, b = b, a  # strum the way the pick already trails, so it never has to flip its lean
        start = t0 + t - lead(kind, a, b)
        while time.time() < start:
            g._check()
            if frets:
                service()
            time.sleep(min(0.01, max(start - time.time(), 0)))
        if frets and need:
            for q in [q for q in queued if q[1] in need]:
                queued.remove(q)
                frets.move(q[1], q[2])  # needed now, ringing or not
            end = time.time() + 1.0
            while not all(frets.there(s, f) for s, f in need.items()) and time.time() < end:
                g._check()
                service()
                time.sleep(0.005)
        if kind == "pluck":
            g.pluck(a, speed)
        else:
            g.strum(first=a, last=b, speed=speed)
        if frets:
            for s in need:
                if s in upcoming[i]:
                    queued.append((time.time() + frets.ring, s, upcoming[i][s][1]))  # let it ring first
            service()
    log("song done")


class Demos:
    NAMES = ("sweep", "wiggle", "pluck", "arpeggio", "strum", "weave")

    def __init__(self, link, cfg, cal, cancel, scale=1.0, drop=None):
        self.link, self.cancel, self.scale = link, cancel, scale
        self.g = Guitar(link, cfg, cal, cancel=cancel, drop=drop)
        self.lim = merged(cfg, cal, "limits")

    def _check(self):
        if self.cancel.is_set():
            raise RobotError("stopped")

    def run(self, name):
        if not (self.link.homed and self.link.zeroed):
            raise RobotError("home the carriage and zero the pick first")
        getattr(self, name)()
        self.g.straighten()  # every demo ends straight down just past the highest string

    def sweep(self):
        """Carriage end to end with the pick lifted, clear of the strings."""
        g = self.g
        g.lift_here()
        lo, hi = g.x_range()
        for _ in range(3):
            for x in (lo, hi):
                self._check()
                self.link.move(x, g.side * g.up)

    def wiggle(self):
        """Carriage still in the middle while the pick swings side to side, a fast strum over a few strings."""
        g = self.g
        g.lift_here()
        lo, hi = g.x_range()
        mid = (lo + hi) / 2
        g._move_lifted(g.tip_x(mid, g.side * g.up))
        for _ in range(4):
            for s in (-g.side, g.side):
                self._check()
                self.link.move(mid, s * g.up)
        g.tip = g.tip_x(mid, g.side * g.up)

    def pluck(self):
        """Every string one way, then every string back, so both directions hit all six."""
        for n in (6, 5, 4, 3, 2, 1, 1, 2, 3, 4, 5, 6):
            self._check()
            self.g.pluck(n)

    def arpeggio(self):
        """Fingerpicking style patterns that jump across the strings."""
        for pattern in ((6, 3, 2, 1, 2, 3), (5, 3, 2, 1, 2, 3), (4, 2, 3, 1, 3, 2), (6, 4, 1, 3, 2, 5)):
            for n in pattern:
                self._check()
                self.g.pluck(n)

    def strum(self):
        for down in (True, False, True, False):
            self._check()
            self.g.strum(down)

    def weave(self, cycles=3):
        """Carriage in long sweeps while the pick rocks between lifted and fully tilted. Never below lift height."""
        g = self.g
        g.lift_here()
        lo, hi = g.x_range()
        mid, ax = (lo + hi) / 2, (hi - lo) / 2 * 0.9
        p0 = g.up
        ap = (min(PHI_MAX, p0 + 20) - p0) / 2
        k, lim = self.scale, self.lim
        # fastest loop that stays well inside the speed and acceleration limits. The pick runs twice as fast
        w = min(0.7 * k * lim["vx"] / ax, math.sqrt(0.5 * k * k * lim["ax"] / ax),
                0.7 * k * lim["vphi"] / (2 * ap), math.sqrt(0.5 * k * k * lim["aphi"] / ap) / 2)
        period = max(2 * math.pi / w, 0.8)
        s = g.side
        self.link.move(mid, s * (p0 + ap))
        steps = max(int(cycles * period / 0.02), 1)
        pts = [(i / steps * cycles * 2 * math.pi) for i in range(1, steps + 1)]
        end = self.link.stream([(mid + ax * math.sin(t), s * (p0 + ap + ap * math.sin(2 * t)), 0.02) for t in pts])
        while time.time() < end:
            self._check()
            time.sleep(0.02)
        self.link.wait_idle()
        self.link.move(mid, s * p0)
        g.tip = g.tip_x(mid, s * p0)


# ---------------------------------------------------------------- MIDI
def midi_inputs():
    import mido
    return mido.get_input_names()


class MidiIn:
    """Plays notes from a MIDI input, such as a loopMIDI port from Ableton. Mapped notes pluck their string, moving
    its fret carriage first if it has one. Strum notes strum. Notes play one at a time, and new ones are dropped
    once max_queued are waiting."""

    def __init__(self, link, cfg, cal, can_play=lambda: True, drop=None,
                 fret_map=None, fret_player=None):
        m = merged(cfg, cal, "midi")
        self.link, self.can_play, self.drop = link, can_play, drop
        self.fret_map, self.fret_player = fret_map, fret_player
        self.cfg, self.cal = cfg, cal
        self.notes = {int(k): int(v) for k, v in m["notes"].items()}
        self.nearest = bool(m.get("nearest", True))
        self.channel = m.get("channel")
        self.strum_down, self.strum_up = m.get("strum_down"), m.get("strum_up")
        self.max_queued = int(m.get("max_queued", 6))
        self.port = None
        self.jobs = queue.Queue()
        self.alive = True
        self.last = ""
        threading.Thread(target=self._play, daemon=True).start()

    def open(self, name):
        import mido
        self.close()
        self.port = mido.open_input(name, callback=self._on_msg)

    def close(self):
        if self.port:
            self.port.close()
            self.port = None

    def _on_msg(self, msg):
        if msg.type != "note_on" or msg.velocity == 0:
            return
        if self.channel and msg.channel + 1 != int(self.channel):
            return
        self.last = f"note {msg.note} vel {msg.velocity}"
        self.jobs.put((msg.note, msg.velocity))

    def action(self, note):
        """('strum', down) or ('pluck', string) or None."""
        if note == self.strum_down:
            return "strum", True
        if note == self.strum_up:
            return "strum", False
        if note in self.notes:
            return "pluck", self.notes[note]
        if self.nearest and self.notes:
            return "pluck", self.notes[min(self.notes, key=lambda n: abs(n - note))]
        return None

    def _pick_fret(self, note, fm, fp):
        """Pick (string, fret_or_None) minimizing pitch error first, then carriage travel."""
        tun = parse_tuning(merged(self.cfg, self.cal, "tuning") or STANDARD)
        choices = fret_choices(note, tun, fm)
        if not choices:
            return None
        _, s, f = min(choices, key=lambda c: (c[0], fp.dist(c[1], c[2]) if c[1] in fm else 0))
        return s, (f if s in fm else None)

    def _move_fret(self, s, f, fp, timeout=1.0):
        """Command carriage on string s to fret f and wait for it to arrive."""
        if fp.there(s, f):
            return True
        fp.move(s, f)
        end = time.time() + timeout
        while self.alive and not fp.there(s, f) and time.time() < end:
            time.sleep(0.005)
        return fp.there(s, f)

    def _play(self):
        side, tip, tip_h = 1, None, None
        while self.alive:
            note, vel = self.jobs.get()
            lk = self.link
            if lk is None or not self.can_play() or not (lk.homed and lk.zeroed and lk.enabled):
                continue
            if self.jobs.qsize() >= self.max_queued:
                continue  # robot behind, drop the note

            act = None
            fret_target = None
            fm = self.fret_map() if self.fret_map else None
            fp = self.fret_player() if (fm and any(fm.values()) and self.fret_player) else None

            if note == self.strum_down:
                act = ("strum", True)
            elif note == self.strum_up:
                act = ("strum", False)
            elif fp:
                picked = self._pick_fret(note, fm, fp)
                if picked:
                    s, f = picked
                    act = ("pluck", s)
                    fret_target = f
                    self.last = f"{note_name(note)} -> s{s}" + (f" f{f}" if f is not None else " open")
            else:
                act = self.action(note)

            if not act:
                continue

            if fret_target is not None:
                try:
                    self._move_fret(act[1], fret_target, fp)
                except Exception:  # noqa: BLE001
                    continue

            guitar = Guitar(lk, self.cfg, self.cal, drop=self.drop)  # rebuilt after fret arrives
            guitar.side, guitar.tip, guitar.tip_h = side, tip, tip_h
            guitar.ready_wait = 0  # no pause before the first note
            speed = 0.5 + 0.5 * vel / 127  # soft notes pluck up to twice as slow
            try:
                if act[0] == "pluck":
                    guitar.pluck(act[1], speed=speed)
                else:
                    guitar.strum(act[1], speed=speed)
            except RobotError:
                pass
            side, tip, tip_h = guitar.side, guitar.tip, guitar.tip_h

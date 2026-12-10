"""Serial link to the pick, running stock GRBL 1.1h on the Uno (see firmware/grbl).

GRBL runs the mechanism as CoreXY. X is the carriage in mm and Y is the pick belt, 0.25 mm per degree.
Everything outside this file works in carriage mm and pick degrees.
"""

import collections
import threading
import time

import serial

MM_PER_DEG = 0.25
X_MARGIN, PHI_LIMIT = 5.0, 42.0  # soft limits once homed and zeroed
UNREF_SCALE = 0.25               # speed before homing and zeroing
RX_ROOM = 120                    # of the Uno's 128 byte receive buffer


class RobotError(RuntimeError):
    pass


class _Line:
    def __init__(self, n):
        self.n, self.done, self.error = n, threading.Event(), None


class Link:
    def __init__(self, port):
        self.ser = serial.Serial(port, 115200, timeout=0.05)
        self.write_lock = threading.Lock()
        self.flow = threading.Condition()
        self.inflight = collections.deque()  # lines sent and not yet answered
        self.listeners = []
        self.alive = True
        self.banner = threading.Event()
        self.status_cv = threading.Condition()
        self.status_seq = 0
        self.state, self.mpos, self.bf, self.pins = "", (0.0, 0.0), (0, 0), ""
        self.bf_max = None
        self.settings = {}
        self.alarm = None
        self.enabled = True
        self.homed = self.zeroed = False
        self.y0, self.pick_sign = 0.0, 1
        self.travel = 125.0
        self.speed = 1.0          # the SPEED slider, which scales every move
        self.poll_s = 0.05
        self.goal = None          # last commanded (X, Y) in GRBL machine coordinates
        self.free_at = 0.0        # when GRBL should finish what it was last sent
        threading.Thread(target=self._read, daemon=True).start()
        if not self.banner.wait(4):  # the Uno resets when the port opens
            self.realtime(b"\x18")
            if not self.banner.wait(2):
                raise RobotError("no GRBL banner. Is the Uno flashed with firmware/grbl?")
        threading.Thread(target=self._poll, daemon=True).start()
        self._gcode("$$")
        self.wait_status()

    def close(self):
        self.alive = False
        try:
            self.ser.close()
        except serial.SerialException:
            pass

    # ------------------------------------------------------------ plumbing
    def _read(self):
        buf = b""
        while self.alive:
            try:
                buf += self.ser.read(self.ser.in_waiting or 1)  # a fixed size waits for that many bytes on Windows
            except (serial.SerialException, TypeError, AttributeError):
                break
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                line = raw.decode(errors="replace").strip()
                if line:
                    try:
                        self._handle(line)
                    except Exception:  # noqa: BLE001  a garbled line must not stop the reader
                        pass

    def _handle(self, line):
        if line.startswith("<"):
            self._parse_status(line)
        elif line == "ok" or line.startswith("error:"):
            with self.flow:
                if self.inflight:
                    ln = self.inflight.popleft()
                    if line != "ok":
                        ln.error = line
                    ln.done.set()
                self.flow.notify_all()
        elif line.startswith("ALARM:"):
            self.alarm = line
            self.homed = self.zeroed = False
            self._flush("alarm")
        elif line.startswith("Grbl "):
            self._flush("reset")
            self.banner.set()
        elif line.startswith("$") and "=" in line:
            k, v = line[1:].split("=", 1)
            if k.isdigit():
                self.settings[int(k)] = float(v)
        for f in list(self.listeners):
            f(line)

    def _parse_status(self, line):
        fields = line.strip("<>").split("|")
        pins = ""
        for f in fields[1:]:
            if f.startswith("MPos:"):
                v = [float(a) for a in f[5:].split(",")]
                self.mpos = (v[0], v[1])
            elif f.startswith("Bf:"):
                self.bf = tuple(int(a) for a in f[3:].split(","))
            elif f.startswith("Pn:"):
                pins = f[3:]
        with self.status_cv:
            self.state, self.pins = fields[0], pins
            if self.state == "Idle" and not self.inflight and self.bf_max is None:
                self.bf_max = self.bf[0]
            self.status_seq += 1
            self.status_cv.notify_all()

    def _poll(self):
        while self.alive:
            try:
                self.realtime(b"?")
            except serial.SerialException:
                break
            time.sleep(self.poll_s)

    def _flush(self, why):
        with self.flow:
            while self.inflight:
                ln = self.inflight.popleft()
                ln.error = why
                ln.done.set()
            self.flow.notify_all()
        self.goal = None
        self.free_at = 0.0

    def realtime(self, b):
        with self.write_lock:
            self.ser.write(b)

    def send(self, line, timeout=10.0):
        """Queue a line once GRBL has room for it. Returns its _Line without waiting for the ok."""
        data = (line + "\n").encode()
        ln = _Line(len(data))
        with self.flow:
            if not self.flow.wait_for(lambda: sum(l.n for l in self.inflight) + ln.n <= RX_ROOM, timeout):
                raise RobotError("GRBL stopped answering")
            self.inflight.append(ln)
            with self.write_lock:
                self.ser.write(data)
        return ln

    def _gcode(self, line, timeout=5.0):
        ln = self.send(line)
        if not ln.done.wait(timeout):
            raise RobotError(f"no reply to {line}")
        if ln.error:
            raise RobotError(f"{line}: {ln.error}")

    def wait_status(self, timeout=2.0):
        """Wait for a status report newer than now."""
        with self.status_cv:
            seq = self.status_seq
            if not self.status_cv.wait_for(lambda: self.status_seq > seq, timeout):
                raise RobotError("no status from GRBL")

    def soft_reset(self):
        self.banner.clear()
        self.realtime(b"\x18")
        if not self.banner.wait(5):
            raise RobotError("GRBL did not restart")
        time.sleep(0.05)
        self.wait_status()

    # ------------------------------------------------------------ settings
    def set_limits(self, vx, ax, vphi, aphi):
        """Carriage mm/s and mm/s^2, pick deg/s and deg/s^2."""
        self.ensure({110: round(vx * 60, 1), 120: round(ax, 1),
                     111: round(vphi * MM_PER_DEG * 60, 1), 121: round(aphi * MM_PER_DEG, 1)})

    def set_signs(self, sa, sb, sp):
        """Motor A, motor B and pick direction, each 1 or -1. A + motor sign sets its GRBL invert bit."""
        self.ensure({3: (sa > 0) * 1 + (sb > 0) * 2})
        self.pick_sign = -1 if sp > 0 else 1  # GRBL's motor A is X + Y, and belt A is x - phi

    def ensure(self, wanted):
        """Write the GRBL settings that differ. EEPROM only changes when needed."""
        for k, v in wanted.items():
            k, v = int(k), float(v)
            if k not in self.settings or abs(self.settings[k] - v) > 1e-3:
                self._gcode(f"${k}={v:g}")
                self.settings[k] = v

    # ------------------------------------------------------------ pose
    @property
    def pulloff(self):
        return self.settings.get(27, 5.0)

    @property
    def pose(self):
        return self.mpos[0] + self.pulloff, (self.mpos[1] - self.y0) / (MM_PER_DEG * self.pick_sign)

    def to_machine(self, x, phi):
        return x - self.pulloff, self.y0 + phi * MM_PER_DEG * self.pick_sign

    @property
    def sw(self):
        return "X" in self.pins

    @property
    def pending(self):
        """Lines and planner blocks not yet run."""
        used = (self.bf_max - self.bf[0]) if self.bf_max else 0
        return len(self.inflight) + used

    def busy(self):
        return bool(self.inflight) or self.state not in ("Idle", "Alarm", "Sleep") or self.pending > 0

    # ------------------------------------------------------------ motion
    def _ready(self):
        if not self.enabled:
            raise RobotError("drivers are off. Press Hold")
        if self.alarm:
            raise RobotError(f"{self.alarm}. Press Hold")

    def scale(self, speed=1.0):
        return self.speed * speed * (1 if self.homed and self.zeroed else UNREF_SCALE)

    def clamp(self, x, phi):
        if self.homed:
            x = min(max(x, X_MARGIN), self.travel - X_MARGIN)
        if self.zeroed:
            phi = min(max(phi, -PHI_LIMIT), PHI_LIMIT)
        return x, phi

    def _fastest(self, dx, dy):
        """GRBL's top feed in mm/min for a move of (dx, dy), set by whichever axis runs out first."""
        L = (dx * dx + dy * dy) ** 0.5
        return min(self.settings[110] * L / dx if dx > 1e-4 else 1e9,
                   self.settings[111] * L / dy if dy > 1e-4 else 1e9)

    def move(self, x, phi, speed=1.0, wait=True, timeout=30):
        """Straight line to (x, phi) at the speed scale, as fast as each axis allows."""
        self._ready()
        X, Y = self.to_machine(*self.clamp(x, phi))
        X0, Y0 = self.goal or self.mpos
        dx, dy = abs(X - X0), abs(Y - Y0)
        if dx < 1e-4 and dy < 1e-4:
            return
        self.goal = (X, Y)
        self.send(f"G53 G1 X{X:.3f} Y{Y:.3f} F{max(self.scale(speed) * self._fastest(dx, dy), 1):.0f}")
        self.free_at = 0.0  # unknown. wait_idle finds out
        if wait:
            self.wait_idle(timeout)

    def stream(self, segs):
        """Queue (x, phi, seconds) segments as one blended path and return the time it should finish.
        GRBL starts it as soon as anything sent before has run."""
        self._ready()
        start = max(self.free_at, time.time())  # before sending, which blocks once GRBL's planner fills
        X0, Y0 = self.goal or self.mpos
        carry, total = 0.0, 0.0
        for x, phi, dt in segs:
            X, Y = self.to_machine(*self.clamp(x, phi))
            L = ((X - X0) ** 2 + (Y - Y0) ** 2) ** 0.5
            carry += dt
            if L < 0.005:  # under a step. Its time goes to the next segment
                continue
            self.goal = (X, Y)
            self.send(f"G53 G1 X{X:.3f} Y{Y:.3f} F{L / carry * 60:.0f}")
            X0, Y0 = X, Y
            total += carry
            carry = 0.0
        self.free_at = start + total
        return self.free_at

    def wait_idle(self, timeout=30):
        t0 = time.time()
        while time.time() - t0 < timeout:
            with self.flow:
                self.flow.wait_for(lambda: not self.inflight, max(0.0, timeout - (time.time() - t0)))
            self.wait_status()
            if self.alarm:
                raise RobotError(self.alarm)
            if not self.inflight and self.state == "Idle" and self.bf[0] == self.bf_max:
                self.free_at = 0.0
                return
        raise RobotError("move timed out")

    def stop(self):
        """Decelerate, then drop everything queued. Position is kept."""
        self.realtime(b"!")
        t0 = time.time()
        while time.time() - t0 < 2:
            self.wait_status()
            if self.state in ("Hold:0", "Idle", "Alarm", "Sleep"):
                break
        self.soft_reset()

    def estop(self):
        """Stop at once and turn the drivers off. Home and zero again after."""
        try:
            self.soft_reset()
            self._gcode("$SLP")
        finally:
            self.enabled = False
            self.homed = self.zeroed = False

    def enable(self, on):
        if not on:
            if self.busy():
                self.stop()
            self._gcode("$SLP")
            self.enabled = False
            self.homed = self.zeroed = False  # anything may move by hand now
            return
        woke = not self.enabled or self.state.startswith("Sleep")
        if woke or self.alarm:
            self.soft_reset()  # wakes from $SLP and clears an alarm
        if self.state == "Alarm":
            self._gcode("$X")
        self.alarm = None
        self.enabled = True
        self.goal = None
        self.wait_status()
        if woke:  # GRBL only turns the drivers back on with a move, so nudge the carriage and back
            X, Y = self.mpos
            self._gcode(f"G53 G1 X{X + 0.1:.3f} Y{Y:.3f} F300")
            self._gcode(f"G53 G1 X{X:.3f} Y{Y:.3f} F300")
            self.wait_idle(5)

    def home(self, timeout=90):
        self._ready()
        self.ensure({130: max(self.travel, 50) * 1.2})  # homing searches 1.5x this
        self._gcode("$H", timeout=timeout)
        self.alarm = None
        self.goal = None
        self.wait_status()
        self.homed = True

    def set_zero(self, phi=0.0):
        """Call the current pick angle phi."""
        self.wait_idle(5)
        self.y0 = self.mpos[1] - phi * MM_PER_DEG * self.pick_sign
        self.goal = None
        self.zeroed = True

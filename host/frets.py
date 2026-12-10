"""Fret carriages on the Mega. Each carriage rides one string and always presses it."""
import threading
import time

import serial

STEPS_MM = 200 * 8 / 75.0  # 1/8 step (MS1, MS2 low), 15T HTD5 pulley


class FretLink:
    def __init__(self, port):
        self.ser = serial.Serial(port, 115200, timeout=0.1, write_timeout=0.5)
        self.pos, self.homed, self.switches = [0] * 6, 0, 0
        self.lock = threading.Lock()  # the song and the window both send
        self.alive = True
        time.sleep(2)  # the Mega resets on connect
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        while self.alive:
            try:
                raw = self.ser.readline().decode(errors="ignore").strip()
            except Exception:  # noqa: BLE001
                time.sleep(0.1)
                continue
            s = raw.split()
            if len(s) == 9 and s[0] == "F":
                try:
                    self.pos = [int(v) for v in s[1:7]]
                    self.homed, self.switches = int(s[7]), int(s[8])
                except ValueError:
                    pass

    def send(self, *parts):
        with self.lock:
            self.ser.write((" ".join(str(p) for p in parts) + "\n").encode())

    def close(self):
        self.alive = False
        self.ser.close()


class FretMap:
    """cal["frets"] holds string -> carriage and the taught steps for each fret."""

    def __init__(self, cal, cfg):
        f = cal.setdefault("frets", {})
        cm = cfg.get("frets", {}).get("carriage") or {1: 0, 2: 1, 3: 2, 4: 3, 5: 4}
        f["carriage"] = {int(k): int(v) for k, v in cm.items()}  # config.yaml decides the wiring
        f.setdefault("taught", {})
        self.f = f

    def carriage(self, string):
        c = self.f["carriage"]
        return c.get(string, c.get(str(string)))

    def taught(self, string):
        t = self.f["taught"].get(string, self.f["taught"].get(str(string), {}))
        return {int(k): v for k, v in t.items()}

    def teach(self, string, fret, steps):
        self.f["taught"].setdefault(str(string), {})[str(fret)] = int(steps)

    def unteach(self, string, fret):
        t = self.f["taught"].get(str(string), self.f["taught"].get(string, {}))
        return t.pop(str(fret), t.pop(fret, None)) is not None

    def steps(self, string, fret):
        """Where the carriage goes for a taught fret. None for any fret that isn't taught."""
        return self.taught(string).get(fret)

    def fret_at(self, string, steps):
        """The taught fret nearest this position, None if none are taught."""
        t = self.taught(string)
        return min(t, key=lambda n: abs(t[n] - steps)) if t else None

#!/usr/bin/env python3
"""Virtual Xbox 360 gamepad through /dev/uinput (no root needed when Steam's udev rules are installed).

Games under Proton see it like a real controller, regardless of window focus. Used by vrbench.py for
--pad steps; can also be driven by hand:

    python3 pad.py A down down A            # press buttons in sequence
    python3 pad.py hold:RT:5 hold:LX=0.3:2  # hold right trigger 5 s, then steer slightly right for 2 s
"""
import fcntl, os, struct, sys, time

EV_SYN, EV_KEY, EV_ABS = 0, 1, 3
BUTTONS = {"A": 0x130, "B": 0x131, "X": 0x133, "Y": 0x134, "LB": 0x136, "RB": 0x137,
           "BACK": 0x13a, "START": 0x13b, "GUIDE": 0x13c, "LS": 0x13d, "RS": 0x13e}
# axes: sticks -32768..32767, triggers 0..255, d-pad hat -1..1
AXES = {"LX": (0x00, -32768, 32767), "LY": (0x01, -32768, 32767), "RX": (0x03, -32768, 32767),
        "RY": (0x04, -32768, 32767), "LT": (0x02, 0, 255), "RT": (0x05, 0, 255),
        "HATX": (0x10, -1, 1), "HATY": (0x11, -1, 1)}
DPAD = {"up": ("HATY", -1), "down": ("HATY", 1), "left": ("HATX", -1), "right": ("HATX", 1)}

_IOW = lambda nr, size: (1 << 30) | (size << 16) | (ord("U") << 8) | nr
UI_SET_EVBIT, UI_SET_KEYBIT, UI_SET_ABSBIT = _IOW(100, 4), _IOW(101, 4), _IOW(103, 4)
UI_DEV_SETUP, UI_ABS_SETUP = _IOW(3, 92), _IOW(4, 28)
UI_DEV_CREATE, UI_DEV_DESTROY = (ord("U") << 8) | 1, (ord("U") << 8) | 2


class Pad:
    def __init__(self, name=b"Microsoft X-Box 360 pad"):
        self.fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_KEY)
        fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_ABS)
        for code in BUTTONS.values():
            fcntl.ioctl(self.fd, UI_SET_KEYBIT, code)
        for code, lo, hi in AXES.values():
            fcntl.ioctl(self.fd, UI_SET_ABSBIT, code)
            flat = 128 if hi > 255 else 0
            fcntl.ioctl(self.fd, UI_ABS_SETUP, struct.pack("HHiiiiii", code, 0, 0, lo, hi, 16 if flat else 0, flat, 0))
        # bus USB, vendor/product of a wired Xbox 360 controller, so games pick their Xbox mapping
        fcntl.ioctl(self.fd, UI_DEV_SETUP, struct.pack("HHHH80sI", 0x03, 0x045E, 0x028E, 0x0114, name, 0))
        fcntl.ioctl(self.fd, UI_DEV_CREATE)
        time.sleep(2.0)        # let udev / the game notice the new device

    def _ev(self, typ, code, value):
        os.write(self.fd, struct.pack("llHHi", 0, 0, typ, code, value))

    def _sync(self):
        self._ev(EV_SYN, 0, 0)

    def button(self, name, down):
        self._ev(EV_KEY, BUTTONS[name], 1 if down else 0); self._sync()

    def axis(self, name, v):
        """v in -1..1 for sticks/hat, 0..1 for triggers."""
        code, lo, hi = AXES[name]
        raw = round(v * hi) if lo < 0 else round(v * hi)
        self._ev(EV_ABS, code, max(lo, min(hi, raw))); self._sync()

    def tap(self, name, secs=0.12):
        if name.lower() in DPAD:
            ax, v = DPAD[name.lower()]
            self.axis(ax, v); time.sleep(secs); self.axis(ax, 0)
        else:
            self.button(name, True); time.sleep(secs); self.button(name, False)

    def do(self, step):
        """'A' / 'down' = tap; 'hold:RT:5' = hold for 5 s; 'hold:LX=0.3:2' = axis value for 2 s;
        'set:RT=1' = set and leave; 'wait:2' = sleep."""
        p = step.split(":")
        if p[0] == "wait":
            time.sleep(float(p[1]))
        elif p[0] in ("hold", "set"):
            target, _, val = p[1].partition("=")
            v = float(val) if val else 1.0
            if target in BUTTONS:
                self.button(target, v > 0.5)
            else:
                self.axis(target, v)
            if p[0] == "hold":
                time.sleep(float(p[2]) if len(p) > 2 else 0.5)
                self.button(target, False) if target in BUTTONS else self.axis(target, 0)
        else:
            self.tap(p[0])

    def close(self):
        try:
            fcntl.ioctl(self.fd, UI_DEV_DESTROY)
        finally:
            os.close(self.fd)


if __name__ == "__main__":
    pad = Pad()
    try:
        for s in sys.argv[1:]:
            pad.do(s); time.sleep(0.4)
    finally:
        pad.close()

#!/usr/bin/env python3
"""Minimal client for Assetto Corsa Competizione's broadcasting interface (UDP, protocol v4).

Lets a benchmark watch the race from inside an AI car during a live session, without driving.
Enable it in Documents/Assetto Corsa Competizione/Config/broadcasting.json (UTF-16LE):
    {"updListenerPort": 9000, "connectionPassword": "bench", "commandPassword": "bench"}

    python3 accbroadcast.py info                 # camera sets, cars, focus, speeds
    python3 accbroadcast.py follow --seconds 600 # keep the view onboard a moving AI car
"""
import argparse, socket, struct, sys, time

PROTOCOL = 4
# outbound
REGISTER, UNREGISTER, REQ_ENTRY_LIST, REQ_TRACK_DATA, CHANGE_FOCUS = 1, 9, 10, 11, 50
# inbound
REG_RESULT, RT_UPDATE, RT_CAR_UPDATE, ENTRY_LIST, TRACK_DATA, ENTRY_LIST_CAR, EVENT = 1, 2, 3, 4, 5, 6, 7


def _s(text):
    b = text.encode()
    return struct.pack("<H", len(b)) + b


class Reader:
    def __init__(self, data):
        self.d, self.o = data, 0

    def _u(self, fmt):
        v = struct.unpack_from("<" + fmt, self.d, self.o)[0]
        self.o += struct.calcsize(fmt)
        return v

    def u8(self): return self._u("B")
    def i8(self): return self._u("b")
    def u16(self): return self._u("H")
    def i32(self): return self._u("i")
    def f32(self): return self._u("f")

    def str(self):
        n = self.u16(); v = self.d[self.o:self.o + n].decode(errors="replace"); self.o += n
        return v


class ACCBroadcast:
    def __init__(self, host="127.0.0.1", port=9000, password="bench", command_password="bench",
                 interval_ms=250, name="linux-vr-bench"):
        self.addr = (host, port)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.settimeout(0.5)
        self.conn = None
        self.cars = {}            # carIndex -> latest realtime car update dict
        self.entry = []           # car indexes from the entry list
        self.camera_sets = {}     # set -> [cameras]
        self.state = {}           # latest realtime (session) update
        self.track = None
        self._reg = (password, interval_ms, command_password, name)

    def send(self, data):
        self.sock.sendto(data, self.addr)

    def connect(self, timeout=30):
        pw, iv, cpw, name = self._reg
        end = time.time() + timeout
        while time.time() < end:
            self.send(bytes([REGISTER, PROTOCOL]) + _s(name) + _s(pw) + struct.pack("<i", iv) + _s(cpw))
            t = time.time() + 2
            while time.time() < t:
                self.poll(0.5)
                if self.conn is not None:
                    self.send(struct.pack("<Bi", REQ_ENTRY_LIST, self.conn))
                    self.send(struct.pack("<Bi", REQ_TRACK_DATA, self.conn))
                    return True
        return False

    def close(self):
        if self.conn is not None:
            try:
                self.send(struct.pack("<Bi", UNREGISTER, self.conn))
            except OSError:
                pass
        self.sock.close()

    def focus(self, car=None, camera_set=None, camera=None):
        msg = struct.pack("<Bi", CHANGE_FOCUS, self.conn)
        msg += struct.pack("<BH", 1, car) if car is not None else b"\x00"
        msg += (b"\x01" + _s(camera_set) + _s(camera)) if camera_set else b"\x00"
        self.send(msg)

    def poll(self, seconds=0.5):
        end = time.time() + seconds
        while True:
            try:
                data, _ = self.sock.recvfrom(65536)
            except socket.timeout:
                data = None
            except ConnectionRefusedError:      # game not listening (yet)
                time.sleep(0.2); data = None
            if data:
                try:
                    self._handle(data)
                except (struct.error, IndexError):
                    pass
            if time.time() >= end:
                return

    def _handle(self, data):
        r = Reader(data); t = r.u8()
        if t == REG_RESULT:
            cid, ok = r.i32(), r.u8(); r.u8(); err = r.str()
            if ok:
                self.conn = cid
            else:
                raise SystemExit("ACC refused registration: " + err)
        elif t == RT_UPDATE:
            s = {"event": r.u16(), "session": r.u16(), "type": r.u8(), "phase": r.u8(),
                 "time": r.f32(), "end": r.f32(), "focus": r.i32(), "cam_set": r.str(), "cam": r.str(),
                 "hud": r.str(), "replay": r.u8()}
            self.state = s
        elif t == RT_CAR_UPDATE:
            c = {"idx": r.u16(), "driver": r.u16(), "drivers": r.u8(), "gear": r.i8() - 1,
                 "x": r.f32(), "y": r.f32(), "yaw": r.f32(), "loc": r.u8(), "kmh": r.u16(),
                 "pos": r.u16(), "cup": r.u16(), "trackpos": r.u16(), "spline": r.f32(), "laps": r.u16()}
            c["t"] = time.time()
            self.cars[c["idx"]] = c
        elif t == ENTRY_LIST:
            r.i32(); self.entry = [r.u16() for _ in range(r.u16())]
        elif t == TRACK_DATA:
            r.i32(); self.track = r.str(); r.i32(); r.i32()
            sets = {}
            for _ in range(r.u8()):
                name = r.str(); sets[name] = [r.str() for _ in range(r.u8())]
            self.camera_sets = sets


# Drivable/Cockpit on an AI car = the driver's seat view; Onboard0-3 are rig cameras (behind/beside the driver)
ONBOARD_PREFS = [("Drivable", "Cockpit"), ("Drivable", "Helmet"), ("Onboard", "Onboard2")]
LOC = {0: "none", 1: "track", 2: "pitlane", 3: "pit entry", 4: "pit exit"}


def onboard_camera(sets):
    for s, c in ONBOARD_PREFS:
        if s in sets and sets[s]:
            return s, c if c in sets[s] else sets[s][0]
    return None, None


def pick_car(b, avoid=None):
    """A car on track and at speed, preferring the middle of the field (traffic in view)."""
    live = [c for c in b.cars.values() if time.time() - c["t"] < 3 and c["loc"] == 1 and c["kmh"] > 40
            and c["idx"] != avoid]
    moving_needed = max(1, len([c for c in b.cars.values() if c["loc"] == 1]) // 2)
    if len(live) < moving_needed:        # race start: wait for the field to get going
        return None
    live.sort(key=lambda c: c["pos"])
    return live[len(live) // 2]["idx"]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["info", "focus", "follow"])
    ap.add_argument("--port", type=int, default=9000)
    ap.add_argument("--password", default="bench")
    ap.add_argument("--car", type=int)
    ap.add_argument("--set"); ap.add_argument("--cam")
    ap.add_argument("--seconds", type=float, default=600)
    ap.add_argument("--connect-timeout", type=float, default=30)
    a = ap.parse_args()

    b = ACCBroadcast(port=a.port, password=a.password, command_password=a.password)
    if not b.connect(a.connect_timeout):
        sys.exit("no answer from ACC broadcasting on UDP %d (is updListenerPort set and a session loaded?)" % a.port)
    try:
        b.poll(2)
        if a.cmd == "info":
            print("track:", b.track); print("camera sets:", b.camera_sets); print("session:", b.state)
            for c in sorted(b.cars.values(), key=lambda c: c["pos"]):
                print("  car %3d  P%-2d %-9s %3d km/h gear %d lap %d" % (c["idx"], c["pos"], LOC.get(c["loc"], c["loc"]),
                                                                        c["kmh"], c["gear"], c["laps"]))
        elif a.cmd == "focus":
            b.focus(a.car, a.set, a.cam); b.poll(1.5); print(b.state)
        else:
            cam_set, cam = (a.set, a.cam) if a.set else onboard_camera(b.camera_sets)
            print("onboard camera:", cam_set, cam, flush=True)
            end, cur, last_ok = time.time() + a.seconds, None, time.time()
            while time.time() < end:
                c = b.cars.get(cur)
                if c and c["loc"] == 1 and c["kmh"] > 40:
                    last_ok = time.time()
                if cur is None or time.time() - last_ok > 4 or b.state.get("focus") != cur \
                        or (cam_set and b.state.get("cam_set") != cam_set):
                    nxt = pick_car(b, avoid=cur if cur is not None and time.time() - last_ok > 4 else None)
                    if nxt is not None:
                        if nxt != cur:
                            print("%5.0fs following car %d (P%d)" % (a.seconds - (end - time.time()), nxt,
                                                                    b.cars[nxt]["pos"]), flush=True)
                        cur, last_ok = nxt, time.time()
                        b.focus(cur, cam_set, cam)
                b.poll(1.0)
    finally:
        b.close()


if __name__ == "__main__":
    main()

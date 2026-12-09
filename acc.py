"""Assetto Corsa Competizione support for vrbench.py.

ACC can't be told to load a race from the command line, and its menus and driving don't use VR
controllers, so a run goes like this:
  * settings are written into ACC's own config files (restored afterwards): graphics, a Quick Race
    with AI opponents, gamepad controls, and the broadcasting interface (UDP, localhost only);
  * a virtual Xbox pad (pad.py, /dev/uinput) clicks Single Player -> Start Session -> Start Race;
  * the broadcasting interface (accbroadcast.py) confirms the race is running and keeps the view in the
    cockpit of a moving AI car, so the measurement is "in a race, inside a car, in traffic".
"""
import glob, json, os, threading, time
from pathlib import Path

import accbroadcast
import pad as padmod

CONFIG_REL = "pfx/drive_c/users/steamuser/Documents/Assetto Corsa Competizione/Config"
ENGINE_REL = "pfx/drive_c/users/steamuser/AppData/Local/AC2/Saved/Config/WindowsNoEditor"
BACKUP_DIRS = (CONFIG_REL, ENGINE_REL)
PORT, PASSWORD = 9000, "bench"
PD_MAX = 2.0
# ACC's menu/HUD layer: the only swapchain the layer proxies (at 1.02x, no visible change) so the
# driver can see the menus; snapshots stop once the race is running, before the measurement
WATCH_SIZES = "1920x1080"

# quality levels are Unreal scalability levels: 0 low, 1 medium, 2 high, 3 epic
_Q = ("viewDistanceQuality", "antiAliasingQuality", "shadowQuality", "postProcessQuality", "textureQuality",
      "effectsQuality", "foliageQuality")
TWEAKS = {
    "epic":    {k: 3 for k in _Q},
    "high":    {k: 2 for k in _Q},
    "mid":     {k: 1 for k in _Q},
    "low":     {k: 0 for k in _Q},
    # the expensive extras on top of the preset levels
    "lean":    {"mirrorQualityLevel": 0, "volumetricFog": 0, "bloomQuality": 1, "materialsQuality": 1,
                "shadowDistanceQuality": 0, "foliageLodQuality": 0, "cameraDirtLevel": 0, "contactShadows": False},
    "nomirror": {"mirrorQualityLevel": 0},
    "shadowlow": {"shadowQuality": 1, "shadowDistanceQuality": 0},
    "texhigh": {"textureQuality": 3},          # textures cost memory, not much frame time
    "cars12":  {"maxCarsVisible": 12, "carLODSet": 40},
    "cars6":   {"maxCarsVisible": 6, "carLODSet": 20},
    # ACC's own upscaling: the 3D scene renders at resolutionQuality % and is upscaled before the UI is drawn
    "res50":   {"resolutionQuality": 50, "temporalUpsampling": True},
    "res60":   {"resolutionQuality": 60, "temporalUpsampling": True},
    "res70":   {"resolutionQuality": 70, "temporalUpsampling": True},
    "fsrperf": {"aMDFSREnable": True, "aMDFSRQuality": 3},      # FSR 1 "performance" (50% per axis)
    "fsrbal":  {"aMDFSREnable": True, "aMDFSRQuality": 2},      # "balanced" (59%)
    "fsrqual": {"aMDFSREnable": True, "aMDFSRQuality": 1},      # "quality" (67%)
    # Unreal Engine settings ACC's menus don't expose, written to Engine.ini [SystemSettings]
    "ue":      {"_ini": ("r.SSR.Quality=0\nr.AmbientOcclusionLevels=0\nr.DepthOfFieldQuality=0\n"
                         "r.LensFlareQuality=0\nr.SceneColorFringeQuality=0\nr.MotionBlurQuality=0\n"
                         "r.RefractionQuality=0\nr.SSS.Scale=0\nr.DetailMode=0\nr.MaterialQualityLevel=0\n"
                         "r.Shadow.MaxResolution=512\nr.Shadow.CSM.MaxCascades=1\nr.Shadow.DistanceScale=0.6\n"
                         "r.VolumetricFog=0\nr.LightShaftQuality=0\nr.BloomQuality=1\nr.Tonemapper.Quality=1\n"
                         "foliage.DensityScale=0.3\ngrass.DensityScale=0.3\n")},
    "fxaa":    {"isAATemporal": False, "_ini": "r.DefaultFeature.AntiAliasing=1\nr.PostProcessAAQuality=2\n"},
    # AI opponents (CPU: physics + AI for every car)
    "ai4":     {"_opponents": 4},
    "ai8":     {"_opponents": 8},
    "ai12":    {"_opponents": 12},
    "ai24":    {"_opponents": 24},
}


def _read(p):
    raw = p.read_bytes()
    if len(raw) > 1 and raw[1:2] == b"\0":
        return raw, "utf-16-le", json.loads(raw.decode("utf-16-le"))
    return raw, "utf-8-sig", json.loads(raw.decode("utf-8-sig"))


def _write(p, raw, enc, d):
    text = json.dumps(d, indent="\t")
    if enc == "utf-16-le":
        p.write_bytes(text.encode("utf-16-le"))
    else:
        p.write_bytes((b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b"") + text.encode())


def prepare(prefix, pixel_density, tweaks, opponents=16, track=None):
    """Writes the run's settings; returns {path: original bytes} for restoring."""
    cfg = Path(prefix) / CONFIG_REL
    files = {n: cfg / n for n in ("menuSettings.json", "broadcasting.json", "controls.json")}
    for n, f in files.items():
        if not f.exists():
            raise SystemExit(f"{f} is missing: start ACC once from Steam (and accept its first-run screens).")
    originals = {f: f.read_bytes() for f in files.values()}
    engine = Path(prefix) / ENGINE_REL / "Engine.ini"

    raw, enc, m = _read(files["menuSettings.json"])
    if not m.get("isPrivacyPolicyAccepted"):
        raise SystemExit("ACC's privacy policy hasn't been accepted yet: start ACC once from Steam first.")
    # ACC clamps pixelDensity to 2.0 (2x the runtime's recommended size per axis)
    gfx = {"pixelDensity": round(min(PD_MAX, pixel_density), 3), "resolutionQuality": 100}
    ini = ""
    for t in tweaks:
        for k, v in TWEAKS[t].items():
            if k == "_ini":
                ini += v
            elif k == "_opponents":
                opponents = v
            else:
                gfx[k] = v
    m["graphicOptions"]["gfxPreset"] = 4                     # "custom": use customGraphicOptions
    for k, v in gfx.items():
        m["customGraphicOptions"][k] = v
        if k in m["graphicOptions"]:
            m["graphicOptions"][k] = v
    m["skipIntroSequence"] = True
    season = m["singlePlayerSeason"]
    m["seasonGameMode"][season] = "QuickRace"
    q = m["seasonRaceEventData"][season]["raceEventData"]["QuickRace"]
    q.update(practiceLength=0, qualifyLength=0, raceLength=1800, opponentCount=opponents,
             positionOnGrid=opponents + 1, timeMultiplier=1)
    # the grid size ACC actually uses is the global one (the per-mode opponentCount is ignored)
    m["globalOpponentCount"] = opponents
    m["globalPositionOnGrid"] = opponents + 1
    if track:
        q["trackName"] = track
    _write(files["menuSettings.json"], raw, enc, m)

    raw, enc, b = _read(files["broadcasting.json"])
    b.update(updListenerPort=PORT, connectionPassword=PASSWORD, commandPassword=PASSWORD)
    _write(files["broadcasting.json"], raw, enc, b)

    raw, enc, c = _read(files["controls.json"])
    c["carControllerMode"] = 1                               # gamepad (0 wheel, 2 keyboard)
    _write(files["controls.json"], raw, enc, c)

    if ini:
        engine.parent.mkdir(parents=True, exist_ok=True)
        originals[engine] = engine.read_bytes() if engine.exists() else b""
        old = originals[engine].decode(errors="replace")
        engine.write_text(old.rstrip("\n") + "\n\n[SystemSettings]\n" + ini)
        gfx["Engine.ini"] = f"{ini.count(chr(10))} cvars"
    return originals, gfx, opponents


def _menu_image(csv):
    """Newest snapshot of the menu layer (highest layer index of the newest frame), as a PIL image;
    deletes older snapshots."""
    from PIL import Image
    files = glob.glob(f"{csv}.f*-*.ppm")
    if not files:
        return None
    key = lambda f: (int(f.rsplit(".f", 1)[1].split("-")[0]), int(f.rsplit("-", 1)[1].split(".")[0]))
    files.sort(key=key)
    newest = files[-1]
    for f in files[:-1]:
        if key(f)[0] < key(newest)[0]:
            try:
                os.unlink(f)
            except OSError:
                pass
    try:
        im = Image.open(newest); im.load()
        return im.convert("RGB")
    except Exception:
        return None


def _frac(im, box, test):
    w, h = im.size
    x0, y0, x1, y1 = int(box[0] * w), int(box[1] * h), int(box[2] * w), int(box[3] * h)
    px = im.crop((x0, y0, x1, y1)).resize((64, 16)).getdata()
    return sum(1 for c in px if test(c)) / len(px)


def menu_up(im):
    """ACC's logo (red 'COMPETIZIONE') top-left, and not the colour-bar loading card."""
    red = _frac(im, (0.0, 0.0, 0.45, 0.25), lambda c: c[0] > 150 and c[1] < 70 and c[2] < 70)
    bars = _frac(im, (0.0, 0.0, 1.0, 0.6), lambda c: max(c) - min(c) > 150)
    return red > 0.01 and bars < 0.3


def start_session_focused(im):
    """Single Player page with the wide START SESSION bar highlighted (red)."""
    return _frac(im, (0.06, 0.85, 0.94, 0.89), lambda c: c[0] > 130 and c[1] < 60 and c[2] < 60) > 0.6


# main-menu tiles (fractions of the menu layer) and the press that moves the focus toward SINGLE PLAYER
TILES = {"championship": ((0.12, 0.25, 0.48, 0.66), "right"), "career": ((0.51, 0.25, 0.68, 0.50), "down"),
         "events": ((0.70, 0.25, 0.87, 0.50), "left"), "single": ((0.51, 0.58, 0.68, 0.67), "A"),
         "multi": ((0.70, 0.58, 0.87, 0.67), "left"), "driver": ((0.12, 0.72, 0.29, 0.84), "up"),
         "saved": ((0.31, 0.72, 0.48, 0.84), "up"), "gallery": ((0.51, 0.72, 0.68, 0.84), "up"),
         "options": ((0.70, 0.72, 0.87, 0.84), "up")}


def focused_tile(im):
    """The highlighted main-menu tile (it fades to near-white), or None (no focus shown / mid-redraw)."""
    if _frac(im, (0.0, 0.3, 1.0, 0.9), lambda c: max(c) < 8) > 0.5:     # half-drawn snapshot
        return "?"
    white = {n: _frac(im, box, lambda c: min(c) > 150) for n, (box, _) in TILES.items()}
    best = max(white, key=white.get)
    return best if white[best] > 0.3 else None


class Driver(threading.Thread):
    """Menus -> race -> follow an AI car's cockpit. Sets .ready (monotonic time) once racing."""

    # the main menu is up ~96 s after the first VR frame (the time from launch to that frame varies)
    MENU_AFTER_FIRST_FRAME = 115

    def __init__(self, launched, log=print):
        super().__init__(daemon=True)
        self.launched, self.log = launched, log
        self.ready = None
        self.t_first = None        # set by the caller: time.time() of the first VR frame
        self.csv = None            # set by the caller: the frame log (menu snapshots are next to it)
        self.keep_watching = False # keep snapshots going during the race (vrbench --watch)
        self.error = None
        self.stop = threading.Event()
        self.following = None

    def _sleep(self, s):
        return self.stop.wait(s)

    def _press(self, p, step, gap=2.0):
        # buttons held 0.3 s; directions tapped 0.15 s (holding longer triggers the menu's key repeat)
        p.do("hold:A:0.3") if step == "A" else p.do("hold:B:0.3") if step == "B" else p.tap(step, 0.15)
        return not self._sleep(gap)

    def _navigate(self, p):
        """Main menu -> Single Player -> START SESSION, checking the menu snapshots."""
        seen = None
        if self.csv:
            t = time.time()
            while time.time() - t < 240:            # wait for the main menu
                im = _menu_image(self.csv)
                if im is not None and menu_up(im):
                    seen = time.time(); break
                if self._sleep(2):
                    return False
            if seen is None:
                self.error = "never saw ACC's main menu"; return False
            if self._sleep(6):                       # let it finish animating in
                return False
        else:                                        # no snapshots: fixed timing
            if self._sleep(max(0, self.t_first + self.MENU_AFTER_FIRST_FRAME - time.time())):
                return False
        if not self.csv:                             # blind: worked from a fresh main menu most of the time
            for step in ("right", "down", "A", "down", "down", "down", "A"):
                if not self._press(p, step, 2.5):
                    return False
            return True
        def look():
            for _ in range(4):
                if self._sleep(1.2):
                    return None
                im = _menu_image(self.csv)
                if im is not None:
                    t = focused_tile(im)
                    if t != "?":
                        return im, t
            return None, None
        for attempt in range(4):
            # 1. walk the main-menu focus to SINGLE PLAYER (checking after every press), open it
            for i in range(14):
                if not self._sleep(1.0):           # let the highlight animation settle
                    im, tile = look()
                else:
                    return False
                if tile is None:                   # maybe mid-fade: look once more
                    im, tile = look()
                self._trace(im, f"main menu: focus {tile}")
                if tile == "single":
                    break
                move = TILES[tile][1] if tile else "right"     # no focus shown: any press reveals it
                self._trace(None, f"  press {move}")
                if not self._press(p, move, 0.3):
                    return False
            else:
                self.error = "couldn't get to SINGLE PLAYER in ACC's main menu"; return False
            if not self._press(p, "A", 3):
                return False
            # 3. Game Mode -> Realism -> START SESSION (the first press may only reveal the focus)
            for i in range(5):
                if not self._press(p, "down", 1.5):
                    return False
                im = _menu_image(self.csv)
                if im is not None and start_session_focused(im):
                    return self._press(p, "A")
            self.log(f"ACC: menu attempt {attempt + 1} missed; backing out and retrying")
            if not self._press(p, "B", 3):
                return False
        self.error = "couldn't reach START SESSION in the menus"
        return False

    def _trace(self, im, msg):
        """Navigation trace next to the frame log (<log>.nav/), kept for diagnosing menu trouble."""
        if not self.csv:
            return
        d = Path(f"{self.csv}.nav"); d.mkdir(exist_ok=True)
        n = len(list(d.glob("*.jpg")))
        with open(d / "trace.txt", "a") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {msg}" + (f"  [{n:03d}.jpg]" if im is not None else "") + "\n")
        if im is not None:
            im.resize((480, 270)).save(d / f"{n:03d}.jpg")

    def run(self):
        try:
            self._run()
        except Exception as e:      # reported by the caller
            self.error = f"{type(e).__name__}: {e}"

    def _run(self):
        p = padmod.Pad()
        try:
            while self.t_first is None:
                if self._sleep(1):
                    return
            if not self._navigate(p):
                return
            self.log("ACC: starting the session (track loading)...")
            b = accbroadcast.ACCBroadcast(port=PORT, password=PASSWORD, command_password=PASSWORD)
            try:
                if not b.connect(timeout=120):
                    self.error = "the race session never loaded (menu navigation missed a step?)"
                    return
                # pit screen: START RACE; repeat until the session is running
                t = time.time()
                while (b.state.get("phase", 0) < 5) and time.time() - t < 90:
                    p.do("hold:A:0.3")
                    b.poll(6)
                if b.state.get("phase", 0) < 5:
                    self.error = f"the race didn't start (session phase {b.state.get('phase')})"
                    return
                self.log("ACC: race started; waiting for the field to get going...")
                cam_set, cam = accbroadcast.onboard_camera(b.camera_sets)
                cur, last_ok = None, time.time()
                while not self.stop.is_set():
                    c = b.cars.get(cur)
                    if c and c["loc"] == 1 and c["kmh"] > 40:
                        last_ok = time.time()
                    if cur is None or time.time() - last_ok > 4 or b.state.get("focus") != cur \
                            or b.state.get("cam_set") != cam_set:
                        stuck = cur is not None and time.time() - last_ok > 4
                        nxt = accbroadcast.pick_car(b, avoid=cur if stuck else None)
                        if nxt is not None:
                            if nxt != cur:
                                self.log(f"ACC: watching from the cockpit of car {nxt} (P{b.cars[nxt]['pos']} of {len(b.cars)})")
                            cur, last_ok = nxt, time.time()
                            self.following = cur
                            b.focus(cur, cam_set, cam)
                            if self.ready is None:
                                self.ready = time.monotonic()
                                if self.csv and not self.keep_watching:
                                    Path(f"{self.csv}.nowatch").touch()
                                elif self.csv:                  # watching: eye snapshots may go full size now
                                    Path(f"{self.csv}.full").touch()
                    b.poll(1.0)
            finally:
                b.close()
        finally:
            p.close()

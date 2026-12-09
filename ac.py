"""Assetto Corsa (original, 2014) support for vrbench.py.

AC's simulator (acs.exe) reads the session to load from Documents/Assetto Corsa/cfg/race.ini, so no menus
are involved. A run uses AC's own benchmark ([BENCHMARK] ACTIVE=1 in race.ini): a replay of a race,
the same every time, shown from the cockpit of a car in traffic. Settings go into the user cfg files
(video.ini, race.ini, ...), restored afterwards.
"""
import configparser, io, json, threading, time, urllib.request
from pathlib import Path

CFG_REL = "pfx/drive_c/users/steamuser/Documents/Assetto Corsa/cfg"
GAME_REL = "../../common/assettocorsa"     # from steamapps/compatdata/244210
BACKUP_DIRS = (CFG_REL, CFG_REL + "/extension", GAME_REL)
PD_MAX = 10.0
WATCH_SIZES = "0x0"          # nothing needs watching to drive AC; --watch proxies every layer
LOAD_SECONDS = 25            # after the first VR frame: loading the track and the replay

TWEAKS = {
    # video.ini, as "SECTION/KEY": value
    "low":     {"VIDEO/SHADOW_MAP_SIZE": 1024, "VIDEO/AASAMPLES": 1, "VIDEO/ANISOTROPIC": 4,
                "ASSETTOCORSA/WORLD_DETAIL": 2, "CUBEMAP/SIZE": 256, "CUBEMAP/FACES_PER_FRAME": 1,
                "CUBEMAP/FARPLANE": 300, "MIRROR/SIZE": 256, "MIRROR/HQ": 0, "EFFECTS/SMOKE": 1,
                "POST_PROCESS/QUALITY": 1, "POST_PROCESS/GLARE": 1, "POST_PROCESS/DOF": 0,
                "POST_PROCESS/HEAT_SHIMMER": 0, "POST_PROCESS/RAYS_OF_GOD": 0},
    "nopost":  {"POST_PROCESS/ENABLED": 0},
    "msaa2":   {"VIDEO/AASAMPLES": 2},
    "msaa4":   {"VIDEO/AASAMPLES": 4},
    "noaa":    {"VIDEO/AASAMPLES": 1},
    "shadow512": {"VIDEO/SHADOW_MAP_SIZE": 512},
    "shadow2k": {"VIDEO/SHADOW_MAP_SIZE": 2048},
    "nomirror": {"MIRROR/SIZE": 0},
    "staticrefl": {"CUBEMAP/FACES_PER_FRAME": 0, "CUBEMAP/SIZE": 0},
    "world5":  {"ASSETTOCORSA/WORLD_DETAIL": 5},
    "world0":  {"ASSETTOCORSA/WORLD_DETAIL": 0},
    "nosmoke": {"EFFECTS/SMOKE": 0},
    "flat":    {"CAMERA/MODE": "DEFAULT"},        # debugging only: run on the desktop, not in VR
    "mirror":  {"VIDEO/WIDTH": 1280, "VIDEO/HEIGHT": 720},   # + openvr.ini: show the headset view in a desktop window (a copy per frame)
    "srp":     {},     # race.ini, not video.ini: join a local AssettoServer (Shutoko + AI traffic), see below
}

# CSP (Custom Shaders Patch) options, as "file.ini": {"SECTION/KEY": value}. They go into the user's
# Documents/Assetto Corsa/cfg/extension/<file>.ini, which CSP reads over its defaults in extension/config.
CSP_TWEAKS = {
    "csplite": {   # the per-pixel screen-space effects that cost the most in VR
        "extra_fx.ini": {"TAA/ENABLED": 0, "SSLR/ENABLED": 0},
        "reflections_fx.ini": {"LOCAL_CUBEMAPS_CARS2/ENABLED": 0, "LOCAL_CUBEMAPS_TRACKS2/ENABLED": 0,
                               "REFRACTING_HEADLIGHTS2/ENABLED": 0},
        "vr_tweaks.ini": {"SINGLE_PASS_STEREO_REAL/USE_SINGLE_POSTPROCESSING_PASS": 1},
    },
    "nograss": {"grass_fx.ini": {"BASIC/ENABLED": 0}},
    "noparticles": {"particles_fx.ini": {"BASIC/ENABLED": 0}},
    "noweatherfx": {"weather_fx.ini": {"BASIC/ENABLED": 0}},
    "nosmartshadows": {"smart_shadows.ini": {"BASIC/ENABLED": 0}},
    "shortlod": {   # fewer and simpler objects per frame: the draw calls that keep the CPU busy on big tracks
        "graphics_adjustments.ini": {"LODS/TRACK_DISTANCE_MULT": 0.4, "LODS/CARS_DISTANCE_MULT": 0.5,
                                     "LODS/FORCE_LOD_B": 1, "LODS/DRIVER_LR_FIX": 1,
                                     "VR_CLIP_PLANES/FAR_PLANE": 1500},
    },
    "shortlod2": {  # shortlod, harder: list it after shortlod
        "graphics_adjustments.ini": {"LODS/TRACK_DISTANCE_MULT": 0.25, "LODS/CARS_DISTANCE_MULT": 0.3,
                                     "LODS/FORCE_LOD_B": 1, "LODS/DRIVER_LR_FIX": 1,
                                     "VR_CLIP_PLANES/FAR_PLANE": 800},
    },
    "fewcars": {    # fewer full-detail traffic cars per frame (LOD A, simplified A, simpler, LOD D)
        "graphics_adjustments.ini": {"VISIBLE_CARS/MAIN": "1, 2, 4, 30", "VISIBLE_CARS/GBUFFER": "1, 2, 4, 6",
                                     "VISIBLE_CARS/SHADOWS": "1, 2, 3, 8", "LODS/LODLESS_LIMIT": 10},
    },
    "cputweaks": {  # culling in its own thread, render and physics on separate P-cores
        "general.ini": {"OPTIMIZATIONS/ADVANCED_CULLING2": 1, "OPTIMIZATIONS_CPU/HYPERTHREADING_FIX": 1,
                        "THREAD_TWEAKS/RENDER_HIGHEST_PRIORITY": 1},
    },
}
for _t in CSP_TWEAKS:
    TWEAKS[_t] = {}

# "srp": instead of the benchmark replay, join an AssettoServer on this machine (README: Assetto Corsa
# traffic server). The car sits in the cockpit at its spawn while the server's AI traffic drives past.
SRP_SERVER = {"SERVER_IP": "127.0.0.1", "SERVER_PORT": "9600", "SERVER_HTTP_PORT": "8081"}
SRP_TRACK, SRP_LAYOUT, SRP_CAR = "shuto_revival_project_beta", "main_layout", "srp_bcnr33_wangan"
SRP_LOAD_SECONDS = 75        # Shutoko is big, and the server hands out a car slot first


def dll_overrides(game_dir):
    """Custom Shaders Patch hooks in as dwrite.dll next to acs.exe; Wine must load that one."""
    return ["dwrite=n,b"] if (Path(game_dir) / "dwrite.dll").exists() else []


def csp_version(game_dir):
    m = Path(game_dir) / "extension/config/data_manifest.ini"
    if m.exists():
        for line in m.read_text(errors="replace").splitlines():
            if line.startswith("SHADERS_PATCH="):
                return line.split("=", 1)[1].strip()
    return None


def _ini(text):
    c = configparser.ConfigParser(strict=False, interpolation=None, inline_comment_prefixes=(";",))
    c.optionxform = str
    c.read_string(text)
    return c


def _dump(c):
    s = io.StringIO()
    c.write(s, space_around_delimiters=False)
    return s.getvalue()


def prepare(prefix, pixel_density, tweaks, opponents=None, track=None):
    """Writes the run's cfg files; returns ({path: original bytes}, settings, None)."""
    cfg = Path(prefix) / CFG_REL
    cfg.mkdir(parents=True, exist_ok=True)
    game_cfg = None
    for lib in (Path(prefix).parents[1],):                    # .../steamapps/compatdata/244210 -> steamapps
        g = lib / "common/assettocorsa/cfg"
        if g.is_dir():
            game_cfg = g
    csp = {}
    for t in tweaks:
        for f, kv in CSP_TWEAKS.get(t, {}).items():
            csp.setdefault(f, {}).update(kv)
    names = ("video.ini", "race.ini", "openvr.ini", "controls.ini") + tuple(f"extension/{f}" for f in csp)
    (cfg / "extension").mkdir(exist_ok=True)
    originals = {cfg / n: (cfg / n).read_bytes() if (cfg / n).exists() else b"" for n in names}
    oc_ini = (Path(prefix) / GAME_REL).resolve() / "opencomposite.ini"
    originals[oc_ini] = oc_ini.read_bytes() if oc_ini.exists() else b""

    def load(n):
        if originals[cfg / n]:
            return _ini(originals[cfg / n].decode(errors="replace"))
        if game_cfg and (game_cfg / n).exists():               # AC's defaults, as the launcher would copy
            return _ini((game_cfg / n).read_text(errors="replace"))
        return _ini("")

    v = load("video.ini")
    settings = {"pixelDensity": round(pixel_density, 3)}
    changes = {"CAMERA/MODE": "OPENVR", "VIDEO/FULLSCREEN": 0, "VIDEO/VSYNC": 0, "VIDEO/FPS_CAP_MS": 0,
               "EFFECTS/MOTION_BLUR": 0, "POST_PROCESS/DOF": 0}
    for t in tweaks:
        changes.update(TWEAKS[t])
    for k, val in changes.items():
        sec, key = k.split("/")
        if not v.has_section(sec):
            v.add_section(sec)
        v[sec][key] = str(val)
        if k != "CAMERA/MODE":
            settings[k] = val
    (cfg / "video.ini").write_text(_dump(v))

    r = load("race.ini")
    for sec in ("BENCHMARK", "REMOTE", "RACE", "CAR_0"):
        if not r.has_section(sec):
            r.add_section(sec)
    if r.has_section("REPLAY"):
        r["REPLAY"]["ACTIVE"] = "0"
    if "srp" in tweaks:
        game = (Path(prefix) / GAME_REL).resolve()
        skin = sorted(p.name for p in (game / "content/cars" / SRP_CAR / "skins").iterdir())[0]
        r["BENCHMARK"]["ACTIVE"] = "0"
        r["REMOTE"].update({"ACTIVE": "1", **SRP_SERVER, "NAME": "vrbench", "TEAM": "", "GUID": "",
                            "REQUESTED_CAR": SRP_CAR, "PASSWORD": "", "__CM_EXTENDED": "1"})
        # Content Manager passes the server's CSP features on to CSP this way; without them
        # AssettoServer refuses the connection if it needs any (client messages, WeatherFX)
        url = f"http://{SRP_SERVER['SERVER_IP']}:{SRP_SERVER['SERVER_HTTP_PORT']}/api/details"
        try:
            features = json.load(urllib.request.urlopen(url, timeout=5)).get("features") or []
        except OSError as e:
            raise SystemExit(f"srp: no AssettoServer answering at {url} ({e}); start it first")
        r["REMOTE"]["__FEATURES"] = ",".join(features)
        r["RACE"].update({"TRACK": SRP_TRACK, "CONFIG_TRACK": SRP_LAYOUT, "MODEL": SRP_CAR, "CARS": "1"})
        r["CAR_0"].update({"MODEL": SRP_CAR, "SKIN": skin, "DRIVER_NAME": "vrbench", "NATIONALITY": "", "NATION_CODE": ""})
        settings["session"] = f"local AssettoServer: {SRP_TRACK}/{SRP_LAYOUT}, {SRP_CAR}"
    else:
        r["BENCHMARK"]["ACTIVE"] = "1"
        r["REMOTE"]["ACTIVE"] = "0"
    (cfg / "race.ini").write_text(_dump(r))

    # CSP won't start a session without the user's controls.ini (the launcher normally writes it):
    # a fresh install gets AC's default (keyboard); an existing one is left alone
    if not originals[cfg / "controls.ini"] and game_cfg and (game_cfg / "controls.ini").exists():
        (cfg / "controls.ini").write_bytes((game_cfg / "controls.ini").read_bytes())

    o = load("openvr.ini")
    if not o.has_section("MIRROR_TEXTURE"):
        o.add_section("MIRROR_TEXTURE")
    o["MIRROR_TEXTURE"]["ENABLED"] = "1" if "mirror" in tweaks else "0"   # desktop mirror copy, or none
    (cfg / "openvr.ini").write_text(_dump(o))

    for f, kv in csp.items():
        c = _ini(originals[cfg / "extension" / f].decode(errors="replace"))
        for k, val in kv.items():
            sec, key = k.split("/")
            if not c.has_section(sec):
                c.add_section(sec)
            c[sec][key] = str(val)
            settings[f"{f[:-4]}:{k}"] = val
        (cfg / "extension" / f).write_text(_dump(c))

    # vanilla AC has no supersampling setting: OpenComposite scales the recommended size (per axis)
    oc = [l for l in originals[oc_ini].decode(errors="replace").splitlines()
          if not l.strip().lower().startswith("supersampleratio")]
    oc_ini.write_text("\n".join(oc + [f"supersampleRatio={pixel_density:.3f}"]) + "\n")
    return originals, settings, None


def driver_kwargs(tweaks):
    return {"load_seconds": SRP_LOAD_SECONDS} if "srp" in tweaks else {}


class Driver(threading.Thread):
    """Nothing to click: the benchmark starts by itself. 'ready' once it has had time to load."""

    def __init__(self, launched, log=print, load_seconds=LOAD_SECONDS):
        super().__init__(daemon=True)
        self.launched, self.log, self.load_seconds = launched, log, load_seconds
        self.ready = self.t_first = self.csv = self.error = None
        self.keep_watching = False
        self.stop = threading.Event()

    def run(self):
        while not self.stop.is_set():
            if self.t_first and time.time() - self.t_first >= self.load_seconds:
                self.ready = time.monotonic()
                self.log("AC: session running")
                return
            time.sleep(0.5)

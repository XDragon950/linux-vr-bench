#!/usr/bin/env python3
"""
linux-vr-bench: benchmark and tune PC VR games on Linux without wearing a headset.

A simulated headset (Monado) paces frames like a real one at 72/90/120 Hz, OpenComposite runs the
game's OpenVR calls on it, and an OpenXR layer records the timing of every frame (and can add FSR 1
upscaling and fake controller presses). Everything the tool changes - the OpenVR runtime setting, game
ini files, steam_appid.txt, vrperfkit's dxgi.dll - is restored afterwards, even after a crash or Ctrl+C.

Examples:
    ./vrbench.py fo4vr --hz 72 --scale 0.75 --tweaks perf,shadowlow,water,lod
    ./vrbench.py skyrimvr --hz 90 --scale 0.9
    ./vrbench.py skyrimvr --hz 72 --scale 0.75 --fsr          # render at 0.75, upscale with FSR 1
    ./vrbench.py generic --appid 450390 --exe TheLab.exe --warmup 60 --seconds 60
    ./vrbench.py analyze results/frames-....csv --hz 72
"""
import argparse, json, os, re, shlex, shutil, signal, subprocess, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
LAYER_DIR = HERE / "layer"
LAYER_NAME = "XR_APILAYER_linuxvrbench"
VRPATH = Path.home() / ".config/openvr/openvrpaths.vrpath"
SOCK_DIR = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
# Monado's simulated HMD advertises 640x720 per eye to OpenVR games; x2.75 per axis gives 1760x1980,
# within 1% of a Quest 2's 1832x1920 pixel count. --scale is relative to that.
RENDER_MULT = 2.75

# ---------------------------------------------------------------------------------------------------
# Game profiles. Bethesda games read each ini key from only one of their ini files, so settings are
# merged into both the main ini and the Prefs ini.
FO4_TWEAKS = {
    "post": "[ImageSpace]\nbDoDepthOfField=0\nbLensFlare=0\nbScreenSpaceBokeh=0\nbMBEnable=0\n",
    "godrays": "[Display]\nbVolumetricLightingEnable=0\niVolumetricLightingQuality=0\n",
    "shadows": ("[Display]\nfShadowDistance=3000.0000\nfDirShadowDistance=3000.0000\niShadowMapResolution=2048\n"
                "uiShadowFilter=1\niDirShadowSplits=2\niMaxFocusShadows=1\n"),
    "shadowlow": "[Display]\niShadowMapResolution=1024\nfShadowDistance=2000.0000\nfDirShadowDistance=2000.0000\n",
    "grass": "[Grass]\nfGrassStartFadeDistance=1500.0000\nfGrassMaxStartFadeDistance=1500.0000\n",
    "decals": "[Display]\niMaxDecalsPerFrame=30\n",
    "nosao": "[Display]\nbSAOEnable=0\n",
    "lod": ("[LOD]\nfLODFadeOutMultObjects=4.0000\nfLODFadeOutMultItems=2.0000\nfLODFadeOutMultActors=5.0000\n"
            "[TerrainManager]\nfBlockLevel0Distance=20000\nfBlockLevel1Distance=40000\n"),
    "fxaa": "[Display]\nsAntiAliasing=FXAA\n",
    "water": ("[Water]\nbUseWaterReflections=0\nbUseWaterRefractions=0\nbReflectLODObjects=0\n"
              "bReflectLODLand=0\nbReflectLODTrees=0\nbReflectSky=0\n"),
    "texskip": "[Display]\niTexMipMapSkip=1\n",
}
FO4_TWEAKS["perf"] = "".join(FO4_TWEAKS[k] for k in ("shadows", "godrays", "post", "grass", "decals"))

SKYRIM_TWEAKS = {
    # what the game's own Medium preset changes relative to High
    "medium": ("[Display]\nfShadowDistance=3000\nbUsePrecipitationOcclusion=0\nbTreesReceiveShadows=0\niNumFocusShadow=0\n"
               "fTreesMidLODSwitchDist=3600.0\n[Grass]\nfGrassStartFadeDistance=3500\n"),
    "shadowlow": ("[Display]\niShadowMapResolution=1024\nfShadowDistance=2500\nbTreesReceiveShadows=0\n"
                  "iNumFocusShadow=0\nbShadowsOnGrass=0\n"),
    "godrays": "[Display]\nbEnableVolumetricLighting=0\n",
    "ssr": "[Display]\nbScreenSpaceReflectionEnabled=0\n",
    "post": "[Imagespace]\nbDoDepthOfField=0\n[Display]\nbDynamicDOF=0\n",
    "grass": "[Grass]\nfGrassStartFadeDistance=2500\n",
    "water": ("[Water]\nbUseWaterReflections=0\nbUseWaterRefractions=0\nbReflectLODObjects=0\n"
              "bReflectLODLand=0\nbReflectLODTrees=0\nbReflectSky=0\n"),
    "lod": "[LOD]\nfLODFadeOutMultObjects=5.0\nfLODFadeOutMultItems=2.0\nfLODFadeOutMultActors=5.0\n",
    "fxaa": "[Display]\nbUseTAA=0\nbFXAAEnabled=1\n",
    "trees": "[Trees]\nbEnableTreeAnimations=0\nbRenderSkinnedTrees=0\n",
}
SKYRIM_TWEAKS["perf"] = "".join(SKYRIM_TWEAKS[k] for k in ("medium", "godrays", "post"))

PROFILES = {
    "fo4vr": dict(
        name="Fallout 4 VR", appid="611660", exe="Fallout4VR.exe", mygames="Fallout4VR",
        prefs="Fallout4Prefs.ini", prefs_default="Fallout4VR/Fallout4Prefs.ini", main="Fallout4Custom.ini",
        start="SanctuaryExt", vcredist2012=True, mult_area=False, controllers=None, press=[], warmup=75,
        base="", tweaks=FO4_TWEAKS),
    "skyrimvr": dict(
        name="Skyrim VR", appid="611670", exe="SkyrimVR.exe", mygames="Skyrim VR",
        prefs="SkyrimPrefs.ini", prefs_default="High.ini", main="SkyrimVR.ini",
        start="Riverwood", vcredist2012=False,
        mult_area=True,           # Skyrim VR's fRenderTargetSizeMultiplier scales pixel count, not each axis
        controllers="simple",     # it waits at "Press Any Button" for a VR controller
        # click through "Press Any Button", first-time setup, the dominant-hand prompt (stick right selects
        # the right hand) and the teleport tutorial; nothing that moves or turns the player afterwards
        press=["30:right-trigger", "45:right-trigger", "60:right-trigger", "80:right-thumbstick-x",
               "84:right-trigger", "90:right-trigger", "96:right-trigger"],
        warmup=110,
        base="[Display]\nbEnableAutoDynamicResolution=0\n",   # fixed resolution, so runs are comparable
        tweaks=SKYRIM_TWEAKS),
    "acc": dict(
        name="Assetto Corsa Competizione", appid="805550", exe="acc.exe", args=["-vr", "hmd=SteamVR"],
        module="acc",             # menus/race/camera are driven by acc.py (virtual gamepad + broadcasting)
        mult_area=False, controllers=None, press=[], warmup=20,   # warmup counts from the race being under way
        base="", tweaks=None),
    "ac": dict(
        name="Assetto Corsa", appid="244210", exe="acs.exe",
        module="ac",              # cfg files and AC's built-in benchmark replay (ac.py)
        proton="GE-Proton9-20",   # CSP 0.3.1 is known to work on it here; newer Protons untested
        mult_area=False, controllers=None, press=[], warmup=10,
        base="", tweaks=None),
}

# ---------------------------------------------------------------------------------------------------
# Steam / Proton / runtime discovery

def steam_roots():
    for p in (Path.home() / ".local/share/Steam", Path.home() / ".steam/steam", Path.home() / ".steam/root"):
        if (p / "steamapps").is_dir():
            yield p.resolve()

def steam_libraries(root):
    libs = [root]
    vdf = root / "steamapps/libraryfolders.vdf"
    if vdf.exists():
        for m in re.finditer(r'"path"\s+"([^"]+)"', vdf.read_text(errors="replace")):
            p = Path(m.group(1).replace("\\\\", "\\"))
            if p.resolve() != root and (p / "steamapps").is_dir():
                libs.append(p)
    return libs

def find_app(appid):
    """(steam_root, library, install_dir) for an installed app."""
    for root in steam_roots():
        for lib in steam_libraries(root):
            acf = lib / f"steamapps/appmanifest_{appid}.acf"
            if acf.exists():
                m = re.search(r'"installdir"\s+"([^"]+)"', acf.read_text(errors="replace"))
                if m:
                    return root, lib, lib / "steamapps/common" / m.group(1)
    return None

def find_proton(root, name):
    if name and Path(name).is_file():
        return Path(name)
    names = [name] if name else ["Proton - Experimental", "Proton 10.0", "Proton 9.0 (Beta)", "Proton 9.0"]
    dirs = [lib / "steamapps/common" for lib in steam_libraries(root)] + [root / "compatibilitytools.d"]
    for n in names:
        for d in dirs:
            if (d / n / "proton").exists():
                return d / n / "proton"
    return None

def find_first(cands):
    for c in cands:
        if c and Path(c).exists():
            return str(c)
    return None

def find_opencomposite(arg):
    return find_first([arg, os.environ.get("XRBENCH_OPENCOMPOSITE"), "/usr/lib64/opencomposite/runtime",
                       "/usr/lib/opencomposite/runtime", "/usr/local/lib/opencomposite/runtime",
                       "/usr/share/opencomposite", Path.home() / ".local/share/OpenComposite"])

def find_monado_json(arg):
    return find_first([arg, "/usr/share/openxr/1/openxr_monado.json", "/usr/local/share/openxr/1/openxr_monado.json",
                       "/etc/xdg/openxr/1/openxr_monado.json"])

# ---------------------------------------------------------------------------------------------------
# ini helpers

def tweak_ini(groups, names):
    """Merge tweak groups into one ini text (later groups win on duplicate keys)."""
    sections = {}
    for n in names:
        sec = None
        for line in groups[n].splitlines():
            if line.startswith("["):
                sec = sections.setdefault(line, {})
            elif "=" in line:
                k, v = line.split("=", 1)
                sec[k] = v
    return "".join(f"{s}\n" + "".join(f"{k}={v}\n" for k, v in kv.items()) for s, kv in sections.items())

def merge_ini(text, overrides):
    """Set key=value pairs from `overrides` inside ini `text`, adding sections/keys as needed."""
    want, sec = {}, None
    for line in overrides.splitlines():
        if line.startswith("["):
            sec = line.strip()
        elif "=" in line and sec:
            k, v = line.split("=", 1)
            want.setdefault(sec, {})[k.strip()] = v.strip()
    out, sec, done = [], None, set()
    def flush(section):
        for k, v in want.get(section, {}).items():
            if (section, k.lower()) not in done:
                out.append(f"{k}={v}")
    for line in text.splitlines():
        if line.startswith("["):
            if sec:
                flush(sec)
            sec = line.strip()
        elif "=" in line and sec in want:
            k = line.split("=", 1)[0].strip()
            match = next((kk for kk in want[sec] if kk.lower() == k.lower()), None)
            if match:
                line = f"{k}={want[sec][match]}"
                done.add((sec, match.lower()))
        out.append(line)
    if sec:
        flush(sec)
    present = {l.strip() for l in text.splitlines() if l.startswith("[")}
    for section in want:
        if section not in present:
            out.append(section)
            out += [f"{k}={v}" for k, v in want[section].items()]
    return "\n".join(out) + "\n"

# ---------------------------------------------------------------------------------------------------
# analysis

def analyze(csv, hz, warmup, seconds=None, t_abs=None):
    rows, swapchains, timing = [], [], None
    for line in Path(csv).read_text().splitlines():
        if "# swapchain " in line:      # log lines can land in the middle of a CSV row
            swapchains.append(line.split("# swapchain ", 1)[1].split(" usage")[0])
            continue
        if line.startswith("# timing"):
            timing = line.split(":", 1)[1].strip()
        if line.startswith("#") or line.startswith("wait"):
            continue
        p = line.split(",")
        if len(p) >= 5 and p[1]:
            try:
                rows.append((float(p[0]), float(p[1])))
            except ValueError:
                pass      # a log line written into the middle of a row
    if not rows:
        return None
    t0 = t_abs if t_abs is not None else rows[0][0]
    sel = [r for r in rows if r[0] - t0 >= warmup and (seconds is None or r[0] - t0 < warmup + seconds)]
    if len(sel) < 30:
        return None
    iv = sorted(r[1] for r in sel)
    budget = 1000 / hz
    span = sel[-1][0] - sel[0][0]
    q = lambda p: iv[min(len(iv) - 1, int(p / 100 * (len(iv) - 1) + 0.5))]
    full = sum(1 for x in iv if x < budget * 1.25)
    half = sum(1 for x in iv if budget * 1.25 <= x < budget * 2.5)
    buckets, start = [], sel[0][0]
    while start < sel[-1][0]:
        b = [r for r in sel if start <= r[0] < start + 10]
        if len(b) > 5:
            buckets.append(round(len(b) / 10, 1))
        start += 10
    return {"frames": len(sel), "seconds": round(span, 1), "fps": round(len(sel) / span, 1),
            "frame_ms_p50": round(q(50), 2), "frame_ms_p95": round(q(95), 2), "frame_ms_p99": round(q(99), 2),
            "pct_full_rate": round(100 * full / len(iv), 1), "pct_half_rate": round(100 * half / len(iv), 1),
            "pct_slower": round(100 * (len(iv) - full - half) / len(iv), 1),
            "fps_per_10s": buckets, "swapchains": swapchains, "hz": hz, "timing": timing}

GPU_IDLE = Path("/sys/class/drm/card0/device/tile0/gt0/gtidle/idle_residency_ms")   # Intel Xe

def gpu_idle_ms():
    try:
        return int(GPU_IDLE.read_text())
    except (OSError, ValueError):
        return None

def _area(sc):
    try:
        w, h = sc.split()[0].split("x"); return int(w) * int(h)
    except ValueError:
        return 0

def print_report(r, title):
    hz = r["hz"]
    print(f"\n{title} - simulated headset at {hz} Hz "
          f"(eye buffer {max(r['swapchains'], key=_area) if r['swapchains'] else '?'})")
    print(f"  Measured {r['frames']} frames over {r['seconds']} s: {r['fps']} fps average")
    print(f"  Frame time: median {r['frame_ms_p50']} ms, 95th pct {r['frame_ms_p95']} ms, "
          f"99th pct {r['frame_ms_p99']} ms (budget {1000 / hz:.1f} ms)")
    print(f"  Frames at full rate ({hz} fps): {r['pct_full_rate']}%, at half rate ({hz // 2} fps): "
          f"{r['pct_half_rate']}%, slower: {r['pct_slower']}%")
    print(f"  fps every 10 s: {r['fps_per_10s']}")
    if r["pct_full_rate"] >= 95:
        v = "Runs at full frame rate here."
    elif r["pct_full_rate"] >= 80:
        v = f"Mostly full rate ({r['pct_full_rate']}%), with occasional drops: motion smoothing covers the dips."
    elif r["fps"] >= hz / 2 * 0.95:
        v = f"Runs at half rate ({hz // 2} fps): playable only with reprojection / motion smoothing."
    else:
        v = f"Below half rate ({r['fps']} fps): expect visible judder even with reprojection."
    print(f"  -> {v}")
    if r.get("timing"):
        print(f"  Blocking per frame (ms): {r['timing']}")
    if r.get("gpu_busy_pct") is not None:
        print(f"  GPU busy during the measurement: {r['gpu_busy_pct']}%"
              + (" (with a paced headset, frames that just miss a refresh leave the GPU waiting; "
                 "use --unpaced to see how far off the limit is)" if r["gpu_busy_pct"] < 85 and r["pct_full_rate"] < 95 else ""))

# ---------------------------------------------------------------------------------------------------

def run(a, prof):
    found = find_app(prof["appid"])
    if not found:
        sys.exit(f"{prof['name']} (Steam app {prof['appid']}) is not installed.")
    steam, lib, game_dir = found
    exe = game_dir / prof["exe"]
    proton = find_proton(steam, a.proton or prof.get("proton"))
    if not proton and not a.proton and prof.get("proton"):
        print(f"Note: {prof['proton']} (recommended for {prof['name']}) isn't installed; using the default Proton.")
        proton = find_proton(steam, None)
    oc = find_opencomposite(a.opencomposite)
    monado_json = find_monado_json(a.monado_json)
    for ok, what in ((exe.exists(), f"the game executable {exe}"),
                     (proton, "Proton (install 'Proton Experimental' in Steam, or pass --proton)"),
                     (oc, "OpenComposite (distro package 'opencomposite', or pass --opencomposite)"),
                     (monado_json and shutil.which("monado-service"), "Monado (distro package 'monado')"),
                     ((LAYER_DIR / "libxrbench_layer.so").exists(), "the OpenXR layer (run 'make')")):
        if not ok:
            sys.exit(f"Missing {what}.")
    if subprocess.run(["pgrep", "-x", "monado-service"], capture_output=True).returncode == 0:
        sys.exit("monado-service is already running; stop it first (pkill -x monado-service).")
    if subprocess.run(["pgrep", "-f", "steamwebhelper"], capture_output=True).returncode != 0:
        print("Note: Steam doesn't seem to be running; most games need it (steam_api).")

    prefix = lib / f"steamapps/compatdata/{prof['appid']}"
    wineserver = proton.parent / "files/bin/wineserver"
    out = Path(a.out or HERE / "results" / a.profile); out.mkdir(parents=True, exist_ok=True)
    tag = (f"{'-unpaced' if a.unpaced else ''}{'-nopk' if a.no_perfkit else ''}{'-fsr' if a.fsr else ''}"
           f"{'-' + '+'.join(a.tweaks) if a.tweaks else ''}")
    scale_tag = f"-x{a.scale:g}" if prof.get("mygames") or prof.get("module") else ""
    csv = out / f"frames-{a.profile}-{a.hz}hz{scale_tag}{tag}-{time.strftime('%Y%m%d-%H%M%S')}.csv"

    # --- things we change, with backups (a leftover backup means an interrupted run: restore it first)
    backups = {}
    if prof.get("mygames"):
        mygames = prefix / "pfx/drive_c/users/steamuser/Documents/My Games" / prof["mygames"]
        mygames.mkdir(parents=True, exist_ok=True)
        prefs = mygames / prof["prefs"]
        if not prefs.exists() and (game_dir / prof["prefs_default"]).exists():
            shutil.copy2(game_dir / prof["prefs_default"], prefs)
        for f in (prefs, mygames / prof["main"]):
            bak = f.with_name(f.name + ".xrbench-backup")
            if bak.exists():
                shutil.copy2(bak, f) if bak.stat().st_size else f.unlink(missing_ok=True)
            backups[f] = (bak, f.read_bytes() if f.exists() else b"")
    module = __import__(prof["module"]) if prof.get("module") else None
    module_files = []
    if module:     # leftover backups mean an interrupted run: put the originals back first
        for d in module.BACKUP_DIRS:
            for bak in (prefix / d).glob("*.xrbench-backup"):
                orig = bak.with_name(bak.name[:-len(".xrbench-backup")])
                content = bak.read_bytes()
                orig.write_bytes(content) if content else orig.unlink(missing_ok=True)
                bak.unlink()
    vr_backup = VRPATH.read_bytes() if VRPATH.exists() else None
    if vr_backup and oc in json.loads(vr_backup).get("runtime", []):     # left behind by an interrupted run
        d = json.loads(vr_backup); d["runtime"] = [r for r in d["runtime"] if r != oc]
        if not d["runtime"] and (steam / "steamapps/common/SteamVR").exists():
            d["runtime"] = [str(steam / "steamapps/common/SteamVR")]
        vr_backup = json.dumps(d, indent=1).encode()
    perfkit_on, perfkit_off = game_dir / "dxgi.dll", game_dir / "dxgi.dll.xrbench-off"
    if perfkit_off.exists() and not perfkit_on.exists():
        perfkit_off.rename(perfkit_on)
    perfkit = perfkit_on.exists() and (game_dir / "vrperfkit.yml").exists()
    if perfkit and a.no_perfkit:
        perfkit_on.rename(perfkit_off); perfkit = False
    appid_txt = game_dir / "steam_appid.txt"
    appid_txt_ours = not appid_txt.exists()
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: sys.exit("interrupted"))

    proton_env = dict(os.environ, STEAM_COMPAT_CLIENT_INSTALL_PATH=str(steam), STEAM_COMPAT_DATA_PATH=str(prefix),
                      SteamAppId=prof["appid"], SteamGameId=prof["appid"])
    monado = game = driver = None
    idle0 = idle1 = None
    try:
        # launched outside Steam, steam_api would ask Steam to relaunch the game and quit
        if appid_txt_ours:
            appid_txt.write_text(prof["appid"] + "\n")
        overrides = []
        if prof.get("vcredist2012"):
            overrides = ["msvcr110=n,b", "msvcp110=n,b"]
            dll = prefix / "pfx/drive_c/windows/system32/msvcr110.dll"
            vc = lib / "steamapps/common/Steamworks Shared/_CommonRedist/vcredist/2012/vcredist_x64.exe"
            if (not dll.exists() or dll.stat().st_size < 1_000_000) and vc.exists():
                print("Installing the Visual C++ 2012 runtime into the game's Proton prefix...")
                subprocess.run([str(proton), "waitforexitandrun", str(vc), "/install", "/quiet", "/norestart"],
                               env=proton_env, cwd=vc.parent, check=False, timeout=300)
        if perfkit:
            overrides.append("dxgi=n,b")
        if module and hasattr(module, "dll_overrides"):
            overrides += module.dll_overrides(game_dir)
        if backups:
            mult = (RENDER_MULT * a.scale) ** (2 if prof["mult_area"] else 1)
            settings = (f"[General]\nsStartingConsoleCommand=coc {a.start}\nsIntroSequence=\n"
                        f"[VRDisplay]\nfRenderTargetSizeMultiplier={mult:.3f}\n"
                        + prof["base"] + tweak_ini(prof["tweaks"], a.tweaks))
            for f, (bak, content) in backups.items():
                bak.write_bytes(content)
                f.write_text(merge_ini(content.decode(errors="replace"), settings))
        if module:
            originals, gfx, opponents = module.prepare(prefix, RENDER_MULT * a.scale, a.tweaks)
            for f, content in originals.items():
                f.with_name(f.name + ".xrbench-backup").write_bytes(content)
                module_files.append((f, content))
            if RENDER_MULT * a.scale > module.PD_MAX + 1e-6:
                print(f"Note: {prof['name']} caps pixel density at {module.PD_MAX}; --scale {a.scale:g} becomes "
                      f"{module.PD_MAX / RENDER_MULT:.3f} (the most ACC will render).")
            print(f"Settings: pixel density {gfx['pixelDensity']}"
                  + (f", {opponents} AI opponents" if opponents is not None else "") + ", "
                  + ", ".join(f"{k}={v}" for k, v in gfx.items() if k != "pixelDensity"))
        if vr_backup is not None:
            d = json.loads(vr_backup); d["runtime"] = [oc]
            VRPATH.write_text(json.dumps(d, indent=1))

        (SOCK_DIR / "monado.pid").unlink(missing_ok=True)
        menv = dict(os.environ, SIMULATED_ENABLE="1", XRT_COMPOSITOR_NULL="1", XRT_COMPOSITOR_NULL_FPS=str(a.hz))
        if prof.get("controllers") or a.controllers:
            menv["SIMULATED_LEFT"] = menv["SIMULATED_RIGHT"] = a.controllers or prof["controllers"]
        if a.unpaced:
            menv["U_PACING_APP_IMMEDIATE_WAIT_FRAME_RETURN"] = "1"
        monado = subprocess.Popen(["monado-service"], stdin=subprocess.PIPE, stdout=open(out / "monado.log", "w"),
                                  stderr=subprocess.STDOUT, env=menv)
        for _ in range(100):
            if (SOCK_DIR / "monado_comp_ipc").exists():
                break
            time.sleep(0.2)
        else:
            sys.exit(f"Monado did not start; see {out / 'monado.log'}")

        env = dict(proton_env, XR_RUNTIME_JSON=monado_json,
                   VR_OVERRIDE=oc,               # checked before openvrpaths.vrpath, which a running Steam may rewrite
                   XR_API_LAYER_PATH=str(LAYER_DIR), XR_ENABLE_API_LAYERS=LAYER_NAME, XRBENCH_LOG=str(csv))
        if overrides:
            env["WINEDLLOVERRIDES"] = ";".join(overrides)
        if module and getattr(module, "WATCH_SIZES", None):
            # let the driver see the game's menus: proxy only the menu layer (or everything with --fsr)
            # (--watch: every layer, and snapshots continue through the race - for looking, not measuring)
            env["XRBENCH_FSR_DUMP_EVERY"] = str(a.hz)
            if not a.fsr:
                env["XRBENCH_FSR_RATIO"] = "1.02"
                if not a.watch:
                    env["XRBENCH_FSR_ONLY"] = module.WATCH_SIZES
        if a.fsr:
            ratio = a.fsr_ratio or (1 / a.scale if a.scale < 0.99 else 0)
            if ratio > 1.01:
                env.update(XRBENCH_FSR_RATIO=f"{ratio:.4f}", XRBENCH_FSR_SHARPNESS=str(a.fsr_sharpness))
                if a.fsr_dump:
                    env["XRBENCH_FSR_DUMP"] = str(a.fsr_dump)
                if a.watch and not module:
                    env["XRBENCH_FSR_DUMP_EVERY"] = str(int(a.watch * a.hz))
            else:
                print("Note: --fsr needs --scale < 1 (or --fsr-ratio > 1); running without it.")
        print(f"Launching {prof['name']} on a simulated headset at {a.hz} Hz"
              + (f", render scale {a.scale:g}" if backups or module else "")
              + (f", tweaks {','.join(a.tweaks)}" if a.tweaks else "") + (", vrperfkit" if perfkit else "")
              + (", FSR" if a.fsr and "XRBENCH_FSR_RATIO" in env else "") + "...")
        # waitforexitandrun goes through Proton's steam.exe, which sets up Proton's OpenVR bridge
        game = subprocess.Popen([str(proton), "waitforexitandrun", str(exe), *prof.get("args", [])],
                                cwd=exe.parent, env=env,
                                stdout=open(out / "game.log", "w"), stderr=subprocess.STDOUT, start_new_session=True)
        if module:
            kw = module.driver_kwargs(a.tweaks) if hasattr(module, "driver_kwargs") else {}
            driver = module.Driver(time.time(), log=lambda m: print(m, flush=True), **kw)
            driver.csv = str(csv) if "XRBENCH_FSR_DUMP_EVERY" in env else None
            driver.keep_watching = bool(a.watch)
            driver.start()
        presses = sorted((float(t), rest) for t, rest in
                         (x.split(":", 1) for x in (a.press if a.press is not None else prof["press"])))
        t_first, deadline = None, time.time() + 240
        while game.poll() is None:
            if t_first is None and csv.exists() and csv.stat().st_size > 300:
                t_first = time.time()
                if driver:
                    driver.t_first = t_first
                print("VR session up; " + ("driving the menus into a race..." if driver else
                      f"skipping {a.warmup:.0f} s of loading, then measuring {a.seconds:.0f} s..."), flush=True)
            while t_first and presses and time.time() - t_first >= presses[0][0]:
                Path(f"{csv}.press").write_text(presses.pop(0)[1].replace(":", " ") + "\n")
                time.sleep(0.6)         # the layer polls for the file every 15 frames
            if t_first is None and time.time() > deadline:
                print("No VR frames within 4 minutes; giving up.")
                break
            if driver:
                if driver.error:
                    print(f"{prof['name']}: " + driver.error); break
                if driver.ready is None:
                    if time.time() - driver.launched > 480:
                        print(f"{prof['name']}: not started after 8 minutes; giving up."); break
                    time.sleep(1); continue
                since = time.monotonic() - driver.ready
                if since >= a.warmup and idle0 is None:
                    idle0 = (time.monotonic(), gpu_idle_ms())
                    print(f"Racing; measuring {a.seconds:.0f} s...", flush=True)
                if since > a.warmup + a.seconds:
                    idle1 = (time.monotonic(), gpu_idle_ms()); break
                time.sleep(1); continue
            if t_first and time.time() - t_first >= a.warmup and idle0 is None:
                idle0 = (time.monotonic(), gpu_idle_ms())
            if t_first and time.time() - t_first > a.warmup + a.seconds + 2:
                idle1 = (time.monotonic(), gpu_idle_ms())
                break
            time.sleep(1)
        if game.poll() is not None and (t_first is None or time.time() - t_first < a.warmup + a.seconds):
            print(f"The game exited before the measurement finished; see {out / 'game.log'}")
    finally:
        if driver:
            driver.stop.set(); driver.join(5)
        if game and game.poll() is None:
            subprocess.run([str(wineserver), "-k"], env=dict(os.environ, WINEPREFIX=str(prefix / "pfx")), check=False)
            try:
                os.killpg(game.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        if monado:
            monado.terminate()
        if vr_backup is not None:
            VRPATH.write_bytes(vr_backup)
        if appid_txt_ours:
            appid_txt.unlink(missing_ok=True)
        if perfkit_off.exists() and not perfkit_on.exists():
            perfkit_off.rename(perfkit_on)
        for f, (bak, content) in backups.items():
            if content:
                f.write_bytes(content)
            else:
                f.unlink(missing_ok=True)
            bak.unlink(missing_ok=True)
        Path(f"{csv}.press").unlink(missing_ok=True)
        Path(f"{csv}.nowatch").unlink(missing_ok=True)
        Path(f"{csv}.full").unlink(missing_ok=True)
        if driver and not a.watch:
            for f in out.glob(csv.name + ".f*.ppm"):
                f.unlink(missing_ok=True)
        for f, content in module_files:
            f.write_bytes(content) if content else f.unlink(missing_ok=True)
            f.with_name(f.name + ".xrbench-backup").unlink(missing_ok=True)

    t_abs = driver.ready if driver else None
    if driver and t_abs is None:
        sys.exit(f"No race measurement (log: {csv}).")
    r = analyze(csv, a.hz, a.warmup, a.seconds, t_abs=t_abs) if csv.exists() else None
    if not r:
        sys.exit(f"Not enough in-game frames recorded (log: {csv}).")
    if idle0 and idle1 and idle0[1] is not None and idle1[1] is not None:
        r["gpu_busy_pct"] = round(100 * (1 - (idle1[1] - idle0[1]) / 1000 / (idle1[0] - idle0[0])), 1)
    r.update(profile=a.profile, scale=a.scale if backups or module else None, tweaks=a.tweaks, perfkit=perfkit,
             fsr=bool(a.fsr) and "XRBENCH_FSR_RATIO" in env, unpaced=a.unpaced)
    csv.with_suffix(".json").write_text(json.dumps(r, indent=2))
    print_report(r, prof["name"])
    print(f"\n  Frame log: {csv}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("profile", choices=[*PROFILES, "generic", "analyze"],
                    help="game profile, 'generic' (any Proton OpenVR game: needs --appid/--exe) or 'analyze'")
    ap.add_argument("csv", nargs="?", help="(analyze) frame log to analyse")
    ap.add_argument("--hz", type=int, default=90, help="simulated refresh rate (72, 80, 90, 120)")
    ap.add_argument("--scale", type=float, default=1.0,
                    help="render resolution per axis relative to a Quest 2 (profiles only; 1.0 = 1832x1920-equivalent)")
    ap.add_argument("--tweaks", type=lambda v: [t for t in v.split(",") if t], default=[],
                    help="comma list of ini tweak groups (fo4vr: " + ",".join(FO4_TWEAKS) + "; skyrimvr: "
                         + ",".join(SKYRIM_TWEAKS) + "; acc: epic,high,mid,low,lean,nomirror,shadowlow,texhigh,cars12,cars6,res50,res60,res70,fsrperf,fsrbal,fsrqual,ue,fxaa,ai4,ai8,ai12,ai24; ac: low,nopost,msaa2,msaa4,noaa,shadow512,shadow2k,nomirror,staticrefl,world5,nosmoke)")
    ap.add_argument("--start", help="cell to load with coc (default SanctuaryExt / Riverwood)")
    ap.add_argument("--warmup", type=float, help="seconds after the first VR frame to skip (loading)")
    ap.add_argument("--seconds", type=float, default=90, help="seconds to measure")
    ap.add_argument("--fsr", action="store_true", help="upscale back to full resolution with FSR 1 in the layer")
    ap.add_argument("--fsr-ratio", type=float, help="FSR output/input ratio (default 1/--scale)")
    ap.add_argument("--fsr-sharpness", type=float, default=0.25, help="RCAS sharpness in stops, 0 = sharpest")
    ap.add_argument("--fsr-dump", type=int, default=0, help="write input/output PPM images at this frame number")
    ap.add_argument("--watch", type=float, default=0,
                    help="with --fsr: write a small PPM of the view every N seconds (to see what the game is doing)")
    ap.add_argument("--press", action="append", default=None, metavar="SECONDS:ACTION[:FRAMES]",
                    help="fake a controller press on OpenXR actions whose name contains ACTION, SECONDS after "
                         "the first VR frame (repeatable; replaces the profile's sequence)")
    ap.add_argument("--controllers", help="Monado simulated controller type (e.g. simple); needed for --press")
    ap.add_argument("--no-perfkit", action="store_true", help="disable vrperfkit (dxgi.dll) for this run")
    ap.add_argument("--unpaced", action="store_true", help="make Monado's xrWaitFrame return at once")
    ap.add_argument("--appid", help="(generic) Steam app id")
    ap.add_argument("--exe", help="(generic) executable, relative to the game's install folder")
    ap.add_argument("--game-args", default="", help="(generic) arguments for the game, e.g. '-vr hmd=SteamVR'")
    ap.add_argument("--proton", help="Proton name (e.g. 'Proton - Experimental') or path to its 'proton' script")
    ap.add_argument("--opencomposite", help="OpenComposite runtime directory")
    ap.add_argument("--monado-json", help="Monado's OpenXR runtime manifest")
    ap.add_argument("--out", help="results directory (default results/<profile>)")
    a = ap.parse_args()

    if a.profile == "analyze":
        if not a.csv:
            ap.error("analyze needs a CSV path")
        r = analyze(a.csv, a.hz, a.warmup or 0)
        if not r:
            sys.exit("Not enough frames in that log.")
        print_report(r, a.csv)
        return
    if a.profile == "generic":
        if not (a.appid and a.exe):
            ap.error("generic needs --appid and --exe")
        prof = dict(name=f"Steam app {a.appid}", appid=a.appid, exe=a.exe, args=shlex.split(a.game_args),
                    press=[], warmup=60,
                    controllers="simple" if a.press else None, tweaks={})
        if a.tweaks or a.scale != 1.0:
            ap.error("--tweaks/--scale only work with a game profile")
    else:
        prof = PROFILES[a.profile]
        if prof.get("module"):
            prof["tweaks"] = __import__(prof["module"]).TWEAKS
    bad = [t for t in a.tweaks if t not in prof["tweaks"]]
    if bad:
        ap.error(f"unknown tweak(s) {bad}; choose from {list(prof['tweaks'])}")
    a.start = a.start or prof.get("start")
    a.warmup = a.warmup if a.warmup is not None else prof["warmup"]
    run(a, prof)


if __name__ == "__main__":
    main()

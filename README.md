# linux-vr-bench

Benchmark and tune PC VR games on Linux **without wearing a headset** — then play with the settings that
actually hold your headset's refresh rate.

- A simulated headset ([Monado](https://monado.freedesktop.org/)) paces frames exactly like a real one at
  72 / 90 / 120 Hz, so you see real frame drops, not just an fps counter.
- [OpenComposite](https://gitlab.com/znixian/OpenOVR) runs the game's OpenVR calls on it, through Proton.
- An OpenXR API layer (`layer/`) records every frame's timing and can also:
  - **upscale with FSR 1** — render below native resolution and sharpen back up (works under DXVK,
    where vrperfkit's upscaling doesn't);
  - **press controller buttons** on simulated controllers, to get games past "Press any button" and
    first-run prompts unattended;
  - **save frames** as images, so you can check what the game was showing while it was measured.
- Everything the tool changes is put back afterwards (OpenVR runtime setting, game ini files,
  `steam_appid.txt`, vrperfkit's `dxgi.dll`), even after a crash or Ctrl+C.

Ready-made profiles: **Fallout 4 VR** and **Skyrim VR** (load straight into a location, resolution
scaling, ini tweak groups), **Assetto Corsa Competizione** (drives the menus into a live race and
measures from the cockpit of an AI car) and **Assetto Corsa** (its built-in benchmark replay, vanilla or with
Custom Shaders Patch). Any other Proton OpenVR game works in `generic` mode.

## Requirements

- Linux with Steam, the game, and Proton (Experimental by default)
- `monado` (provides `monado-service`) and `opencomposite` — packaged on Fedora, Arch (AUR) and others
- To build the layer: `gcc`, `make`, `glslc` (shaderc), OpenXR headers, Vulkan headers
  - Fedora: `sudo dnf install monado opencomposite gcc make glslc openxr-devel vulkan-headers`
- Steam running (games use steam_api)

```sh
git clone https://github.com/XDragon950/linux-vr-bench && cd linux-vr-bench
make
```

## Usage

```sh
./vrbench.py fo4vr --hz 72 --scale 0.75 --tweaks perf,shadowlow,water,lod
./vrbench.py skyrimvr --hz 90 --scale 0.9
./vrbench.py skyrimvr --hz 72 --scale 0.75 --fsr            # render at 0.75, FSR back to full res
./vrbench.py acc --hz 72 --scale 0.727 --tweaks low,lean,ai8,cars12,ue,fxaa,fsrqual
./vrbench.py ac --hz 72 --scale 0.85
./vrbench.py generic --appid 450390 --exe TheLab.exe --seconds 60
./vrbench.py analyze results/fo4vr/frames-....csv --hz 72    # re-analyse a log
```

Output:

```
Fallout 4 VR - simulated headset at 72 Hz (eye buffer 2638x1484 format 43 samples 1)
  Measured 5356 frames over 75.0 s: 71.4 fps average
  Frame time: median 13.9 ms, 95th pct 13.98 ms, 99th pct 14.1 ms (budget 13.9 ms)
  Frames at full rate (72 fps): 99.4%, at half rate (36 fps): 0.3%, slower: 0.3%
  -> Runs at full frame rate here.
```

"Full rate" is the share of frames delivered on time for the refresh rate — the number that decides
whether a setting is comfortable in the headset. Each run also writes a per-frame CSV and a JSON summary
to `results/<profile>/`.

### Options

| option | meaning |
|---|---|
| `--hz` | simulated refresh rate (72, 80, 90, 120) |
| `--scale` | render resolution per axis, 1.0 = Quest 2 pixel count (profiles) |
| `--tweaks` | comma list of ini tweak groups, see `--help` |
| `--fsr`, `--fsr-sharpness` | FSR 1 upscaling from `--scale` back to 1.0; sharpness in stops, 0 = sharpest |
| `--press SEC:ACTION[:FRAMES]` | press OpenXR actions whose name contains ACTION, SEC seconds after the first VR frame |
| `--controllers simple` | give the simulated headset controllers (needed for `--press`) |
| `--watch N`, `--fsr-dump F` | with `--fsr` (or `acc`): save a small view image every N s / full images at frame F |
| `--warmup`, `--seconds` | seconds to skip (loading), seconds to measure |
| `--no-perfkit` | temporarily disable vrperfkit's `dxgi.dll` |
| `--proton`, `--opencomposite`, `--monado-json` | override auto-detection |

### Generic mode and fake button presses

`generic` launches any Proton OpenVR game by Steam app id. If the game needs input to get going, add
`--press` steps. The layer logs every OpenXR action the game creates in the frame log (`# action ...`),
so run once to see the names (OpenComposite uses e.g. `legacy-right-trigger`, `legacy-right-btn-a`,
`legacy-right-thumbstick-x`), then script a sequence:

```sh
./vrbench.py generic --appid 611670 --exe SkyrimVR.exe --controllers simple \
    --press 30:right-trigger --press 45:right-trigger --warmup 90 --seconds 60
```

Add `--fsr --scale 0.95 --watch 5` (profiles) to get a picture every 5 s of what the game shows, which is
the easiest way to tune the timing of a press sequence.

### Assetto Corsa Competizione

ACC can't be started into a race from the command line, and its menus and driving use a gamepad, not
VR controllers. The `acc` profile (`acc.py`) handles that:

1. It writes the run's settings into ACC's own config files, and puts the originals back afterwards:
   graphics (`menuSettings.json`, `Engine.ini`), a 30-minute Quick Race at Nürburgring with AI opponents,
   gamepad controls, and ACC's **broadcasting interface** on localhost UDP 9000.
2. A virtual Xbox pad (`pad.py`, via `/dev/uinput`) clicks Single Player → Start Session → Start Race.
   The layer watches ACC's menu layer, so every press is checked against what's on screen. The menu
   layer is the only swapchain proxied, at 1.02×, and its snapshots stop before the measurement.
3. The broadcasting interface (`accbroadcast.py`) confirms the race is running and puts the view in
   the **cockpit of a moving mid-field AI car**, switching cars if one stops or pits. Nobody has to
   drive, and the measurement is a real race, from inside a car, in traffic.

`/dev/uinput` must be writable by your user. Steam's udev rules usually grant this. ACC needs to have
been started once from Steam, with its first-run screens (language, name, privacy policy) done.
`python3 accbroadcast.py info` / `follow` also work on their own against a running ACC session.
With `--watch N`, every layer is captured all the way through the race, so you can see the cockpit
view. Those saves cause hitches, so use it for looking, not for measuring. Snapshots are shrunk 2–4×;
`XRBENCH_FSR_DUMP_STEP=1` in the environment saves the eye view at full size once the race starts
(very slow, about 11 MB per eye per save, so the game slows to a crawl while it runs).

ACC tweak groups (`--tweaks`): presets `epic`, `high`, `mid`, `low`. Then:
- `lean`: no mirrors, volumetric fog, camera dirt or contact shadows; lower bloom, materials, shadow
  distance and foliage LOD.
- `ue`: Unreal settings in `Engine.ini` (SSR, AO, DoF, lens flares off; one shadow cascade at 512;
  lower detail and foliage density).
- `fxaa`: FXAA instead of TAA.
- `cars12`, `cars6`: cap on cars drawn.
- `ai4`, `ai8`, `ai12`, `ai24`: AI opponents (default 16; written to `globalOpponentCount`, which is the
  one ACC uses).
- `res50`/`res60`/`res70`: ACC's own TAAU.
- `fsrperf`/`fsrbal`/`fsrqual`: ACC's built-in FSR 1.

ACC caps its pixel density at 2.0, which is `--scale 0.727` here.

### Assetto Corsa

`acs.exe` (the simulator itself, not the launcher) loads whatever `Documents/Assetto Corsa/cfg/race.ini`
describes, so the `ac` profile (`ac.py`) needs no menus: it turns on AC's built-in benchmark
(`[BENCHMARK] ACTIVE=1`), a replay of a GT3 race at Spa seen from the cockpit, the same every run. It
writes `video.ini` (`[CAMERA] MODE=OPENVR`, plus tweak groups), `race.ini`, `openvr.ini` and, on a fresh
install, AC's default `controls.ini` (CSP won't start without one); all are restored afterwards.

Vanilla AC has no supersampling setting, so `--scale` goes into an `opencomposite.ini` next to `acs.exe`
(`supersampleRatio`, per axis), also removed afterwards.

Custom Shaders Patch is picked up automatically when `dwrite.dll` is in the game folder (`dwrite=n,b` is
passed to Wine). Notes from getting it to run:
- CSP 0.2.11 failed to patch the current Steam build of AC 1.16.4 ("Can't find CarLabel::render" and 84
  more), on every Proton tried; CSP 0.3.1 works.
- The profile uses GE-Proton 9-20 (`proton=` in the profile; `--proton` overrides). GE-Proton's AC fix
  installs .NET, which drops the prefix to Windows Server 2003 until its last step sets Windows 10 again;
  if that run is killed halfway, the prefix stays on 2003 and Windows 10 installers refuse to run.
- Switching one prefix between Proton versions (Experimental / GE 11 / GE 9-20) eventually hung prefix
  updates; recreating it with GE-Proton 9-20 fixed it.
- CSP's interface fonts (`verdana.ttf`, `verdanai.ttf`, `segoeui.ttf`) go in `content/fonts/system` and in
  the prefix's `C:\windows\Fonts`.

AC tweak groups: `low` (shadows 1024, no MSAA, world detail 2, small cubemap/mirror, light
post-processing), `nopost`, `msaa2`, `msaa4`, `noaa`, `shadow512`, `shadow2k`, `nomirror`, `staticrefl`,
`world0`, `world5`, `nosmoke`, `mirror` (show the headset view in a 1280×720 desktop window). CSP groups,
written to `cfg/extension/*.ini` and restored afterwards: `csplite` (no TAA, SSLR, local cubemaps; single
post-processing pass), `nograss`, `noparticles`, `noweatherfx`, `nosmartshadows`, `shortlod` (track/car
LODs ×0.4/×0.5, 1.5 km far plane), `shortlod2` (×0.25/×0.3, 800 m; list it after `shortlod`), `fewcars`
(fewer full-detail cars per frame), `cputweaks` (advanced culling thread, render/physics on separate cores).

#### Traffic server (`srp`)

`--tweaks srp,...` joins an [AssettoServer](https://github.com/compujuckel/AssettoServer) on this machine
(`127.0.0.1:9600`, HTTP 8081) instead of running the benchmark replay: Shutoko Revival Project with the SRP
car pack and AI traffic on a `fast_lane.aip` spline, i.e. a No Hesi-style session. Start the server first;
the profile reads its required CSP features from `/api/details` and passes them on in `race.ini`
(`__CM_EXTENDED=1`, `__FEATURES=...`), as Content Manager does, otherwise the server refuses the client.
Server notes: `EnableAi: true` needs `MinimumCSPVersion` ≥ 3424 if `EnableCarReset` is on (leave it off),
every car in the entry list needs its `data.acd`, and the session menu stays up until something starts it.
A CSP online script (`csp_extra_options.ini` → `[SCRIPT_...] SCRIPT='http://...lua'`) can drive the car
for repeatable runs: `ac.tryToStart(true)`, then `physics.setCarPosition`/`setCarVelocity` along the AI
spline each frame (pass the reverse of the travel direction as the heading).

## The OpenXR layer on its own

The layer works with any OpenXR app and runtime (including a real headset through WiVRn or Monado):

```sh
XR_API_LAYER_PATH=/path/to/linux-vr-bench/layer XR_ENABLE_API_LAYERS=XR_APILAYER_linuxvrbench \
XRBENCH_LOG=/tmp/frames.csv XRBENCH_FSR_RATIO=1.333 <game>
```

| variable | effect |
|---|---|
| `XRBENCH_LOG` | per-frame CSV + `# timing` lines (ms blocked in xrWaitFrame/acquire/release/xrEndFrame) |
| `XRBENCH_FSR_RATIO` | > 1 enables FSR 1: every color swapchain is upscaled by this factor (Vulkan sessions) |
| `XRBENCH_FSR_SHARPNESS` | RCAS sharpness in stops (default 0.25) |
| `XRBENCH_FSR_DUMP` / `XRBENCH_FSR_DUMP_EVERY` | write PPM images at a frame / every N frames (stops when `$XRBENCH_LOG.nowatch` exists) |
| `XRBENCH_FSR_DUMP_STEP` | keep every Nth pixel of eye layers in those images (1 = full size) once `$XRBENCH_LOG.full` exists |
| `XRBENCH_FSR_ONLY` | comma list of `WxH`: only proxy swapchains of these sizes (e.g. just a menu layer) |
| `$XRBENCH_LOG.press` | create this file with `<action substring> [frames]` to press buttons |

FSR replaces the app's swapchains with its own lower-resolution images and runs EASU + RCAS into the
runtime's full-size swapchain at `xrEndFrame`. Taps are clamped to each view's rectangle, so side-by-side
eye buffers don't bleed into each other.

## Example results

Laptop with an Intel Arc B390 iGPU (Panther Lake), Proton Experimental, simulated Quest 2, GPU minimum
clock raised to its maximum. "Full rate" = frames on time.

**Fallout 4 VR** (Sanctuary, 72 Hz): stock settings at full resolution hold only 1 % of frames on time.

| scale | settings | fps | full rate |
|---|---|---|---|
| 1.0 | stock | 34.5 | 1 % |
| 0.75 | perf,shadowlow,water,lod | 71.4 | 99.4 % |
| 0.65 + FSR → 1.0 | perf,shadowlow,water,lod | 71.8 | 99.8 % |

**Skyrim VR** (Riverwood road, High preset): much lighter; resolution is the only thing that matters.

| Hz | scale | fps | full rate |
|---|---|---|---|
| 72 | 1.0 | 72.0 | 100 % |
| 90 | 0.9 | 90.0 | 100 % |
| 120 | 0.75 | 120.0 | 100 % |

**Assetto Corsa Competizione** (live Quick Race at Nürburgring, cockpit of an AI car, 72 Hz). This is
by far the heaviest of the three: even at ACC's maximum resolution on Epic, it's 19 fps.

| scale (per eye) | settings | AI cars | fps | full rate |
|---|---|---|---|---|
| 0.727 (1280×1440, ACC max) | epic (stock) | 31 | 18.8 | 0 % |
| 0.727 | low,lean | 31 | 24.6 | 0 % |
| 0.5 (880×990) | low,lean | 31 | 36.4 | half rate |
| 0.4 (704×792) | low,lean,cars12,ue,fxaa | 31 | 67.8–72.0 | 96–100 % (4 runs) |
| 0.5 | low,lean,ai8,cars12,ue,fxaa | 8 | 64.2 | 91 % |
| 0.6 (1056×1188) | low,lean,ai8,cars12,ue,fxaa | 8 | 53.8 | 74 % |
| 0.45 → 0.75 | low,lean,ai8,cars12,ue,fxaa + layer FSR | 8 | 71.5 | 99.5 % |
| 0.5 → 0.75 | low,lean,ai8,cars12,ue,fxaa + layer FSR | 8 | 70.1 | 98 % |
| **0.727, ACC FSR quality (renders ~0.49)** | **low,lean,ai8,cars12,ue,fxaa,fsrqual** | 8 | **69.4–70.6** | **97.5–98.7 %** (3 runs) |
| 0.727, ACC FSR balanced (~0.43) | low,lean,ai8,cars12,ue,fxaa,fsrbal | 8 | 59.4 | 84 % |

Rows with 31 AI were measured before `ai*` worked: ACC ignores the Quick Race `opponentCount` and uses
the top-level `globalOpponentCount`, so those runs had a full grid whatever was asked for. With a full
grid the game was partly CPU-limited; with 8 AI it is GPU-limited from about 0.5 up, which is where
upscaling pays off. ACC's own FSR is the one to use for real play: it is a game setting (no layer needed),
and the HUD stays at full resolution. TAA was the single biggest cost after resolution.

**Assetto Corsa** (built-in benchmark replay, Spa, cockpit of a GT3 car in traffic, 72 Hz, AC's default
settings unless noted; Arc B390). Vanilla AC is light; CSP 0.3.1 costs about a fifth of the resolution.

| scale (per eye) | vanilla | with CSP 0.3.1 |
|---|---|---|
| 1.0 (1760×1980) | 68.4 fps, 96.7 % | 35–36 fps, 46–48 % (2 runs) |
| 1.0, `low` | 72.0 fps, 100 % | 58.9 fps, 88.8 % |
| 0.92 | | 54.9 fps, 84.3 % |
| **0.85 (1495×1682)** | 71.9 fps, 99.9 % | **72.0 fps, 100 %** |
| 0.727 (1280×1440) | 72.0 fps, 100 % | 72.0 fps, 100 % |

**Assetto Corsa, traffic server** (Shutoko, 75 AI cars at density 1, own car moving at 75 km/h along the
expressway, CSP 0.3.1, 72 Hz, 45 s; base = `srp,mirror,low,nomirror,staticrefl,shadow512,nosmoke`).
Here AC is mostly CPU-bound: the GPU sits at 70–80 % while frames miss.

| scale / extra tweaks | fps, at full rate |
|---|---|
| 0.6 | 33–38 fps, 34–48 % |
| 0.6, traffic off / density 0.4 | 34.2 / 35.0 fps (traffic barely matters) |
| 0.6 `shortlod` | 42.0 fps, 58.6 % |
| 0.6 `cputweaks` / `world0` | 39.8 / 38.6 fps (noise) |
| 0.5 `shortlod,cputweaks,world0,csplite` | 55.2 / 54.9 fps, 83 % (2 runs) |
| 0.45, same without `cputweaks,world0` | 52.3 fps, 79.5 % |
| 0.5 …`,shortlod2` | 57.0 fps, 83.4 % |
| **0.5 …`,shortlod2,fewcars`** | **61.1 / 63.0 fps, 91–93 %** (firmware `performance` profile: 60.7) |
| 0.55, same | 45.8 fps, 57.8 % |

Draw distance (LODs and far plane) is what pays off; the remaining late frames cluster in the last
~15 s of the route.

With CSP just over budget the frames don't degrade gradually: they fall into a repeating 3-frames-late,
3-on-time pattern, which is why 0.92 and 1.0 drop so far.

Single runs vary by a few percent (a repeat of Skyrim 90 Hz / 0.9 gave 92.7 %), so leave some margin.

Findings along the way:
- vrperfkit's FSR does nothing under DXVK (its log: "Mod features are currently not supported on Vulkan
  output"); only its resolution drop applies.
- Fallout 4 VR ignores most `[Display]` keys in `Fallout4Custom.ini`; they have to go in `Fallout4Prefs.ini`.
  Three shadow keys (`iDirShadowSplits=1`, `uiShadowFilter`, `iMaxFocusShadows`) in Prefs crash the game.
- Skyrim VR's `fRenderTargetSizeMultiplier` scales pixel count, not each axis.
- ACC's menus need a quirk handled: when no tile is highlighted, the first d-pad press only reveals the
  focus, and holding a direction for 0.3 s already triggers key repeat.
- On Intel GPUs, raising the GPU's minimum clock (`/sys/class/drm/card*/device/tile0/gt0/freq0/min_freq`,
  root) stops it from down-clocking between VR frames and was worth more than any setting.

## Caveats

- The simulated headset has no encoder: streaming to a Quest (WiVRn, ALVR) adds encode work on top.
- Games that need SteamVR-only features, or that check for a specific headset, may not run on OpenComposite.
- Flatpak Steam isn't supported (Proton runs inside the Flatpak sandbox).

## License

MIT (see `LICENSE`). FSR 1 headers © AMD, MIT (see `THIRD_PARTY.md`).

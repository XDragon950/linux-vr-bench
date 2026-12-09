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
scaling, ini tweak groups). Any other Proton OpenVR game works in `generic` mode.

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
| `--watch N`, `--fsr-dump F` | with `--fsr`: save a small view image every N s / full images at frame F |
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
| `XRBENCH_FSR_DUMP` / `XRBENCH_FSR_DUMP_EVERY` | write PPM images at a frame / every N frames |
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

Single runs vary by a few percent (a repeat of Skyrim 90 Hz / 0.9 gave 92.7 %), so leave some margin.

Findings along the way:
- vrperfkit's FSR does nothing under DXVK (its log: "Mod features are currently not supported on Vulkan
  output"); only its resolution drop applies.
- Fallout 4 VR ignores most `[Display]` keys in `Fallout4Custom.ini`; they have to go in `Fallout4Prefs.ini`.
  Three shadow keys (`iDirShadowSplits=1`, `uiShadowFilter`, `iMaxFocusShadows`) in Prefs crash the game.
- Skyrim VR's `fRenderTargetSizeMultiplier` scales pixel count, not each axis.
- On Intel GPUs, raising the GPU's minimum clock (`/sys/class/drm/card*/device/tile0/gt0/freq0/min_freq`,
  root) stops it from down-clocking between VR frames and was worth more than any setting.

## Caveats

- The simulated headset has no encoder: streaming to a Quest (WiVRn, ALVR) adds encode work on top.
- Games that need SteamVR-only features, or that check for a specific headset, may not run on OpenComposite.
- Flatpak Steam isn't supported (Proton runs inside the Flatpak sandbox).

## License

MIT (see `LICENSE`). FSR 1 headers © AMD, MIT (see `THIRD_PARTY.md`).

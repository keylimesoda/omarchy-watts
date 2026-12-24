# Watts for Omarchy

[![Built for Omarchy: Plugin](https://raw.githubusercontent.com/tcballard/omarchy-badges/4efe66ad2c5ebc9ed46b32858be1ff89ad5ae525/badges/v1/omarchy-plugin.svg)](https://github.com/tcballard/omarchy-badges)
[![Compatible with Omarchy 4.x](https://raw.githubusercontent.com/tcballard/omarchy-badges/4efe66ad2c5ebc9ed46b32858be1ff89ad5ae525/badges/v1/compatibility/omarchy-4.x.svg)](https://github.com/tcballard/omarchy-badges)

An always-visible battery discharge wattage meter and two-minute sparkline for the [Omarchy](https://omarchy.org/) status bar, paired with a composable suite of single-purpose Linux laptop battery tools, an interactive TUI wizard (`omarchy-watts-tune`), and an opt-in AI agent skill (`battery-efficiency`).

![Watts bar widget showing 5.8 W live discharge and a two-minute sparkline](docs/preview.png)

*Live discharge wattage, two-minute rolling sparkline, and a dotted 5 W reference line (shown in the Turbo Pascal theme).*

---

## Quick Start

### 1. Install the Watts bar widget

`manifest.json` lives at the repository root, so Omarchy validates and installs the plugin directly:

```bash
omarchy plugin add https://github.com/keylimesoda/omarchy-watts.git --enable
```

Manage it later with the standard Omarchy CLI:

```bash
omarchy plugin update omarchy-watts     # pull updates
omarchy plugin disable omarchy-watts    # hide without removing
omarchy plugin remove omarchy-watts     # uninstall
```

### 2. Optimize your laptop out of the box (Interactive Wizard or Single-Purpose CLI)

No AI agent required—optionally add `omarchy-watts-tune` to `~/.local/bin` and launch the interactive wizard (uses `gum` automatically if installed, or clean terminal prompts):

```bash
~/.config/omarchy/plugins/omarchy-watts/omarchy-watts-tune install-cli
omarchy-watts-tune
```

Or invoke any single-purpose tool directly:

```bash
omarchy-watts-tune doctor                    # 8-second zero-root triage (works on AC or battery)
omarchy-watts-tune themes                    # rank installed Omarchy themes for OLED vs. IPS power
omarchy-watts-tune display --inspect         # instant backlight, keyboard LED & ambient light sensor check
omarchy-watts-tune display                   # sweep brightness steps to find your panel's efficiency knee
omarchy-watts-tune visuals                   # measure Hyprland blur/animations/shadows/VFR one at a time
omarchy-watts-tune tune list                 # inspect safe reversible fixes
omarchy-watts-tune tune apply wifi-powersave omarchy-idle idle-dim-service
omarchy-watts-tune tune revert --all         # exact transactional rollback of any/all applied tweaks
omarchy-watts-tune doctor --share            # redacted Markdown hardware card for sharing
```

### 3. Optional: Install the AI Agent Skill (`battery-efficiency`)

Omarchy plugins intentionally do not run install hooks or silently modify agent configs. Install the bundled `battery-efficiency` skill explicitly whenever you want an AI coding agent (Codex, Claude Code, Antigravity, Gemini CLI, etc.) to drive deeper tuning sessions:

```bash
~/.config/omarchy/plugins/omarchy-watts/install-skill.sh
```

- Symlinks `skills/battery-efficiency` into `~/.agents/skills/` and any installed agent skill directories (`~/.claude/skills`, `~/.codex/skills`, `~/.gemini/config/skills`).
- Prefer a standalone copy? Run `install-skill.sh --copy`.
- Want to remove it? Run `install-skill.sh --uninstall`.

Then unplug AC power, open a new agent session, and ask:

> *"Audit my laptop's battery efficiency and see how low we can get idle and light-browsing draw."*

---

## Composable Single-Purpose Tools

Every capability lives in a small, zero-dependency Python 3 stdlib script under [`skills/battery-efficiency/scripts/`](skills/battery-efficiency/scripts/) with both human-readable output and `--json`, composed by `wizard.py` and `SKILL.md`:

| Tool | What it does | Root required? |
|---|---|---|
| **`doctor.py`** | 8-second triage grading `QUICK_WIN`, `ADVISORY`, `NEEDS_AUDIT`, and `PASS` across Wi-Fi, NVMe, Omarchy idle/plugins, Hyprland VFR/blur, AMD `amd_pstate`, NVIDIA/hybrid dGPU `D3cold`, stuck Bluetooth discovery & disconnected Wi-Fi scanning, VA-API drivers & `mpv` `hwdec`, cached `fwupdmgr` BIOS/EC/NVMe updates, OLED/IPS themes, hardware-class idle wattage targets, and busy background apps/orphaned services. Includes `--share` Markdown card. | No |
| **`tune.py`** | Transactional recipe engine (`list` / `plan` / `apply` / `status` / `revert --all`). Backs up original files and runtime state to `~/.local/state/omarchy-watts/applied.json` before every change. Enables battery-only auto-dim cleanly via `omarchy-watts` (or standalone `local.idle-dim`). | Only for `/etc` recipes |
| **`audit-display.py`** | Reversible brightness sweep (`15% → 100%` + optional DPMS screen-off and keyboard backlight sweep) mapping watts and estimated battery hours to find your display's efficiency knee. | No |
| **`audit-themes.py`** | Parses `colors.toml` across `/usr/share/omarchy/themes` and `~/.config/omarchy/themes`, scores linear luminance and OLED RGB subpixel power weighting, gives honest IPS vs. OLED advice, and supports reversible `--measure-live` A/B theme tests. | No |
| **`audit-visuals.py`** | Reversibly A/B tests Hyprland `blur`, `animations`, `shadow`, `misc:vfr`, and third-party Omarchy plugins one at a time, producing a "Keep vs. Cut" scorecard. | No |
| **`snapshot.py`** | Full raw hardware, per-policy CPU, GPU driver/runtime PM, panel, battery, and Omarchy JSON snapshot. | No |
| **`audit-phases.py`** | Controlled A/B Hyprland workspace isolation (active → empty → restored) and battery-only `--quiet` baseline sampling. | No |
| **`audit-collect.py`** | Opt-in read-only hardware collector: `turbostat`, `powertop --csv`, Intel `i915` (`intel_gpu_top`, `dmc`/`fbc`/`guc`/`huc`), Intel `xe` per-GT sysfs, AMD `amdgpu` sysfs/hwmon, Intel `pmc_core`, AMD `amd_pmc`, eDP PSR, and vendor BIOS power/sleep attributes (`/sys/class/firmware-attributes/`). | Opt-in (`sudo` / `pkexec`) |
| **`benchmark-workloads.py` & `audit-suspend.py`** | Repeatable fixed-workload joule/watt measurement and overnight before/after suspend & S0ix energy accounting (supporting both `energy_now` and `charge_now * voltage_now` batteries). | No |

---

## Hardware & Platform Support

Built on evidence from real ThinkPad X1 Nano (Intel i915 IPS) and Panther Lake (Intel Xe OLED) tuning sessions, extended with dedicated capability-based checks and reference guides for:

- **Intel (Tiger Lake / Alder / Meteor / Lunar / Panther Lake):** `i915` + `xe` per-GT telemetry, per-policy hybrid CPU inventory, `pmc_core` C-states/LTR, and `intel-lpmd` ([`intel-xe.md`](skills/battery-efficiency/references/intel-xe.md), [`intel-hybrid.md`](skills/battery-efficiency/references/intel-hybrid.md))
- **AMD Ryzen Mobile:** `amd_pstate` (`active`/`guided`), `amd_pmc` S0ix suspend residency, `amdgpu` busy/power/PSR/ABM ([`amd-ryzen.md`](skills/battery-efficiency/references/amd-ryzen.md))
- **Hybrid Graphics / NVIDIA Optimus:** PCI discrete GPU `D3cold` (`runtime_status`) checks, `AQ_DRM_DEVICES`, NVIDIA RTD3 params, and open `/dev/nvidia*` process holder detection ([`hybrid-gpu.md`](skills/battery-efficiency/references/hybrid-gpu.md))
- **OLED, IPS & High-Refresh / VRR Displays:** Conservative EDID panel classification, brightness knee profiling, Omarchy theme OLED subpixel scoring, and matched-content VRR testing ([`oled-vrr.md`](skills/battery-efficiency/references/oled-vrr.md))
- **Broad Battery Driver Compatibility:** Shared `battery.py` handles dual-battery ThinkPads, signed `current_now`/`power_now` (e.g., Apple Silicon `macsmc-battery`), `charge_now * voltage_now` fallback when `energy_now` is absent, and ignores `scope=Device` peripheral batteries.

---

## The Watts Bar Widget

Designed to stay out of the way and never become part of the battery drain itself:

- **Works across laptops:** auto-discovers all system batteries once at startup (`/sys/class/power_supply/*/uevent` where `type=Battery` and `scope != Device`), ignoring wireless mice/headsets, summing dual-battery ThinkPads, and handling signed `CURRENT_NOW` drivers.
- **Zero recurring subprocesses:** after startup discovery, polls sysfs once per second via Quickshell's native `FileView`—no background shell loops, no network, no continuous animation, no disk writes.
- **Smart redraws:** new sensor values paint immediately; unchanged readings advance the sparkline once per second.
- **Readable scale:** fixed 0–20 W range under normal loads (auto-expanding in 10 W steps on heavier draw) with a subtle dotted **5 W reference line**, theme-matched foreground ink, horizontal and vertical bar support, and visible gaps across suspend or AC transitions.
- **Click dropdown menu:** click the Watts widget in your bar to see 2-minute min/max/average watts, your live component-based **Efficiency Target** & expandable power budget breakdown, toggle **Auto-dim on battery** (dims your screen to 10% after 60 s idle on battery, pauses/restores automatically on AC, and still dims even when Stay Awake is on while respecting fullscreen media inhibitors), or launch the **Battery Optimizer** wizard in one click.
- **Honest AC state:** displays `AC` while plugged in because battery discharge cannot measure total wall consumption.

> **Sensor lag tip:** Many laptop embedded controllers refresh their battery power register every 5–10 seconds even when polled faster. Wait 25–30 seconds for each experiment to settle before judging the result.

---

## Development & Tests

Run the hardware-independent regression test suite:

```bash
python3 -m unittest discover -s skills/battery-efficiency/tests -v
```

## Requirements

- **Watts widget:** Omarchy 4 / Quattro with the Quickshell plugin system
- **Battery Efficiency tools & skill:** Python 3.11+ (stdlib only); optional `gum` (TUI menus), `brightnessctl` (display/keyboard sweeps & `idle-dim`), `edid-decode` (panel model), `vainfo` (VA-API check), and `powertop` / `turbostat` / `intel-gpu-tools` for opt-in deep profiling

## License

[MIT](LICENSE)

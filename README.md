# Watts for Omarchy

[![Built for Omarchy: Plugin](https://raw.githubusercontent.com/tcballard/omarchy-badges/4efe66ad2c5ebc9ed46b32858be1ff89ad5ae525/badges/v1/omarchy-plugin.svg)](https://github.com/tcballard/omarchy-badges)
[![Compatible with Omarchy 4.x](https://raw.githubusercontent.com/tcballard/omarchy-badges/4efe66ad2c5ebc9ed46b32858be1ff89ad5ae525/badges/v1/compatibility/omarchy-4.x.svg)](https://github.com/tcballard/omarchy-badges)

An always-visible battery discharge wattage meter and two-minute sparkline for the [Omarchy](https://omarchy.org/) status bar, paired with an opt-in AI agent skill (`battery-efficiency`) and read-only diagnostic scripts for replicating systematic Linux laptop battery tuning.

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

### 2. Install the Battery Efficiency skill (opt-in)

Omarchy plugins intentionally do not run install hooks or silently modify agent configs. Install the bundled `battery-efficiency` skill explicitly whenever you want an AI coding agent (Codex, Claude Code, Antigravity, Gemini CLI, etc.) to walk you through tuning a laptop:

```bash
~/.config/omarchy/plugins/omarchy-watts/install-skill.sh
```

- Symlinks `skills/battery-efficiency` into `~/.agents/skills/` and any installed agent skill directories (`~/.claude/skills`, `~/.codex/skills`, `~/.gemini/config/skills`).
- Prefer a standalone copy? Run `install-skill.sh --copy`.
- Want to remove it? Run `install-skill.sh --uninstall`.

### 3. Audit a laptop on battery

Unplug AC power, open a new session in your coding agent, and ask:

> *"Audit my laptop's battery efficiency and see how low we can get idle and light-browsing draw."*

The skill will guide you step-by-step—starting with zero-root checks, isolating visible rendering from background wakeups, optionally profiling with `turbostat` / `powertop` / GPU residency, testing changes reversibly one at a time, and persisting only verified wins.

---

## The Watts Bar Widget

Designed to stay out of the way and never become part of the battery drain itself:

- **Works across laptops:** auto-discovers all system batteries once at startup (`/sys/class/power_supply/*/uevent` where `type=Battery` and `scope != Device`), ignoring wireless mice/headsets, summing dual-battery ThinkPads, and handling signed `CURRENT_NOW` drivers.
- **Zero recurring subprocesses:** after startup discovery, polls sysfs every 250 ms via Quickshell's native `FileView`—no background shell loops, no network, no continuous animation, no disk writes.
- **Smart redraws:** new sensor values paint immediately; unchanged readings advance the sparkline once per second.
- **Readable scale:** fixed 0–20 W range under normal loads (auto-expanding in 10 W steps on heavier draw) with a subtle dotted **5 W reference line**, theme-matched foreground ink, horizontal and vertical bar support, and visible gaps across suspend or AC transitions.
- **Honest AC state:** displays `AC` while plugged in because battery discharge cannot measure total wall consumption.

> **Sensor lag tip:** Many laptop embedded controllers refresh their battery power register every 5–10 seconds even when polled faster. Wait 20–30 seconds for each experiment to settle before judging the result.

---

## The Battery Efficiency Skill

Distilled from a real ThinkPad X1 Nano (i5-1130G7, Omarchy / Hyprland) tuning session that cut idle and light-use draw from **~12 W (~4 h)** down to **~3.6 W (~8+ h)** without giving up the desktop theme:

| Phase | What it does | Requires root? |
|---|---|---|
| **1. Hardware & Policy Snapshot** | Runs `scripts/snapshot.py` to check laptop/panel model (IPS vs. OLED), battery health, power profile, governor/EPP, Wi-Fi `power_save`, NVMe/audio PM, measured delta CPU, and Omarchy plugins/services. | No |
| **2. Workspace A/B Isolation** | Runs `scripts/audit-phases.py` (visible windows → temporary empty Hyprland workspace → restored) to separate compositor/TUI/overlay rendering from background drain. | No |
| **3. Deep Hardware Audit** | Optional `scripts/audit-collect.py` running read-only `turbostat`, `powertop --csv`, Intel `intel_gpu_top` (i915) or per-GT Xe sysfs or AMD GPU sysfs, and `pmc_core` C-state/LTR counters. | Opt-in (`sudo` / `pkexec`) |
| **4. Reversible Tuning & Persistence** | Tests candidates one at a time and persists only approved wins using [`references/recipes.md`](skills/battery-efficiency/references/recipes.md). Never runs blind `powertop --auto-tune`. | Per approved fix |
| **5. Durability & Quiet Floor Check** | Verifies every setting survives reconnect/reboot and prompts for a quiet baseline check *after* the agent turn ends (eliminating the agent TUI's own observer effect). | No |

### Included recipes ([`references/recipes.md`](skills/battery-efficiency/references/recipes.md))

- **Wi-Fi power saving** via NetworkManager (`wifi.powersave=3`) so reconnects don't revert it
- **NVMe PCI runtime PM** via device-specific udev rules (explained separately from NVMe APST)
- **Omarchy display & idle strategy:** disabling animated screensavers, tightening lock timers, plus a generalized `idle-dim` Omarchy service plugin recipe (auto-detecting `intel_backlight`, `amdgpu_bl*`, etc., and respecting Wayland idle inhibitors + Omarchy Stay Awake)
- **Auditing animated bar widgets, cursor overlays, browser wakeup tabs, and unused user services**
- **Optional NMI watchdog tuning** with explicit tradeoffs

---

## Panther Lake and modern OLED laptops

The skill now inventories the actual GPU driver and hybrid CPU policies, detects power-management services, supports battery-only quiet sampling and longer repeated A/B/A tests, and includes separate Xe, hybrid Intel and OLED/VRR experiment guides. Optional workload and suspend scripts capture whole-battery energy; no new policy is enabled automatically. Use the same workload and display settings on factory Fedora and Omarchy. Run hardware-independent tests with `python3 -m unittest discover -s skills/battery-efficiency/tests -v`.

## Requirements

- **Watts widget:** Omarchy 4 / Quattro with the Quickshell plugin system
- **Battery Efficiency skill:** Python 3 (stdlib only) for baseline & phase scripts; optional `powertop`, `turbostat`, and `intel-gpu-tools` (Intel GPUs) for deep hardware profiling

## License

[MIT](LICENSE)

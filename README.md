# omarchy-watts

An always-visible battery wattage meter + sparkline bar widget for [Omarchy](https://omarchy.org/), paired with a repeatable AI agent skill (`battery-efficiency`) and read-only diagnostic scripts for tuning Linux laptop battery life.

## What's included

1. **Watts bar widget (`ric.watts`)** — lightweight Quickshell `BarWidget` showing live battery discharge watts and a two-minute rolling sparkline right in your Omarchy status bar.
2. **Battery Efficiency agent skill (`skills/battery-efficiency/`)** — a structured, evidence-first workflow that walks an AI agent (Codex, Claude Code, Antigravity, Gemini CLI, etc.) through measuring baselines, isolating rendering vs. hardware drain, testing reversible changes one at a time, and persisting only verified wins.
3. **Read-only diagnostic scripts (`skills/battery-efficiency/scripts/`)** — vendor-aware Python helpers for zero-root triage, controlled Hyprland workspace A/B testing, and deep `turbostat` / `powertop` / GPU / C-state collection.

---

## 1. Install the Watts bar widget

Because `manifest.json` sits at the repository root, Omarchy installs and validates the plugin directly:

```bash
omarchy plugin add https://github.com/keylimesoda/omarchy-watts.git --enable
```

Disable or remove later with:

```bash
omarchy plugin disable ric.watts
omarchy plugin remove ric.watts
```

### How the widget works

- **Auto-detects system batteries** once at startup (`/sys/class/power_supply/*/uevent` where `type=Battery` and `scope != Device`, so peripheral mice/headphones are ignored and multi-battery laptops sum cleanly).
- **Zero recurring subprocesses:** after startup discovery, it reads sysfs every 250 ms via native Quickshell `FileView` — no polling commands, no network, no continuous animation, no disk writes.
- **Responsive without wasted redraws:** new measurements paint immediately; unchanged readings advance the sparkline once per second.
- **Readable at a glance:** 0–20 W base scale (auto-expanding in 10 W steps under heavy load) with a dotted **5 W reference line**, theme-matched colors, horizontal and vertical bar layouts, and visible gaps across suspend or AC transitions.
- **Honest AC behavior:** displays `AC` while plugged in because battery discharge cannot measure total laptop wall draw. History lives in memory for the shell session.

> **Note on sensor lag:** Many laptop embedded controllers refresh their battery power register every few seconds (commonly 5–10 s) even when Linux reads it faster. Give each tuning experiment 20–30 seconds to settle before drawing conclusions.

---

## 2. Install the Battery Efficiency skill (opt-in)

Omarchy plugins intentionally do not run install hooks or silently modify agent configs. Install the skill explicitly after adding the plugin:

```bash
~/.config/omarchy/plugins/ric.watts/install-skill.sh
```

Or from a local clone of this repo:

```bash
./install-skill.sh
```

This symlinks `skills/battery-efficiency` into `~/.agents/skills/` and any installed agent skill directories (`~/.claude/skills`, `~/.codex/skills`, `~/.gemini/config/skills`). Pass `--copy` to copy instead of symlinking, or `--uninstall` to remove it cleanly.

Once installed, open your coding agent on battery power and say something like:

> "Audit my laptop's battery efficiency and see how low we can get idle and light-browsing draw."

---

## What the skill covers

Distilled from a real ThinkPad X1 Nano tuning session that cut idle/light draw from ~12 W (~4 h) down to ~3.6 W (~8+ h) without giving up the desktop aesthetic:

- **Hardware reality check first:** panel type (IPS vs. OLED), battery health, ACPI `platform_profile`, CPU governor & EPP, and realistic watt targets for your specific hardware class.
- **Observer-effect awareness:** accounts for the CPU/GPU cost of the coding agent terminal itself (and Hyprland redrawing it) so you don't chase phantom drain.
- **Controlled A/B phases:** temporarily switches to an empty Hyprland workspace and back to separate visible compositor/app rendering from background wakeups and platform sleep blockers.
- **Honest hardware profiling:** combines `turbostat`, `powertop --csv`, GPU residency (`intel_gpu_top` or AMD sysfs), and Intel `pmc_core` C-state/LTR counters—explicitly rejecting blind `powertop --auto-tune`.
- **Reversible, durable recipes (`references/recipes.md`):**
  - Wi-Fi power saving via NetworkManager (`wifi.powersave=3`)
  - NVMe PCI runtime PM via device-specific udev rules (distinct from NVMe APST)
  - Idle display strategy: disabling animated screensavers, tighter lock timers, plus a generalized Omarchy `idle-dim` service recipe (auto-detecting `intel_backlight`, `amdgpu_bl*`, etc., and respecting Wayland idle inhibitors + Omarchy Stay Awake)
  - Auditing animated bar widgets, cursor overlays, browser wakeup tabs, and unused user services
  - Optional NMI watchdog tuning with explicit tradeoffs

---

## License

[MIT](LICENSE)

---
name: battery-efficiency
description: >
  Systematically audit and optimize Linux laptop battery life on Omarchy and Hyprland.
  Use when a user asks why battery is draining fast, wants lower idle or light-use wattage,
  wants to run a battery efficiency audit, or wants to replicate battery tuning on a new laptop.
  Triggers: battery drain, battery life, power draw, high watts, idle wattage, powertop,
  turbostat, C-states, RC6, laptop efficiency, battery audit, battery optimization, fan/heat on battery.
---

# Battery Efficiency Audit & Tuning

Work from evidence, not folklore. The goal is measurable, durable battery-life improvements that respect the user's comfort and aesthetic—not blindly flipping kernel knobs or degrading responsiveness.

Read the two reference guides next to this file as needed:
- [`references/measurement-caveats.md`](references/measurement-caveats.md) — sensor lag, observer effect, RAPL vs. battery sensors, PowerTOP caveats, IPS vs. OLED, Intel vs. AMD notes.
- [`references/recipes.md`](references/recipes.md) — reversible tests and durable persistence recipes (Wi-Fi powersave, NVMe runtime PM, NMI watchdog, Omarchy idle timers + generalized `idle-dim` service, compositor/service checks).

## Ground Rules

1. **Unplug before measuring.** Battery discharge sensors cannot measure total system draw while on AC power. Ask the user to unplug if currently on AC.
2. **Account for the observer effect.** Your own coding-agent TUI in a visible terminal (plus Hyprland redrawing it) commonly adds **1.5–2.5 W** (25–45% of a core and 15–20% GPU render activity). Even hidden, an active agent turn uses ~10% of a core. Never treat an active agent terminal as "quiet idle."
3. **Wait for sensor lag.** Many laptop embedded controllers update battery power registers every 5–10 seconds even when polled faster. Let each test settle for **20–30 seconds** before judging it.
4. **One variable at a time, reversibly.** Test changes individually and restore anything that shows no measurable benefit (for example, `decoration:dim_inactive` often saves ~0 W—verify before keeping a change).
5. **Never run `powertop --auto-tune` blindly.** PowerTOP's generic tunables can worsen CPU EPP compared to stock defaults and can break USB/TrackPoint/mouse input via aggressive autosuspend.
6. **Ask before installing packages or making persistent system changes.** Diagnosis reads; tuning requires explicit consent. Use `sudo` in an interactive terminal or `pkexec` when an agent cannot prompt in a terminal.
7. **Always leave the system clean.** Restore workspaces, temporary Hyprland options, and test toggles in `finally` blocks or explicit cleanup steps.

---

## Workflow

### Phase 1 — Hardware Reality Check & Zero-Root Baseline

Run the read-only snapshot script first (no root required):

```bash
python3 <skill-dir>/scripts/snapshot.py --seconds 12
```

From its output, establish:
- **Hardware & panel type:** laptop model, CPU/GPU vendor, and whether the display is **IPS LCD or OLED**. On IPS LCD, lowering backlight brightness is what saves power (dark themes do not save backlight watts unless they let the user comfortably lower brightness). On OLED, dark surfaces and lower brightness both help.
- **Battery health & baseline:** design vs. full capacity, cycle count, current discharge watts, screen brightness %, and keyboard backlight level.
- **Existing power policies:** `powerprofilesctl`, ACPI `platform_profile`, CPU governor, `energy_performance_preference` (EPP). Confirm whether the machine is already in `power-saver` / `low-power` / `power` EPP before chasing CPU governors.
- **Quick wins already visible without root:**
  - Wi-Fi `power_save` state (`off` is a very common 1–2 W leak).
  - NVMe PCI runtime PM policy (`on` vs. `auto`) and audio runtime PM status.
  - Top processes by **measured delta CPU** (not stale `ps %cpu`).
  - Enabled Omarchy shell plugins/widgets (`~/.config/omarchy/shell.json`) and running user services (`systemctl --user --type=service --state=running`).
- **Realistic target:** set honest expectations for the laptop's hardware class (e.g., an ultrabook with low-power IPS typically lands around 3–4.5 W quiet idle and ~5 W light browsing at indoor brightness; a workstation or high-refresh OLED will differ).

### Phase 2 — Controlled Workspace & Rendering Isolation

Before blaming the kernel or hardware, separate **visible rendering** from **background/platform drain** using a brief, reversible A/B workspace test:

```bash
python3 <skill-dir>/scripts/audit-phases.py \
  --out ~/.local/state/battery-audit/quick-$(date +%Y%m%d-%H%M%S) \
  --active-secs 20 --empty-secs 25 --restored-secs 15
```

This records battery watts and delta CPU on the current workspace, switches temporarily to a fresh empty Hyprland workspace (hiding windows while leaving apps and the bar running), and restores the original workspace.

Interpret the delta:
- **Big drop (>1 W) on empty workspace:** visible rendering is a major contributor—check animated cursor/particle overlays (e.g., Plume), terminal TUI redraws, animated browser tabs, or compositor effects.
- **Still high on empty workspace:** look at animated bar widgets (e.g., Running Cat, visualizers), background browser GPU/renderer processes, unused background services (e.g., dictation/OSD daemons), Wi-Fi/NVMe/hardware sleep blockers, or deep C-state blockers.

If suspecting a specific Hyprland visual effect (`dim_inactive`, blur, transparency, animations), test it **on its own** (baseline → disable via `hyprctl` → measure 20–30 s → restore → measure) and keep it enabled if it saves no measurable watts.

### Phase 3 — Deep Hardware Profiling (Opt-In Privileged Collection)

When Phase 1–2 leave meaningful unexplained draw, explain what hardware counters are missing (CPU package watts, GPU RC6/busy residency, deep package C-states C8/C10, PowerTOP wakeup breakdown) and offer to install any missing diagnostic packages:
- Arch / Omarchy: `omarchy pkg add powertop turbostat` (plus `intel-gpu-tools` on Intel GPUs).

Run synchronized read-only collection (collector as root + phase runner as user):

```bash
OUT="$HOME/.local/state/battery-audit/run-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$OUT"
# Start privileged read-only collector in background (use sudo in terminal, pkexec from agent):
pkexec python3 <skill-dir>/scripts/audit-collect.py --out "$OUT" --duration 70 &
# Synchronize workspace phases with the collector:
python3 <skill-dir>/scripts/audit-phases.py --out "$OUT" --ready-file "$OUT/ready" \
  --active-secs 20 --empty-secs 30 --restored-secs 20
wait
```

Inspect the artifacts in `$OUT/`:
- `turbostat.tsv`: compare `PkgWatt`, `CorWatt`, `GFXWatt`, `Busy%`, `GFX%rc6`, `Pkg%pc8`, `Pk%pc10` across active vs. empty phases.
  - Note: RAPL `PkgWatt`/`SysWatt` and battery `power_now` measure different domains—never treat them as interchangeable.
- `gpu.json` or `amd_gpu.jsonl`: compositor/GPU render busy % and RC6 sleep %.
- `powertop.csv`: top wakeup sources (process/IRQ wakeups/sec) and device status. Remember: wakeups are event counts, not calibrated watt attribution.
- `package_cstate_show`, `ltr_show`, `substate_residencies` (Intel `pmc_core`): check whether any PCIe/SoC device is holding LTR and blocking deep package C-states. Note that zero C10 during a short active-agent run does not prove C10 is permanently broken if lifetime C10 counters are non-zero.
- `panel-self-refresh.txt` (Intel eDP PSR): note whether PSR is active.

### Phase 4 — Ranked Reversible Experiments & Durable Persistence

Present a crisp table of findings and ranked candidates, then apply only what the user approves—testing each reversibly where practical and persisting cleanly. See [`references/recipes.md`](references/recipes.md) for exact commands and rollback steps:

1. **Display brightness & idle management** (often the largest everyday win):
   - Comfortable indoor brightness; keyboard backlight off when unneeded.
   - Disable animated screensaver (`idle.screensaver: 0` in `~/.config/omarchy/shell.json`) and shorten `idle.lock` (e.g., 180 s).
   - Optionally install the generalized `idle-dim` Omarchy service plugin (dims backlight to 10% after 60 s idle, restores on input, respects Wayland idle inhibitors and Omarchy Stay Awake).
2. **Wi-Fi power saving**:
   - Test with `iw dev <iface> set power_save on`; persist via `/etc/NetworkManager/conf.d/zz-wifi-powersave.conf` (`wifi.powersave=3`) so NetworkManager/Omarchy reconnects do not revert it. Verify connection stability.
3. **Animated overlays, bar widgets & unused user services**:
   - Identify animated bar widgets, cursor shaders/trails, and unused background services (e.g., voice dictation OSD) from `shell.json`, `omarchy plugin list`, and `systemctl --user`.
   - Disable or uninstall only with user approval.
4. **Browser wakeups**:
   - Flag high-wakeup browser GPU/renderer processes and suggest enabling Sleeping Tabs / Energy Saver or closing/suspending noisy tabs.
5. **NVMe PCI runtime PM**:
   - Check PCI `power/control` (`on` → `auto`) and persist via a device-specific udev rule matching exact PCI vendor/device ID. Clarify that PCI runtime PM is separate from NVMe APST and that `runtime_status` staying `active` under live I/O does not mean APST is broken.
6. **NMI watchdog & low-priority kernel tunables**:
   - Offer `kernel.nmi_watchdog = 0` via `/etc/sysctl.d/zz-power-saving.conf` only as a lower-priority opt-in, explaining that it disables hard-lockup detection.

### Phase 5 — Durability Verification & True Quiet Baseline

After applying approved changes:
1. **Verify durability**: confirm live runtime state matches saved config files (`/etc/NetworkManager/conf.d/...`, `/etc/udev/rules.d/...`, `/etc/sysctl.d/...`, `systemctl --user is-enabled`, `~/.config/omarchy/shell.json`).
2. **Save a short audit summary** in `~/.local/state/battery-audit/summary.md` listing measurements, what was tested and rejected, what was persisted, and how to revert each change.
3. **Prompt for a true quiet check**: remind the user that this agent session itself uses CPU/GPU while running—have them watch their **Watts** bar widget for 30–60 seconds on a quiet desktop *after this turn finishes* to see their real idle floor.
4. **Know when to stop**: once the GPU is sleeping ~95%+ on an empty workspace, Wi-Fi/NVMe/audio PM are healthy, and idle draw is near the hardware's realistic floor, stop chasing arbitrary kernel tweaks for uncertain tenths of a watt.

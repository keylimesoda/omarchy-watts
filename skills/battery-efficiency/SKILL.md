---
name: battery-efficiency
description: >
  Systematically audit and optimize Linux laptop battery life on Omarchy and Hyprland.
  Use when a user asks why battery is draining fast, wants lower idle or light-use wattage,
  wants to run a battery efficiency audit, wants display/brightness or Omarchy theme power
  recommendations, or wants to replicate battery tuning on a new laptop.
  Triggers: battery drain, battery life, power draw, high watts, idle wattage, powertop,
  turbostat, C-states, RC6, laptop efficiency, battery audit, battery optimization, fan/heat on battery,
  brightness curve, OLED theme power, dGPU drain.
---

# Battery Efficiency Audit & Tuning

Work from evidence, not folklore. The goal is measurable, durable battery-life improvements that respect the user's comfort and aesthetic—not blindly flipping kernel knobs or degrading responsiveness.

Prefer the small, single-purpose scripts in `scripts/` (and compose them) over hand-transcribing shell snippets:
- `scripts/doctor.py` — 8-second zero-root triage (`QUICK_WIN` / `ADVISORY` / `NEEDS_AUDIT` / `PASS`) + redacted `--share` Markdown card.
- `scripts/tune.py` — transactional, reversible recipe applier (`list` / `plan` / `apply` / `status` / `revert --all`) with automatic pre-change backups in `~/.local/state/omarchy-watts/`.
- `scripts/audit-display.py` — brightness watts-vs-percent sweep (efficiency knee + hours gained) & keyboard backlight sweep.
- `scripts/audit-themes.py` — Omarchy theme OLED/IPS power auditor (`colors.toml` luminance + blue-subpixel score) & reversible live theme A/B test.
- `scripts/audit-visuals.py` — Hyprland visual budget (`blur`, `animations`, `shadow`, `vfr`) & third-party Omarchy plugin tax A/B profiler.
- `scripts/snapshot.py` — full raw zero-root hardware/platform JSON snapshot.
- `scripts/audit-phases.py` — controlled Hyprland workspace A/B rendering isolation & quiet-mode baseline.
- `scripts/audit-collect.py` — opt-in privileged read-only hardware collector (`turbostat`, `powertop --csv`, i915/Xe/AMD GPU telemetry, Intel `pmc_core`, AMD `amd_pmc`, eDP PSR).
- `scripts/benchmark-workloads.py` & `scripts/audit-suspend.py` — repeatable workload energy & overnight suspend/S0ix accounting.
- `scripts/wizard.py` (or repo-root `omarchy-watts-tune`) — interactive TUI composing all of the above for users outside an agent session.

Read the reference guides next to this file as needed:
- [`references/measurement-caveats.md`](references/measurement-caveats.md) — sensor lag, observer effect, RAPL vs. battery sensors, PowerTOP caveats, IPS vs. OLED, Intel vs. AMD notes.
- [`references/recipes.md`](references/recipes.md) — exact manual/rollback details for every persisted fix.
- [`references/intel-xe.md`](references/intel-xe.md) — Xe per-GT telemetry and reversible frequency experiments.
- [`references/intel-hybrid.md`](references/intel-hybrid.md) — per-policy CPU inventory, LPMD and power-service ownership.
- [`references/amd-ryzen.md`](references/amd-ryzen.md) — `amd_pstate`, `amd_pmc` S0ix, and `amdgpu` PSR/ABM guidance.
- [`references/hybrid-gpu.md`](references/hybrid-gpu.md) — NVIDIA Optimus / discrete GPU `D3cold` audits and `AQ_DRM_DEVICES`.
- [`references/oled-vrr.md`](references/oled-vrr.md) — isolating brightness, APL content, refresh rate, and VRR.

## Ground Rules

1. **Unplug before measuring live watts.** Static config triage (`doctor.py`, `audit-themes.py`, `audit-display.py --inspect`) works on AC, but live discharge sensors cannot measure total wall draw while plugged in. Ask the user to unplug before live measurements.
2. **Account for the observer effect.** Your own coding-agent TUI in a visible terminal (plus Hyprland redrawing it) commonly adds **1.5–2.5 W** on ultrabooks (never assume Nano figures apply identically to Panther Lake or AMD). Never treat an active agent terminal as "quiet idle."
3. **Wait for sensor lag.** Many laptop ECs update battery power registers every 5–10 seconds. Use a separate **25–30 s settling window**, then sample for **35–60 s+**; repeat A/B/A when testing subtle changes.
4. **One variable at a time, reversibly.** Always capture exact initial state and restore on error or interruption (`finally` / `tune.py revert`). Never keep a visual or kernel change that shows no measurable benefit.
5. **Never run `powertop --auto-tune` blindly.** Generic tunables can worsen CPU EPP compared to `power-saver` and break USB/TrackPoint/mouse input via aggressive autosuspend.
6. **Ask before installing packages or making persistent system changes.** Always preview with `tune.py plan <recipes>` before `tune.py apply <recipes>`.
7. **Always leave the system clean.** Verify durability (`tune.py status`) and document exact rollback commands.

---

## Workflow

Before an OS migration, capture a factory-distro baseline (`snapshot.py`) and repeat with matching firmware, display settings, workloads, and ambient conditions on stock Omarchy.

### Phase 1 — Fast Triage (Zero-Root, ~10 Seconds)

Start with `doctor.py` to get an immediate graded view of hardware, panel type, battery health, live draw (when unplugged), and safe quick wins:

```bash
python3 <skill-dir>/scripts/doctor.py --seconds 10
```

(Need the full raw JSON for deeper inspection? Run `python3 <skill-dir>/scripts/snapshot.py --seconds 60`.)

Review what `doctor.py` surfaces immediately:
- **Platform & panel:** CPU/GPU vendor, hybrid dGPU `D3cold` status (a dGPU stuck `active` is a 5–15 W leak—consult [`references/hybrid-gpu.md`](references/hybrid-gpu.md) immediately), `amd_pstate` status on AMD ([`references/amd-ryzen.md`](references/amd-ryzen.md)), power-policy daemon conflicts, VA-API decode driver & `mpv` `hwdec` status (or verify H.264/HEVC/VP9/AV1 via `ffmpeg -hwaccel vaapi` when `vainfo` is absent), cached `fwupdmgr` BIOS/EC/NVMe firmware updates, and conservative IPS vs. OLED panel classification.
- **Radios & orphaned services:** Watch for Bluetooth stuck in `Discovering: yes` (blocks USB/xHCI autosuspend and triggers D-Bus wakeups across `wireplumber`/`quickshell` — e.g. `omarchy-quickshare.service` running after its bar plugin is disabled; idle Bluetooth with `Discovering: no` autosuspends cleanly and doesn't need to be powered off), or Wi-Fi powered on while disconnected (offline periodic SSID scans).
- **Tier-1 Quick Wins:** Wi-Fi `power_save` off, NVMe PCI runtime PM `on`, Omarchy animated screensaver enabled, missing `local.idle-dim` pre-lock dimmer, Hyprland `misc:vfr` disabled, or non-`power-saver` profile on battery.
- **Realistic expectations:** Frame results in **both Watts and real battery hours** using the laptop's actual `full_wh`.

If clear Tier-1 Quick Wins are present, preview them with `tune.py plan <ids...>` and offer to apply only what the user approves:

```bash
python3 <skill-dir>/scripts/tune.py plan wifi-powersave nvme-runtime-pm omarchy-idle idle-dim-service
# After explicit user approval:
python3 <skill-dir>/scripts/tune.py apply wifi-powersave nvme-runtime-pm omarchy-idle idle-dim-service
```

### Phase 2 — Display, Omarchy Themes & Hyprland Visual Budget (Zero-Root, Reversible)

Display and desktop rendering often represent 30–60% of laptop draw. Run the single-purpose tools relevant to the user's panel and desktop:

1. **Omarchy Theme & OLED/IPS Audit (instant, zero root):**
   ```bash
   python3 <skill-dir>/scripts/audit-themes.py
   ```
   - On **IPS LCD**: reassure the user that dark vs. light themes save ~0 W at matched brightness—keep any theme they love and focus on backlight brightness.
   - On **OLED** (or unknown): show the active theme's OLED Power Index (linear luminance + blue-subpixel weight) alongside the top efficient installed Omarchy themes, and optionally verify empirically with `--measure-live <theme-a> <theme-b>`.
2. **Display Brightness Curve & Keyboard LEDs (on battery):**
   ```bash
   python3 <skill-dir>/scripts/audit-display.py --steps 15,35,60,85,100 --keyboard
   ```
   Maps exact watts and estimated battery hours across brightness steps, locates the panel's efficiency knee, and always restores exact original brightness.
3. **Hyprland Visual Budget & Omarchy Plugin Tax (on battery):**
   ```bash
   python3 <skill-dir>/scripts/audit-visuals.py --effects blur,animations,shadow,vfr
   # Optional: test third-party Omarchy plugins one at a time
   python3 <skill-dir>/scripts/audit-visuals.py --plugins
   ```
   Produces a "Keep vs. Cut" scorecard so users keep free eye candy and trim only measurable hogs.

### Phase 3 — Workspace Rendering Isolation

If unexplained draw remains, separate **visible window rendering** from **background/platform drain** with a reversible A/B workspace test:

```bash
python3 <skill-dir>/scripts/audit-phases.py \
  --out ~/.local/state/battery-audit/quick-$(date +%Y%m%d-%H%M%S) \
  --active-secs 60 --empty-secs 60 --restored-secs 60 --settle-secs 30 --repeats 2
```

- **Big drop (>1 W) on empty workspace:** visible rendering (terminal TUI redraws, animated browser tabs, cursor overlays, blur during motion).
- **Still high on empty workspace:** animated bar widgets, background browser processes, unused user services, hardware sleep/dGPU/C-state blockers.

### Phase 4 — Deep Hardware Profiling (Opt-In Privileged Collection)

When Phases 1–3 leave unexplained draw, explain what hardware counters are missing and offer to install diagnostic packages (`omarchy pkg add powertop turbostat`, plus `intel-gpu-tools` on Intel i915/Xe):

```bash
OUT="$HOME/.local/state/battery-audit/run-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$OUT"
pkexec python3 <skill-dir>/scripts/audit-collect.py --out "$OUT" --duration 290 &
python3 <skill-dir>/scripts/audit-phases.py --out "$OUT" --ready-file "$OUT/ready" \
  --active-secs 60 --empty-secs 60 --restored-secs 60 --settle-secs 30
wait
```

Inspect `$OUT/`:
- `turbostat.tsv`: `PkgWatt`, `CorWatt`, `GFXWatt`, `Busy%`, `GFX%rc6`, `Pkg%pc8`, `Pk%pc10`. Never mix RAPL domains with battery `power_now`.
- `gpu.json` (i915), `xe_gpu.jsonl` (Xe per-GT residency/frequency), or `amd_gpu.jsonl` (AMD `gpu_busy_percent` + `hwmon` power).
- `powertop.csv`: separate post-window wakeup/device breakdown (event counts, not calibrated watts).
- `package_cstate_show.*` / `ltr_show.*` / `substate_residencies.*` (Intel `pmc_core` — if `PMC0:XHCI` shows non-zero Snoop LTR, check USB/Bluetooth discovery!), `amd_pmc_s0ix_stats.txt` / `amd_pmc_smu_fw_info.txt` (AMD), `panel-self-refresh.txt` / `amd-panel-self-refresh.txt`, `i915_{dmc_info,fbc_status,guc_info,huc_info}.txt`, and `bios_attributes.json` (vendor BIOS power/sleep settings via `/sys/class/firmware-attributes/`).

### Phase 5 — Durability Verification, Quiet Floor & Shareable Summary

1. **Verify durability** and document rollback:
   ```bash
   python3 <skill-dir>/scripts/tune.py status
   ```
   Remind the user any applied tweak can be undone cleanly via `tune.py revert <id>` or `tune.py revert --all`.
2. **Generate a redacted summary / hardware card:**
   ```bash
   python3 <skill-dir>/scripts/doctor.py --seconds 10 --share
   ```
   Save an audit summary to `~/.local/state/battery-audit/summary.md` listing measurements, what was tested/rejected, what was persisted, and how to revert.
3. **True quiet baseline check:** Remind the user that the agent session itself adds CPU/GPU draw—have them watch the **Watts** widget for 30–60 s on a quiet desktop *after the turn ends*, or run quiet mode with the agent hidden/closed:
   ```bash
   python3 <skill-dir>/scripts/audit-phases.py --out /tmp/battery-quiet --quiet --active-secs 120 --settle-secs 30
   ```
4. **Know when to stop:** Once GPU idle residency is healthy, dGPU (if any) enters `D3cold`, Wi-Fi/NVMe/idle timers are set, and draw is near the platform's realistic floor, stop chasing uncertain tenths of a watt.

### Phase 6 — Repeatable Workloads & Overnight Suspend

```bash
python3 <skill-dir>/scripts/benchmark-workloads.py --label desktop --seconds 180 --out desktop.json
python3 <skill-dir>/scripts/audit-suspend.py before --out overnight.json
# User suspends manually, unplugged, and resumes next morning.
python3 <skill-dir>/scripts/audit-suspend.py after --out overnight.json
```

`audit-suspend.py` supports both `energy_now` and `charge_now * voltage_now` batteries and reads Intel `pmc_core` or AMD `amd_pmc` S0ix residency when exposed. Report interval energy loss, elapsed/suspended time, and caveats (reboot invalidates comparison).

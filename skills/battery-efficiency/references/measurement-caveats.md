# Measurement Caveats & Hardware Realities

Keep these caveats front of mind during every audit so conclusions stay honest and reproducible across different laptops.

## 1. Battery Sensor Lag & `acpi/battery` Cache

- Linux's ACPI battery driver caches firmware reads (commonly `1000 ms` in `/sys/module/battery/parameters/cache_time`), **and** the laptop's embedded controller (EC) often refreshes its internal power measurement much more slowly—commonly every **5–10 seconds** (e.g., ~8 s on ThinkPad X1 Nano).
- Shortening software polling catches each firmware update sooner, but **cannot** reveal sub-second spikes if the EC updates slowly.
- **Rule:** Let each A/B phase settle for **20–30 seconds** and judge by settled/median values, not a single sample.

## 2. AC Power Cannot Measure System Draw

- `/sys/class/power_supply/BAT*/power_now` (or `current_now * voltage_now`) only measures power **leaving or entering the battery**.
- While plugged into AC, `power_now` is either `0` (full) or **charging rate**—never total wall consumption.
- Always run battery audits unplugged on battery power.

## 3. Signed Current / Power Conventions & Multi-Battery Laptops

- Most x86 ACPI drivers expose positive `POWER_SUPPLY_POWER_NOW` (in µW) or positive `POWER_SUPPLY_CURRENT_NOW` (µA) × `POWER_SUPPLY_VOLTAGE_NOW` (µV).
- Some drivers (e.g., Apple Silicon `macsmc-battery`, certain EC/AMD drivers) report **negative** current/power while discharging. Always take `abs(...)` only when `POWER_SUPPLY_STATUS == "Discharging"`.
- Peripheral devices (Logitech mice, Bluetooth headsets, styluses) can appear under `/sys/class/power_supply/` with `type=Battery` and `scope=Device`. Always exclude `scope=Device` and sum across all discharging system batteries (for dual-battery laptops like older ThinkPads).

## 4. RAPL `PkgWatt` / `SysWatt` vs. Battery `power_now`

- Intel/AMD RAPL (`turbostat`'s `PkgWatt`, `CorWatt`, `GFXWatt`, `SysWatt`/`PSys`) measures silicon/platform domains inside the SoC/motherboard—**not** the full battery discharge (which also includes display backlight, Wi-Fi, NVMe, fans, VRMs, and keyboard LEDs).
- Never subtract `PkgWatt` from `power_now` and claim the exact difference is "the screen," and never mix `SysWatt` and battery `power_now` in the same comparison column as if they were the same sensor.

## 5. Observer Effect (Active AI Agents & Profilers)

- An active coding-agent TUI updating a spinner or streaming text inside a terminal (Foot, Alacritty, Kitty, Ghostty) can easily cause **25–45% of a core** in the terminal + **15–20% GPU render activity** in Hyprland = **1.5–2.5 W** of extra draw.
- Even when hidden on another workspace, an active agent process itself can use ~10% of a core while orchestrating tools.
- `turbostat` and `intel_gpu_top` also add small polling overhead (~1–3% CPU).
- **Rule:** Use workspace A/B phases for relative comparisons, and always verify the final quiet idle floor on the Watts widget *after the agent turn ends*.

## 6. PowerTOP Wakeups & Tunables

- **Wakeups/sec are event counts, not watt attribution.** A process doing 50 tiny wakeups/sec can cost far less than a single GPU render loop or a bright backlight.
- **PowerTOP per-device watt estimates are uncalibrated** unless calibrated across full battery discharge cycles; treat them as rough directional hints at best.
- **PowerTOP's "Bad" tunables are generic suggestions, not proven wins:**
  - Its CPU EPP / min-performance recommendations can be *worse* than an already-tuned `power-saver` profile.
  - Blanket USB autosuspend can break TrackPoints, mice, keyboards, DACs, or dock hubs.
  - Always evaluate each tunable individually and test reversibly.

## 7. IPS LCD vs. OLED Displays

- **IPS LCD (LED backlight):** Backlight intensity dominates display power; switching between dark and light themes at the same backlight percentage saves virtually no power (unless one lets the user comfortably lower brightness).
- **OLED:** Both brightness and pixel luminance (APL — average picture level) matter; dark themes and dark web pages yield real savings.
- Identify the panel model via `/sys/class/drm/card*-eDP-*/edid` or `edid-decode` before advising on theme polarity.

## 8. Intel vs. AMD Deep Idle States

- **Intel:** Look at `turbostat` `Pkg%pc8`, `Pk%pc10`, `GFX%rc6`, plus `/sys/kernel/debug/pmc_core/{package_cstate_show,ltr_show,substate_residencies}` and `i915_edp_psr_status`. Note that `Pk%pc10 = 0` during a short active measurement does not prove C10 is blocked if `package_cstate_show` shows non-zero lifetime C10 residency.
- **AMD (Ryzen Mobile):** Package C-state reporting in `turbostat` differs from Intel (modern Ryzen relies heavily on core C6, SMU power gating, and s0ix; `PkgWatt` and `amdgpu` `gpu_busy_percent` + `hwmon` `power1_average` are often more informative than Intel-specific `pmc_core` counters). Check `amd_pstate` mode (`/sys/devices/system/cpu/amd_pstate/status`) and `energy_performance_preference`.

## 9. Quiet versus diagnostic measurement

Separate 30 s settling from at least 60 s measurement; repeat and report variance. Quiet mode avoids workspace queries and process scans; disable Watts itself for a widget-overhead A/B. A faster poll cannot create fresh EC samples. Xe telemetry can wake the device; use five-second diagnostic sampling and do not combine diagnostic and quiet wattage as if they were equivalent. On OLED, match content luminance across workspace phases or explicitly label the confound. The earlier observer-effect figures are Nano observations, not universal constants.

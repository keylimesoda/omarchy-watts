# AMD Ryzen Mobile Platforms

Capture a baseline with `doctor.py` / `snapshot.py` before changing any kernel or power-service setting.

## 1. CPU P-State & EPP (`amd_pstate`)

- Inspect `/sys/devices/system/cpu/amd_pstate/status` (recorded by `platform_inventory.py` and checked by `doctor.py`):
  - **`active`** (recommended on modern Zen 3/4/5 mobile): hardware CPPC autonomous mode driven by `energy_performance_preference` (`power`, `balance_power`, `balance_performance`, `performance`) via `power-profiles-daemon` or `tuned-ppd`.
  - **`guided`**: kernel sets bounds while firmware selects frequencies.
  - **`passive`** or `acpi-cpufreq`: loses native hardware EPP hints. Before changing kernel parameters (`amd_pstate=active`), verify BIOS CPPC support and kernel version.
- Check `/sys/firmware/acpi/platform_profile` and confirm a single policy owner (`power-profiles-daemon` or `tuned-ppd`) is active—do not run `tlp` and `power-profiles-daemon` simultaneously.

## 2. S0ix Sleep & `amd_pmc`

- Modern Ryzen laptops primarily use `s2idle` (`[s2idle]` in `/sys/power/mem_sleep`), not legacy S3 `deep`.
- `audit-suspend.py` automatically reads `/sys/kernel/debug/amd_pmc/s0ix_stats` when available, and `audit-collect.py` captures `amd_pmc_s0ix_stats.txt` and `amd_pmc_smu_fw_info.txt`.
- If overnight suspend loss exceeds ~1%/hour or S0ix residency is near zero, inspect `/proc/acpi/wakeup` and run `journalctl -b -k | grep -iE 'amd_pmc|s2idle|suspend|wakeup'` before modifying wakeup flags.

## 3. `amdgpu` Display & Panel Power

- Check `amdgpu` PSR status (`/sys/kernel/debug/dri/*/eDP-*/psr_state`, captured by `audit-collect.py`) and ABM (`/sys/class/drm/card*-eDP-*/amdgpu/panel_power_savings`).
- Note that higher ABM levels (Adaptive Backlight Management, 1–4) trade color accuracy/contrast for backlight savings; `power-profiles-daemon` on newer stacks may adjust ABM automatically in `power-saver`. Test visually and measure with `audit-display.py` before forcing ABM manually.
- Verify hardware video decode (`vainfo`) with `libva-mesa-driver` (Arch) so browser playback uses VCN instead of CPU decode.

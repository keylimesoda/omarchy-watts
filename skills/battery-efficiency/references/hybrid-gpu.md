# Hybrid Graphics & Discrete GPUs (NVIDIA Optimus / AMD dGPU)

A discrete GPU stuck out of `D3cold` (`runtime_status == active`) is frequently the single largest idle battery drain on Linux laptops (**5–15 W** continuously), dwarfing every CPU or Wi-Fi tweak combined.

## 1. Verify Discrete GPU Runtime Power State

`platform_inventory.py` and `doctor.py` inspect every PCI display/3D controller under `/sys/bus/pci/devices/`:
- Healthy idle state on battery: `power/control = auto` and `power/runtime_status = suspended`.
- Unhealthy idle state: `runtime_status = active` when no GPU workload is running.

Check manually at any time:
```bash
cat /sys/bus/pci/devices/<dgpu-bdf>/power/runtime_status
```
*(Do **not** run `nvidia-smi` repeatedly while checking idle—`nvidia-smi` itself wakes the NVIDIA GPU!)*

## 2. Common Causes on Omarchy / Hyprland

1. **Hyprland / Aquamarine binding to the dGPU:**
   - Ensure Hyprland prioritizes the integrated GPU via `AQ_DRM_DEVICES` (pointing to the iGPU `/dev/dri/by-path/...-card` first, or iGPU only when not using external dGPU-wired monitors).
   - Verify which card is iGPU vs. dGPU via `ls -l /dev/dri/by-path/`.
2. **Background process holding `/dev/nvidia*` or dGPU render nodes open:**
   - `doctor.py` scans `/proc/<pid>/fd` for user-owned processes holding `/dev/nvidia*`. Common culprits include Electron apps, browsers, monitoring widgets, or Vulkan ICD enumeration polling the dGPU.
3. **NVIDIA RTD3 (`NVreg_DynamicPowerManagement`) not enabled:**
   - Check `/proc/driver/nvidia/params` for `DynamicPowerManagement` (`0x02` = fine-grained RTD3 on Turing/Ampere/Ada/Blackwell).
   - Ensure NVIDIA udev rules allow PCI runtime PM on the GPU and its companion audio/USB-C functions (`power/control=auto`).
4. **External display wired directly to the dGPU:**
   - On many gaming/workstation laptops, HDMI or specific USB-C ports are physically wired to the dGPU. While such an external monitor is attached, the dGPU cannot enter `D3cold`—note this honestly rather than fighting hardware wiring.

## 3. Reversible Verification

- Test one change at a time (e.g., setting `AQ_DRM_DEVICES` in a test session or closing the single offending process), wait 30 s, and confirm `runtime_status` transitions to `suspended` and battery discharge drops sharply in `omarchy-watts`.
- Never disable the dGPU via unsafe kernel hacks without verifying suspend/resume and external display behavior.

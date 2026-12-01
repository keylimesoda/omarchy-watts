# Intel Xe / Arc (Panther Lake and newer)

Detect the bound kernel driver, not GPU marketing names. i915 uses intel_gpu_top; Xe uses the per-GT sysfs collector in gpu_telemetry.py. gputop is an optional interactive diagnostic for Xe (check the installed version's help); DRM fdinfo can identify per-client engine activity, but not whole-device idle residency.

The collector reports each GT separately (render and media names where exposed), cumulative idle milliseconds and interval idle percentage. Missing or reset counters are null, never zero. Frequency fields are MHz. Reading counters can wake the device; compare with a quiet battery-only run. A GT in C6 does not establish package C10 or panel idle.

## Reversible frequency experiment (only with approval)

1. Discover the actual device and enumerate its tile*/gt*/freq0 and gt*/freq0 directories. Read min_freq, max_freq, rpn_freq, rp0_freq and any available rpe_freq. Do not assume paths or frequencies.
2. Record the original min/max values for each individual GT. Leave the minimum alone; select candidates 75%, 50%, 25% of the original maximum, bounded by the greater of the original minimum and supported hardware minimum. Deduplicate candidates. Never force a high minimum.
3. Write only the selected GT's max_freq via sudo tee after consent. Read back the value; skip unsupported/rejected writes. Test one GT and one variable at a time.
4. Run the same scrolling/video/desktop/inference workload at each setting. Compare whole-battery energy per completed task and responsiveness, with repeated baseline runs.
5. Restore the exact original maximum in a finally/trap cleanup and verify readback. Do not persist a cap until resume/reboot, performance and energy have been validated.

Lower frequency may extend active time, preventing race-to-idle. No default cap or runtime PM override is recommended. Do not use kernel force_probe or disable firmware features as an initial tuning step.

Sources: [Xe frequency sysfs](https://docs.kernel.org/gpu/xe/xe_gt_freq.html), [Xe GT idle implementation](https://kernel.googlesource.com/pub/scm/linux/kernel/git/torvalds/linux/+/58c806d867bf265c6fd16fc3bc62e2d3c156b5c9/drivers/gpu/drm/xe/xe_gt_idle.c), [intel_gpu_top manual](https://man.archlinux.org/man/extra/intel-gpu-tools/intel_gpu_top.1.en).

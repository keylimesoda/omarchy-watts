# Hybrid Intel platforms and policy ownership

Start with snapshot.py on factory Fedora before replacing the OS. Save BIOS/kernel/firmware/Mesa versions, available power profiles, display configuration and battery health. Repeat under stock Omarchy and after each verified change.

Inventory every cpufreq policy (affected CPUs, related CPUs, governor, EPP, available EPP values, frequency limits) and topology. Do not infer P/E/LP-E core type from CPU index or core ID. Where topology does not identify low-power cores, report unknown and use platform-specific validated mapping. Inspect per-core activity with turbostat (omit --Summary for a short diagnostic) separately from battery-only measurements.

Look for intel-lpmd (sometimes intel_lpmd), thermald, power-profiles-daemon, tuned/tuned-ppd, TLP and auto-cpufreq. Multiple active services are a clue, not proof of conflict: identify which service owns which knob. thermald may coexist with policy managers. Fedora and Arch may use different owners. Do not install/enable a second manager blindly.

[Intel Energy Optimizer / LPMD](https://github.com/intel/intel-lpmd) supports Panther Lake in recent versions. Confirm installed version, configuration and topology support; the presence of a service alone does not prove effective low-power residency. Inspect logs (journalctl -u <actual-unit>) and installed vendor configuration. Test enabled versus disabled only if safe and approved; save original active/enabled state and restore it exactly. Prefer distribution-supported configuration over copied XML from unrelated core layouts.

Test power profiles, EPP and HWP limits one at a time through the current policy owner. Check responsiveness, suspend/resume, reconnect and AC/battery transitions. Do not disable cores, force CPU affinity, cap CPU frequencies or persist kernel options by default.

Report package C-state and S0ix residency deltas where available; missing counters are unknown. A package residency counter is not proof of total battery efficiency.

# OLED, refresh rate and display power

On an OLED, average picture level (APL), brightness, refresh and rendering activity are separate variables. On IPS, brightness usually dominates. Do not identify OLED solely from the presence or absence of a backlight sysfs device; verify panel model and specification.

Record native resolution, physical panel model, selected mode, VRR and HDR state using compositor capabilities. Save current config before any change. At matched brightness (preferably matched measured luminance), fixed resolution, HDR off, stable ambient light and fixed test content, compare:

| Mode | Dark static | Light static | Fixed scrolling workload |
|---|---|---|---|
| 60 Hz fixed, if offered | measure | measure | measure |
| 120 Hz fixed, if offered | measure | measure | measure |
| 120 Hz VRR, if supported | measure | measure | measure |

Use only modes offered by the panel. Confirm actual mode/VRR readback and restore original compositor options. VRR support does not prove lower refresh or lower power; test it. Capture PSR/Panel Replay status if driver debugfs exposes it, using diagnostic mode only. Do not force unsupported PSR or display features.

Use identical wallpaper/content in visible/empty workspace tests or label APL as a confound. Compare dark/light static content at the same display mode separately. If safe and practical, measure screen-off awake baseline without suspending; it is not an exact panel watt attribution.

For idle dimming, verify the correct brightness device controls the internal panel, preserve the actual initial level, and respect idle inhibitors. If no usable device exists, skip the sysfs backlight recipe rather than applying software dimming without evidence.

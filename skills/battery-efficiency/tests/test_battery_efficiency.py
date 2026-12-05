"""Hardware-independent regression tests: python3 -m unittest discover -s skills/battery-efficiency/tests -v"""
import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from gpu_telemetry import devices, xe_gts, residency_percent
from platform_inventory import policies

def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), SCRIPTS / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

benchmark = load("benchmark-workloads")
suspend = load("audit-suspend")
collect = load("audit-collect")

class TelemetryTests(unittest.TestCase):
    def test_driver_discovery_and_gt_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drm = root / "drm"
            drm.mkdir()
            for i, driver in enumerate(("i915", "xe", "amdgpu")):
                dev = root / ("dev" + str(i))
                dev.mkdir()
                target = root / driver
                target.mkdir()
                (dev / "driver").symlink_to(target)
                card = drm / ("card" + str(i))
                card.mkdir()
                (card / "device").symlink_to(dev)
            (drm / "card1-eDP-1").mkdir()
            cards = devices(drm)
            self.assertEqual([c[2] for c in cards], ["i915", "xe", "amdgpu"])
            dev = cards[1][1]
            (dev / "tile0/gt0/gtidle").mkdir(parents=True)
            (dev / "tile0/gt1/gtidle").mkdir(parents=True)
            self.assertEqual(len(xe_gts(dev)), 2)

    def test_residency(self):
        self.assertEqual(residency_percent(100, 850, 1000), 75)
        self.assertIsNone(residency_percent(None, 10, 1000))
        self.assertIsNone(residency_percent(100, 10, 1000))
        self.assertIsNone(residency_percent(100, 2100, 1000))
        self.assertIsNone(residency_percent(100, 100, 0))

    def test_per_policy_epp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for i, epp in enumerate(("balance_performance", "power")):
                p = root / "cpufreq" / ("policy" + str(i))
                p.mkdir(parents=True)
                (p / "energy_performance_preference").write_text(epp)
            data = policies(root)
            self.assertEqual(data["policy0"]["energy_performance_preference"], "balance_performance")
            self.assertEqual(data["policy1"]["energy_performance_preference"], "power")
            self.assertIsNone(data["policy1"]["scaling_governor"])

class EnergyTests(unittest.TestCase):
    def test_integral(self):
        samples = [{"t": 0, "watts": 2, "energy_wh": 40},
                   {"t": 10, "watts": 4, "energy_wh": 39.99}]
        out = benchmark.summarize(samples)
        self.assertEqual(out["integrated_joules"], 30)
        self.assertEqual(out["average_watts"], 3)
        self.assertAlmostEqual(out["energy_counter_joules"], 36)
        samples[1]["watts"] = None
        self.assertIsNone(benchmark.summarize(samples)["integrated_joules"])

    def test_suspend(self):
        before = {"boottime": 10, "monotonic": 10, "boot_id": "boot",
                  "batteries": {"BAT0": {"energy_uwh": 40000000, "status": "Discharging"}},
                  "s0ix_us": 1000000}
        after = {"boottime": 3610, "monotonic": 15, "boot_id": "boot",
                 "batteries": {"BAT0": {"energy_uwh": 39500000, "status": "Discharging"}},
                 "s0ix_us": 3500000000}
        result = suspend.compare(before, after)
        self.assertEqual(result["energy_loss_wh"], 0.5)
        self.assertEqual(result["average_interval_watts"], 0.5)
        self.assertEqual(result["estimated_suspended_seconds"], 3595)
        after["boot_id"] = "different"
        self.assertIsNone(suspend.compare(before, after)["energy_loss_wh"])

    def test_summarize_short(self):
        out = benchmark.summarize([{"t": 0, "watts": 3, "energy_wh": 40}])
        self.assertFalse(out["valid"])
        self.assertIsNone(out["integrated_joules"])


class CollectorTests(unittest.TestCase):
    def test_publish_reports_skips_symlinks_and_removes_staging(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            staging = root / "staging"
            dest = root / "nested" / "dest"
            staging.mkdir()
            (staging / "turbostat.tsv").write_text("ok\n")
            secret = root / "secret.txt"
            secret.write_text("do-not-copy\n")
            (staging / "leak.txt").symlink_to(secret)
            collect.publish_reports(staging, dest, None)
            self.assertFalse(staging.exists())
            self.assertEqual((dest / "turbostat.tsv").read_text(), "ok\n")
            self.assertFalse((dest / "leak.txt").exists())

    def test_sigterm_cleans_staging_dir(self):
        before = set(Path("/tmp").glob("battery-audit-*"))
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out"
            env = dict(os.environ, PATH="/nonexistent")
            proc = subprocess.Popen(
                [sys.executable, str(SCRIPTS / "audit-collect.py"),
                 "--out", str(dest), "--duration", "30", "--powertop-secs", "0"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                deadline = time.monotonic() + 5
                while not (dest / "ready").exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue((dest / "ready").exists())
                proc.send_signal(signal.SIGTERM)
                code = proc.wait(timeout=10)
                self.assertEqual(code, 128 + signal.SIGTERM)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()
        after = set(Path("/tmp").glob("battery-audit-*"))
        self.assertEqual(after - before, set())


import battery
import doctor
import platform_inventory
import tune

audit_themes = load("audit-themes")
audit_display = load("audit-display")
audit_visuals = load("audit-visuals")


class BatteryAccountingTests(unittest.TestCase):
    def test_charge_now_fallback_and_signed_current_and_device_exclusion(self):
        with tempfile.TemporaryDirectory() as tmp:
            ps = Path(tmp)
            # System battery exposing charge_now + signed current_now (e.g., Apple Silicon / ThinkPad EC)
            b0 = ps / "BAT0"
            b0.mkdir()
            (b0 / "type").write_text("Battery\n")
            (b0 / "status").write_text("Discharging\n")
            (b0 / "uevent").write_text(
                "POWER_SUPPLY_STATUS=Discharging\n"
                "POWER_SUPPLY_PRESENT=1\n"
                "POWER_SUPPLY_CURRENT_NOW=-500000\n"
                "POWER_SUPPLY_VOLTAGE_NOW=12000000\n"
                "POWER_SUPPLY_CHARGE_NOW=4000000\n"
                "POWER_SUPPLY_CHARGE_FULL=5000000\n"
                "POWER_SUPPLY_CHARGE_FULL_DESIGN=5200000\n"
                "POWER_SUPPLY_VOLTAGE_MIN_DESIGN=11400000\n"
            )
            # Peripheral mouse battery (must be excluded)
            mouse = ps / "hidpp_battery_0"
            mouse.mkdir()
            (mouse / "type").write_text("Battery\n")
            (mouse / "scope").write_text("Device\n")
            (mouse / "uevent").write_text("POWER_SUPPLY_STATUS=Discharging\nPOWER_SUPPLY_POWER_NOW=99000000\n")

            bats = battery.discover_system_batteries(ps)
            self.assertEqual([b.name for b in bats], ["BAT0"])
            state, watts = battery.battery_watts_sample(bats)
            self.assertEqual(state, "Discharging")
            self.assertAlmostEqual(watts, 6.0, places=3)
            # 4,000,000 uAh * 12,000,000 uV / 1e6 = 48,000,000 uWh (48 Wh)
            self.assertEqual(battery.battery_energy_uwh(b0), 48_000_000)
            meta = battery.battery_metadata(bats)
            self.assertAlmostEqual(meta[0]["full_wh"], 57.0, places=2)
            self.assertAlmostEqual(battery.hours_at_watts(57.0, 5.7), 10.0, places=2)
            self.assertAlmostEqual(battery.hours_gained(57.0, 9.5, 4.75), 6.0, places=2)


class PlatformInventoryExtendedTests(unittest.TestCase):
    def test_hybrid_nvidia_dgpu_and_amd_platform_and_panel_classification(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pci = root / "pci"
            igpu = pci / "0000:00:02.0"
            dgpu = pci / "0000:01:00.0"
            (igpu / "power").mkdir(parents=True)
            (dgpu / "power").mkdir(parents=True)
            (igpu / "class").write_text("0x030000\n")
            (igpu / "vendor").write_text("0x8086\n")
            (igpu / "device").write_text("0x9a49\n")
            (igpu / "boot_vga").write_text("1\n")
            (igpu / "power/control").write_text("auto\n")
            (igpu / "power/runtime_status").write_text("active\n")

            (dgpu / "class").write_text("0x030200\n")
            (dgpu / "vendor").write_text("0x10de\n")
            (dgpu / "device").write_text("0x25a0\n")
            (dgpu / "boot_vga").write_text("0\n")
            (dgpu / "power/control").write_text("on\n")
            (dgpu / "power/runtime_status").write_text("active\n")

            nv_params = root / "nvidia_params"
            nv_params.write_text("DynamicPowerManagement: 0x02\n")

            gp = platform_inventory.gpu_power_inventory(
                pci_root=pci, drm_root=root / "drm_empty", nvidia_params_path=nv_params, proc_root=root / "proc_empty"
            )
            self.assertTrue(gp["hybrid_gpu"])
            self.assertEqual(gp["active_dgpus"], ["0000:01:00.0"])
            self.assertEqual(gp["nvidia_rtd3"], "0x02")

            # AMD platform probes
            cpu = root / "cpu"
            (cpu / "amd_pstate").mkdir(parents=True)
            (cpu / "amd_pstate/status").write_text("active\n")
            drm = root / "drm"
            (drm / "card0-eDP-1/amdgpu").mkdir(parents=True)
            (drm / "card0-eDP-1/amdgpu/panel_power_savings").write_text("1\n")
            amd = platform_inventory.amd_platform_info(cpu_root=cpu, drm_root=drm, debug_root=root / "dbg")
            self.assertEqual(amd["amd_pstate"]["status"], "active")
            self.assertEqual(amd["amdgpu_abm"]["card0-eDP-1"], "1")

            # Panel classification
            self.assertEqual(platform_inventory.classify_panel(["Alphanumeric Data String: ATNA40YK07"])["panel_type"], "oled")
            self.assertEqual(platform_inventory.classify_panel(["Display Product Name: LP133WU1-SPB1"])["panel_type"], "ips")
            self.assertEqual(platform_inventory.classify_panel(["Generic Monitor"])["panel_type"], "unknown")

    def test_amd_s0ix_suspend_comparison(self):
        before = {
            "boottime": 100, "monotonic": 100, "boot_id": "b1",
            "batteries": {"BAT0": {"energy_uwh": 50_000_000, "status": "Discharging"}},
            "s0ix_us": None, "amd_s0ix_us": 2_000_000,
        }
        after = {
            "boottime": 3700, "monotonic": 110, "boot_id": "b1",
            "batteries": {"BAT0": {"energy_uwh": 49_000_000, "status": "Discharging"}},
            "s0ix_us": None, "amd_s0ix_us": 3_502_000_000,
        }
        res = suspend.compare(before, after)
        self.assertAlmostEqual(res["s0ix_delta_seconds"], 3500.0, places=2)
        self.assertAlmostEqual(res["energy_loss_wh"], 1.0, places=3)


class ThemeDisplayVisualTests(unittest.TestCase):
    def test_theme_scoring_ranking_and_ips_vs_oled_guidance(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sys_dir = root / "sys_themes"
            usr_dir = root / "usr_themes"
            for base, name, bg, fg, accent in (
                (sys_dir, "matte-black", "#000000", "#d4d4d4", "#888888"),
                (sys_dir, "tokyo-night", "#1a1b26", "#c0caf5", "#7aa2f7"),
                (sys_dir, "catppuccin-latte", "#eff1f5", "#4c4f69", "#1e66f5"),
                (usr_dir, "tokyo-night", "#16161e", "#c0caf5", "#7aa2f7"),  # user override
            ):
                d = base / name
                d.mkdir(parents=True)
                (d / "colors.toml").write_text(f'background = "{bg}"\nforeground = "{fg}"\naccent = "{accent}"\n')

            cur = root / "current_theme"
            cur.symlink_to(sys_dir / "catppuccin-latte")

            disc = audit_themes.discover_themes(system_dir=sys_dir, user_dir=usr_dir, current_link=cur)
            names = [t["name"] for t in disc["themes"]]
            self.assertEqual(names, ["matte-black", "tokyo-night", "catppuccin-latte"])
            self.assertEqual(disc["themes"][0]["tier"], "oled-optimal")
            self.assertEqual(disc["themes"][-1]["tier"], "light")
            self.assertEqual(disc["active_theme"], "catppuccin-latte")
            # User override takes precedence
            tn = next(t for t in disc["themes"] if t["name"] == "tokyo-night")
            self.assertEqual(tn["source"], "user")
            self.assertEqual(tn["background"], "#16161e")
            # Blue-weighted OLED check: pure blue > pure green at equal sRGB intensity
            self.assertGreater(
                audit_themes.oled_subpixel_power((0.0, 0.0, 1.0)),
                audit_themes.oled_subpixel_power((0.0, 1.0, 0.0)),
            )

            oled_rec = audit_themes.build_recommendations(disc, {"panel_type": "oled", "confidence": "high"})
            self.assertTrue(oled_rec["recommend_theme_experiment"])
            ips_rec = audit_themes.build_recommendations(disc, {"panel_type": "ips", "confidence": "high"})
            self.assertFalse(ips_rec["recommend_theme_experiment"])
            self.assertIn("IPS LCD", ips_rec["guidance"])

    def test_brightness_curve_knee_and_hours(self):
        pts = [
            {"pct": 15, "watts_median": 3.5},
            {"pct": 35, "watts_median": 4.0},
            {"pct": 60, "watts_median": 5.0},
            {"pct": 85, "watts_median": 6.8},
            {"pct": 100, "watts_median": 8.6},
        ]
        summary = audit_display.summarize_brightness_curve(pts, full_wh=57.0)
        self.assertAlmostEqual(summary["span_watts"], 5.1, places=2)
        self.assertEqual(summary["knee"]["from_pct"], 85.0)
        self.assertEqual(summary["knee"]["to_pct"], 100.0)
        self.assertGreater(summary["knee"]["hours_gained_lowering"], 1.0)
        self.assertIn("85%", summary["recommendation"])

    def test_visual_budget_scorecard(self):
        trials = [
            {"name": "blur", "description": "Disable blur", "baseline_w": 6.4, "candidate_w": 5.1},
            {"name": "shadow", "description": "Disable shadow", "baseline_w": 6.0, "candidate_w": 5.95},
            {"name": "animations", "description": "Disable animations", "baseline_w": 6.0, "candidate_w": 5.65},
        ]
        card = audit_visuals.summarize_visual_budget(trials, full_wh=60.0)
        verdicts = {r["name"]: r["verdict"] for r in card}
        self.assertEqual(verdicts["blur"], "high-savings")
        self.assertEqual(verdicts["animations"], "moderate-savings")
        self.assertEqual(verdicts["shadow"], "keep-as-is")


class DoctorAndTuneTests(unittest.TestCase):
    def test_doctor_analysis_and_share_card(self):
        snap = {
            "hardware": {"vendor": "Framework", "product": "Laptop 13", "cpu": "AMD Ryzen 7 7840U", "kernel": "6.12.1-arch1"},
            "batteries": [{"name": "BAT1", "full_wh": 61.0, "health_pct": 98.0, "cycle_count": "12"}],
            "sampling": {"states": ["Discharging"], "watts_median": 11.2, "total_full_wh": 61.0},
            "display": {
                "backlights": [{"device": "amdgpu_bl1", "pct": 82.0}],
                "keyboard_backlights": [{"device": "chromeos::kbd_backlight", "brightness": "50"}],
                "panel_classification": {"panel_type": "oled", "confidence": "high"},
            },
            "power_policies": {
                "powerprofilesctl": "balanced",
                "wifi_power_save": {"wlan0": "Power save: off"},
                "nvme": [{"name": "nvme0", "bdf": "0000:01:00.0", "pci_power_control": "on"}],
            },
            "omarchy": {"idle": {"screensaver": 120, "lock": 600}, "user_plugins": []},
            "platform_inventory": {
                "gpu_drivers": [{"driver": "amdgpu"}],
                "gpu_power": {"hybrid_gpu": True, "active_dgpus": ["0000:02:00.0"], "nvidia_open_holders": [], "aq_drm_devices": None},
                "amd_platform": {"amd_pstate": {"status": "passive"}},
                "hyprland_options": {"misc:vfr": 0, "decoration:blur:enabled": 1},
                "power_services": {"stdout": "Id=tlp.service\nActiveState=active\n\nId=power-profiles-daemon.service\nActiveState=active\n"},
                "video_decode": {"vainfo": {"available": False, "decode_profile_count": 0}},
                "snd_hda_power_save": "0",
            },
        }
        analysis = doctor.analyze_report(snap)
        by_id = {f["id"]: f["severity"] for f in analysis["findings"]}
        self.assertEqual(by_id["wifi-powersave"], "QUICK_WIN")
        self.assertEqual(by_id["nvme-runtime-pm"], "QUICK_WIN")
        self.assertEqual(by_id["omarchy-idle"], "QUICK_WIN")
        self.assertEqual(by_id["idle-dim-service"], "QUICK_WIN")
        self.assertEqual(by_id["hyprland-vfr"], "QUICK_WIN")
        self.assertEqual(by_id["power-profile-saver"], "QUICK_WIN")
        self.assertEqual(by_id["hybrid-dgpu-active"], "ADVISORY")
        self.assertEqual(by_id["amd-pstate-mode"], "ADVISORY")
        self.assertEqual(by_id["power-service-conflict"], "ADVISORY")
        self.assertEqual(by_id["deep-audit-recommended"], "NEEDS_AUDIT")

        card = doctor.format_share_card(snap, analysis)
        self.assertIn("Framework Laptop 13", card)
        self.assertIn("11.20 W", card)

        human = doctor.format_human(analysis)
        self.assertIn("omarchy-watts-tune tune apply", human)
        self.assertNotIn("Fix: tune.py", human)
        self.assertLess(human.index("Wi-Fi power saving"), human.index("NVMe PCI runtime PM"))

    def test_tune_transactional_apply_backup_and_revert(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            home = Path(tmp) / "home"
            state = Path(tmp) / "state"
            sys_root = Path(tmp) / "sys"
            root.mkdir()
            home.mkdir()

            # Existing shell.json must be backed up and restored verbatim
            shell_json = home / ".config/omarchy/shell.json"
            shell_json.parent.mkdir(parents=True)
            orig_shell = '{"version": 1, "idle": {"screensaver": 150, "lock": 300}, "custom": true}\n'
            shell_json.write_text(orig_shell)

            # Fake NVMe device under sys_root
            nvme_dev = sys_root / "devices/pci0000:00/0000:01:00.0"
            (nvme_dev / "power").mkdir(parents=True)
            (nvme_dev / "vendor").write_text("0x144d\n")
            (nvme_dev / "device").write_text("0xa80a\n")
            (nvme_dev / "power/control").write_text("on\n")
            nvme_cls = sys_root / "class/nvme/nvme0"
            nvme_cls.mkdir(parents=True)
            (nvme_cls / "device").symlink_to(nvme_dev)

            ctx = tune.TuneContext(root=root, home=home, state_dir=state, run_system_cmds=False, sys_root=sys_root)

            for rid in ("omarchy-idle", "idle-dim-service", "wifi-powersave", "nvme-runtime-pm", "hyprland-vfr"):
                res = tune.apply_recipe(ctx, rid)
                self.assertEqual(res["status"], "applied")

            # Verify files created/updated
            updated_shell = json.loads(shell_json.read_text())
            self.assertEqual(updated_shell["idle"], {"screensaver": 0, "lock": 180})
            self.assertTrue(updated_shell["custom"])

            idle_manifest = home / ".config/omarchy/plugins/local.idle-dim/manifest.json"
            self.assertTrue(idle_manifest.is_file())
            self.assertEqual(json.loads(idle_manifest.read_text())["id"], "local.idle-dim")

            udev_rule = root / "etc/udev/rules.d/99-nvme-runtime-pm.rules"
            self.assertIn('ATTR{vendor}=="0x144d"', udev_rule.read_text())
            self.assertIn('ATTR{device}=="0xa80a"', udev_rule.read_text())

            wifi_conf = root / "etc/NetworkManager/conf.d/zz-wifi-powersave.conf"
            self.assertIn("wifi.powersave=3", wifi_conf.read_text())

            st = tune.status_report(ctx)
            self.assertEqual(len(st["applied"]), 5)
            self.assertTrue(all(r["files_intact"] for r in st["applied"]))

            # Revert everything and verify exact restoration / removal
            for rid in list(ctx.load_ledger()["applied"].keys()):
                rev = tune.revert_recipe(ctx, rid)
                self.assertEqual(rev["status"], "reverted")

            self.assertEqual(shell_json.read_text(), orig_shell)
            self.assertFalse(idle_manifest.exists())
            self.assertFalse(udev_rule.exists())
            self.assertFalse(wifi_conf.exists())
            self.assertEqual(tune.status_report(ctx)["applied"], [])

    def test_repo_has_no_symlinks_for_omarchy_plugin_validate(self):
        repo_root = Path(__file__).resolve().parents[3]
        symlinks = [
            p for p in repo_root.rglob("*")
            if ".git" not in p.parts and p.is_symlink()
        ]
        self.assertEqual(symlinks, [], f"Omarchy plugin folders cannot contain symlinks: {symlinks}")

    def test_cli_launcher_smoke(self):
        repo_root = Path(__file__).resolve().parents[3]
        launcher = str(repo_root / "omarchy-watts-tune")
        for args in (
            ["--help"],
            ["tune", "--json", "list"],
            ["tune", "list", "--json"],
            ["tune", "status", "--json"],
            ["themes", "--json"],
            ["display", "--inspect", "--json"],
            ["visuals", "--inspect", "--json"],
        ):
            res = subprocess.run([launcher, *args], text=True, capture_output=True, timeout=10)
            self.assertEqual(res.returncode, 0, f"{args} failed: {res.stderr}")
            if "--json" in args:
                json.loads(res.stdout)

        # Symlinked invocation (simulating ~/.local/bin/omarchy-watts-tune after install-cli)
        with tempfile.TemporaryDirectory() as tmp:
            link = Path(tmp) / "omarchy-watts-tune"
            link.symlink_to(launcher)
            res = subprocess.run([str(link), "tune", "list", "--json"], text=True, capture_output=True, timeout=10)
            self.assertEqual(res.returncode, 0, f"symlinked launcher failed: {res.stderr}")
            self.assertIsInstance(json.loads(res.stdout), list)

    def test_omarchy4_compat_idle_dim_bool_vfr_theme_name_and_lua_eval(self):
        from platform_inventory import classify_panel, hyprland_lua_config_expr

        # Hyprland 0.56+ Lua hl.config expression builder
        self.assertEqual(
            hyprland_lua_config_expr("decoration:blur:enabled", False),
            "hl.config({decoration={blur={enabled=false}}})",
        )
        self.assertEqual(
            hyprland_lua_config_expr("decoration:dim_inactive", True),
            "hl.config({decoration={dim_inactive=true}})",
        )
        self.assertEqual(
            hyprland_lua_config_expr("animations:enabled", "false"),
            "hl.config({animations={enabled=false}})",
        )

        # ThinkPad X1 Nano Innolux IPS panel classification
        panel = classify_panel(["Manufacturer: CMN", "Alphanumeric Data String: 'P101ZFZ-BH2  '"])
        self.assertEqual(panel["panel_type"], "ips")

        # Omarchy 4 theme.name file discovery
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sys_themes = root / "sys"
            (sys_themes / "turbo-pascal").mkdir(parents=True)
            (sys_themes / "turbo-pascal/colors.toml").write_text('background = "#0000aa"\nforeground = "#ffffff"\n')
            name_file = root / "theme.name"
            name_file.write_text("turbo-pascal\n")
            disc = audit_themes.discover_themes(
                system_dir=sys_themes,
                user_dir=root / "user",
                current_name_path=name_file,
            )
            self.assertEqual(disc["active_theme"], "turbo-pascal")
            self.assertIsNotNone(disc["active_metrics"])
            self.assertTrue(disc["active_metrics"]["active"])

        # Doctor recognizes any *.idle-dim plugin (e.g., ric.idle-dim) and boolean misc:vfr
        snap = {
            "hardware": {"vendor": "LENOVO", "product": "X1", "cpu": "Intel"},
            "batteries": [{"name": "BAT0", "full_wh": 50.0}],
            "sampling": {"states": ["Discharging"], "watts_median": 4.2, "total_full_wh": 50.0},
            "display": {"backlights": [{"device": "intel_backlight", "pct": 30.0}], "keyboard_backlights": []},
            "power_policies": {"wifi_power_save": {"wlan0": "Power save: on"}, "nvme": [], "powerprofilesctl": "power-saver"},
            "omarchy": {
                "idle": {"screensaver": 0, "lock": 180},
                "user_plugins": [{"id": "ric.idle-dim", "enabled": True, "kinds": ["service"]}],
            },
            "platform_inventory": {
                "hyprland_options": {"misc:vfr": False},
                "gpu_power": {"hybrid_gpu": False, "active_dgpus": []},
                "power_services": {"stdout": ""},
                "amd_platform": {},
                "acpi_enabled_wakeups": [],
            },
        }
        analysis = doctor.analyze_report(snap)
        by_id = {f["id"]: f for f in analysis["findings"]}
        self.assertEqual(by_id["idle-dim-service"]["severity"], "PASS")
        self.assertIn("ric.idle-dim", by_id["idle-dim-service"]["title"])
        self.assertEqual(by_id["hyprland-vfr"]["severity"], "QUICK_WIN")

    def test_wizard_doctor_cognitive_bridge_and_in_wizard_format(self):
        import wizard

        # Simulate a healthy laptop with keyboard backlight ON on battery
        doc = {
            "analysis": {
                "summary": {
                    "laptop": "LENOVO X1",
                    "cpu": "Intel i5",
                    "kernel": "7.2",
                    "panel_type": "ips",
                    "has_battery": True,
                    "on_battery": True,
                    "watts_median": 5.1,
                    "full_wh": 50.0,
                    "est_hours": 9.8,
                    "counts": {"QUICK_WIN": 0, "ADVISORY": 1, "NEEDS_AUDIT": 0, "PASS": 5},
                    "quick_win_recipes": [],
                },
                "findings": [
                    {
                        "id": "keyboard-backlight",
                        "severity": "ADVISORY",
                        "title": "Keyboard backlight is ON",
                        "detail": "Turn off on battery.",
                        "tool": "audit-display.py --keyboard",
                        "est_impact": "0.3–1.2 W",
                    }
                ],
            }
        }
        # In-wizard human output suppresses CLI copy-paste commands
        wiz_txt = doctor.format_human(doc["analysis"], in_wizard=True)
        self.assertNotIn("Suggested Next Steps", wiz_txt)
        self.assertNotIn("Try: omarchy-watts-tune", wiz_txt)

        # Standalone CLI output keeps Suggested Next Steps
        cli_txt = doctor.format_human(doc["analysis"], in_wizard=False)
        self.assertIn("Suggested Next Steps", cli_txt)

        # Next actions directly expose selectable keyboard sweep, display curve, share card, menu & quit
        doc["snapshot"] = {"display": {"keyboard_backlights": [{"device": "tpacpi::kbd_backlight", "brightness": "1"}]}}
        keys = [k for k, _ in wizard.build_doctor_next_actions(doc)]
        self.assertEqual(keys[0], "kbd_sweep")
        self.assertIn("display_sweep", keys)
        self.assertIn("share_card", keys)
        self.assertEqual(keys[-2:], ["menu", "quit"])

        # Guided walkthrough home screen adapts to tuned vs untuned laptops
        tuned_status = wizard.summarize_human_status(doc)
        self.assertIn("Great shape", tuned_status["headline"])
        tuned_keys = [k for k, _ in wizard.build_home_actions(tuned_status)]
        self.assertEqual(tuned_keys[0], "kbd_off_now")
        self.assertIn("quiet_idle", tuned_keys)
        self.assertIn("deeper", tuned_keys)
        self.assertEqual(tuned_keys[-1], "done")

        untuned_doc = {
            "analysis": {
                "summary": {
                    "laptop": "Laptop",
                    "panel_type": "oled",
                    "has_battery": True,
                    "on_battery": True,
                    "watts_median": 12.0,
                    "full_wh": 50.0,
                    "est_hours": 4.2,
                    "quick_win_recipes": ["wifi-powersave", "idle-dim-service"],
                },
                "findings": [
                    {"id": "wifi-powersave", "severity": "QUICK_WIN", "recipe": "wifi-powersave"},
                    {"id": "idle-dim-service", "severity": "QUICK_WIN", "recipe": "idle-dim-service"},
                ],
            },
            "snapshot": {"display": {"keyboard_backlights": []}},
        }
        untuned_status = wizard.summarize_human_status(untuned_doc)
        self.assertIn("Draining faster", untuned_status["headline"])
        untuned_keys = [k for k, _ in wizard.build_home_actions(untuned_status)]
        self.assertEqual(untuned_keys[0], "apply_all")
        self.assertEqual(untuned_keys[1], "pick_fixes")

        # Display post-sweep actions let the user apply the measured knee & turn off keyboard LED
        disp_report = {
            "brightness_sweep": {
                "device": "intel_backlight",
                "max_brightness": 19393,
                "curve": {
                    "recommended_pct": 60,
                    "non_monotonic": True,
                    "points": [
                        {"pct": 35, "watts_median": 4.81, "est_hours": 10.6},
                        {"pct": 60, "watts_median": 5.17, "est_hours": 9.8},
                        {"pct": 85, "watts_median": 6.31, "est_hours": 8.1},
                    ],
                },
            },
            "keyboard_sweep": {
                "device": "tpacpi::kbd_backlight",
                "original_level": 1,
                "delta_max_minus_off_w": 1.44,
            },
        }
        disp_actions = wizard.build_display_post_actions(disp_report)
        disp_keys = [k for k, _ in disp_actions]
        self.assertEqual(disp_keys[0], "set_bright:60")
        self.assertIn("pick_bright", disp_keys)
        self.assertIn("kbd_off", disp_keys)
        self.assertEqual(disp_keys[-1], "keep")

        # Theme live A/B post-actions offer to apply the winning theme
        theme_ab_report = {
            "discovered": {"active_theme": "catppuccin-latte", "themes": [{"name": "catppuccin-latte"}, {"name": "matte-black"}]},
            "recommendations": {"panel": {"panel_type": "oled"}, "top_efficient_themes": [{"name": "matte-black", "oled_power_index": 5.5}]},
            "live_measurement": {
                "theme_a": "catppuccin-latte",
                "theme_b": "matte-black",
                "delta_b_minus_a_w": -0.85,
                "estimated_hours_change": 1.4,
            },
        }
        theme_keys = [k for k, _ in wizard.build_theme_post_actions(theme_ab_report, on_battery=True)]
        self.assertEqual(theme_keys[0], "set_theme:matte-black")
        self.assertEqual(theme_keys[-1], "keep")

        # Visuals post-actions offer to disable high-savings plugins and apply high-savings Hyprland options
        vis_report = {
            "trials": [
                {"name": "blur", "option": "decoration:blur:enabled", "tested_value": False},
                {"name": "plugin:demo.cat"},
            ],
            "scorecard": [
                {"name": "plugin:demo.cat", "baseline_w": 5.5, "candidate_w": 4.6, "savings_w": 0.9, "est_hours_gained": 1.2, "verdict": "high-savings"},
                {"name": "blur", "baseline_w": 5.5, "candidate_w": 5.15, "savings_w": 0.35, "est_hours_gained": 0.5, "verdict": "moderate-savings"},
                {"name": "shadow", "baseline_w": 5.5, "candidate_w": 5.48, "savings_w": 0.02, "est_hours_gained": 0.0, "verdict": "keep-as-is"},
            ],
        }
        vis_keys = [k for k, _ in wizard.build_visuals_post_actions(vis_report)]
        self.assertEqual(vis_keys[0], "disable_plugin:demo.cat")
        self.assertEqual(vis_keys[1], "set_hypr:decoration:blur:enabled:false")
        self.assertEqual(vis_keys[-1], "keep")

        # Visuals scorecard clearly labels automated window-motion stimulus
        vis_human = audit_visuals.format_human({
            "inspect": {"hyprland_options": {}, "enabled_user_plugins": []},
            "stimulus": "window-motion (2 static foot windows, 1.2s swap/focus/resize cadence)",
            "scorecard": vis_report["scorecard"],
        })
        self.assertIn("active-motion savings, not static idle", vis_human)

        # Window vs. Idle check translates raw phases into plain-English verdicts + next actions
        calm_res = wizard.summarize_phases_for_human([
            {"phase": "current windows", "watts_median": 4.61, "cpu": [[2.0, "1", "foot"]]},
            {"phase": "empty workspace", "watts_median": 4.56, "cpu": [[1.0, "2", "quickshell"]]},
            {"phase": "restored windows", "watts_median": 4.56, "cpu": [[2.0, "1", "foot"]]},
        ])
        self.assertIn("virtually zero", calm_res["headline"])

        noisy_win = wizard.summarize_phases_for_human([
            {"phase": "current windows", "watts_median": 7.5, "cpu": [[35.0, "1", "foot"], [18.0, "2", "Hyprland"]]},
            {"phase": "empty workspace", "watts_median": 4.8, "cpu": [[1.0, "1", "foot"], [2.0, "2", "Hyprland"]]},
            {"phase": "restored windows", "watts_median": 7.4, "cpu": [[34.0, "1", "foot"]]},
        ])
        self.assertIn("open windows add", noisy_win["headline"])
        self.assertEqual(noisy_win["actions"][0][0], "visuals")

        bg_drain = wizard.summarize_phases_for_human([
            {"phase": "current windows", "watts_median": 8.4, "cpu": [[15.0, "1", "msedge"]]},
            {"phase": "empty workspace", "watts_median": 8.2, "cpu": [[14.0, "1", "msedge"]]},
            {"phase": "restored windows", "watts_median": 8.3, "cpu": [[15.0, "1", "msedge"]]},
        ])
        self.assertIn("Background activity", bg_drain["headline"])
        self.assertEqual(bg_drain["actions"][0][0], "visuals_plugins")

    def test_hardware_idle_target_background_drains_and_builtin_idle_dim(self):
        import wizard

        # 1. Component-based catalog: Panther Lake 14" OLED 120 Hz (X1 Carbon Gen 14 class)
        ptl_snap = {
            "hardware": {"vendor": "LENOVO", "product": "ThinkPad X1 Carbon Gen 14", "cpu": "Intel(R) Core(TM) Ultra X7 358H"},
            "sampling": {"states": ["Discharging"], "watts_median": 3.2},
            "display": {"panel_classification": {"panel_type": "oled"}},
            "platform_inventory": {
                "gpu_power": {"hybrid_gpu": False},
                "monitors": {
                    "stdout": json.dumps([
                        {"name": "eDP-1", "width": 2880, "height": 1800, "refreshRate": 120.0, "physicalWidth": 302, "physicalHeight": 189}
                    ])
                },
            },
        }
        tgt = doctor.estimate_idle_target(ptl_snap)
        self.assertEqual(tgt["hardware_class"], "intel-panther-lake")
        self.assertIn("Intel Panther Lake", tgt["class_label"])
        self.assertIn('14" OLED 120 Hz', tgt["class_label"])
        # Base 1.3-2.1 (Panther Lake SoC) + 1.1-1.7 (14" OLED) + 0.3-0.6 (120 Hz) = 2.7-4.4 W
        self.assertEqual((tgt["target_low_w"], tgt["target_high_w"]), (2.7, 4.4))
        self.assertTrue(all(b["low_w"] > 0 and b["high_w"] > 0 for b in tgt["breakdown"]))
        self.assertAlmostEqual(sum(b["low_w"] for b in tgt["breakdown"]), tgt["target_low_w"], places=1)
        self.assertAlmostEqual(sum(b["high_w"] for b in tgt["breakdown"]), tgt["target_high_w"], places=1)
        self.assertEqual(tgt["tier"], "in-target")
        self.assertGreaterEqual(tgt["score_pct"], 85)

        # Prior-gen ThinkPad X1 Nano (11th Gen i5-1130G7, 13" IPS 60 Hz) hitting hardware floor
        nano_snap = {
            "hardware": {"vendor": "LENOVO", "product": "ThinkPad X1 Nano Gen 1", "cpu": "11th Gen Intel(R) Core(TM) i5-1130G7"},
            "sampling": {"states": ["Discharging"], "watts_median": 2.7},
            "display": {"panel_classification": {"panel_type": "ips"}},
            "platform_inventory": {
                "gpu_power": {"hybrid_gpu": False},
                "monitors": {
                    "stdout": json.dumps([
                        {"name": "eDP-1", "width": 2160, "height": 1350, "refreshRate": 60.0, "physicalWidth": 280, "physicalHeight": 170}
                    ])
                },
            },
        }
        nano_tgt = doctor.estimate_idle_target(nano_snap)
        self.assertEqual(nano_tgt["hardware_class"], "intel-11-13-u")
        self.assertEqual(nano_tgt["class_label"], 'Intel 11th Gen U · 13" IPS 60 Hz')
        self.assertEqual((nano_tgt["target_low_w"], nano_tgt["target_high_w"]), (2.8, 4.2))
        self.assertEqual(nano_tgt["tier"], "target-crushed")
        self.assertEqual(nano_tgt["score_pct"], 100)

        # Dedicated-GPU 16" 165 Hz workstation on AC power + external monitor modifier
        dgpu_snap = {
            "hardware": {"cpu": "AMD Ryzen 9 7945HX"},
            "sampling": {"states": ["Charging"], "watts_median": None},
            "platform_inventory": {
                "gpu_power": {"hybrid_gpu": True},
                "monitors": {
                    "stdout": json.dumps([
                        {"name": "eDP-1", "width": 2560, "height": 1600, "refreshRate": 165.0, "physicalWidth": 344, "physicalHeight": 215},
                        {"name": "DP-1", "width": 2560, "height": 1440, "refreshRate": 60.0, "physicalWidth": 597, "physicalHeight": 336},
                    ])
                },
            },
        }
        dgpu_tgt = doctor.estimate_idle_target(dgpu_snap)
        self.assertEqual(dgpu_tgt["hardware_class"], "amd-ryzen-hx")
        self.assertIn("Hybrid GPU", dgpu_tgt["class_label"])
        self.assertIn("+1 ext", dgpu_tgt["class_label"])
        self.assertIsNone(dgpu_tgt["score_pct"])
        # 4.8-7.2 (HX) + 0.8-1.5 (dGPU) + 0.5-0.9 (16") + 0.3-0.6 (165Hz) + 0.8-1.5 (1 ext) = 7.2-11.7 W
        self.assertEqual((dgpu_tgt["target_low_w"], dgpu_tgt["target_high_w"]), (7.2, 11.7))

        # 2. Background app aggregation, observer separation, and optional user services
        bg_snap = {
            "sampling": {
                "top_cpu": [
                    {"cpu_pct_of_one_core": 8.0, "pid": 100, "comm": "msedge"},
                    {"cpu_pct_of_one_core": 6.5, "pid": 101, "comm": "msedge"},
                    {"cpu_pct_of_one_core": 12.0, "pid": 102, "comm": "claude"},
                    {"cpu_pct_of_one_core": 9.0, "pid": 103, "comm": "python3"},
                    {"cpu_pct_of_one_core": 7.0, "pid": 104, "comm": "kworker/u16:2"},
                ]
            },
            "omarchy": {
                "running_user_services": [
                    "pipewire.service",
                    "omarchy-shell.service",
                    "voxtype.service",
                    "syncthing.service",
                ]
            },
        }
        bg = doctor.analyze_background_drains(bg_snap)
        self.assertEqual(len(bg["busy_apps"]), 1)
        self.assertEqual(bg["busy_apps"][0]["name"], "Microsoft Edge")
        self.assertAlmostEqual(bg["busy_apps"][0]["cpu_pct"], 14.5, places=1)
        self.assertEqual(len(bg["observer_apps"]), 1)
        self.assertEqual(bg["observer_apps"][0]["name"], "AI coding assistant")
        self.assertEqual([s["unit"] for s in bg["optional_services"]], ["voxtype.service", "syncthing.service"])

        # Wizard gauge & background actions render cleanly
        gauge = wizard.format_target_gauge(tgt)
        self.assertTrue(any("/100" in ln for ln in gauge))
        bg_actions = wizard.build_background_actions(bg)
        self.assertEqual(bg_actions[0][0], "disable_svc:voxtype.service")
        self.assertEqual(bg_actions[1][0], "disable_svc:syncthing.service")

        # 3. Doctor recognizes omarchy-watts built-in idleDim setting as PASS
        builtin_snap = {
            "hardware": {"vendor": "LENOVO", "product": "X1", "cpu": "11th Gen Intel(R) Core(TM) i5-1130G7"},
            "batteries": [{"name": "BAT0", "full_wh": 50.0}],
            "sampling": {
                "states": ["Discharging"],
                "watts_median": 4.2,
                "total_full_wh": 50.0,
                "top_cpu": bg_snap["sampling"]["top_cpu"],
            },
            "display": {"backlights": [{"device": "intel_backlight", "pct": 30.0}], "keyboard_backlights": []},
            "power_policies": {"wifi_power_save": {"wlan0": "Power save: on"}, "nvme": [], "powerprofilesctl": "power-saver"},
            "omarchy": {
                "idle": {"screensaver": 0, "lock": 180},
                "user_plugins": [{"id": "omarchy-watts", "enabled": True, "kinds": ["service", "bar-widget"]}],
                "watts_settings": {"idleDim": True, "idleDimTimeout": 60, "idleDimPercent": 10},
                "running_user_services": bg_snap["omarchy"]["running_user_services"],
            },
            "platform_inventory": {"hyprland_options": {}, "gpu_power": {"hybrid_gpu": False, "active_dgpus": []}, "power_services": {"stdout": ""}},
        }
        report = doctor.analyze_report(builtin_snap)
        by_id = {f["id"]: f for f in report["findings"]}
        self.assertEqual(by_id["idle-dim-service"]["severity"], "PASS")
        self.assertIn("omarchy-watts", by_id["idle-dim-service"]["title"])
        self.assertIn("busy-background-apps", by_id)
        self.assertIn("optional-background-services", by_id)

        # 4. tune.py enables built-in omarchy-watts settings.json cleanly & reverts it without touching local.idle-dim
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            state_dir = Path(tmp) / "state"
            (home / ".config/omarchy/plugins/omarchy-watts").mkdir(parents=True)
            (home / ".config/omarchy/plugins/omarchy-watts/Service.qml").write_text("import QtQuick\nItem {}\n")
            ctx = tune.TuneContext(root=Path(tmp) / "root", home=home, state_dir=state_dir, run_system_cmds=False)
            res = tune.apply_recipe(ctx, "idle-dim-service")
            self.assertEqual(res["status"], "applied")
            settings_file = state_dir / "settings.json"
            self.assertTrue(settings_file.is_file())
            self.assertTrue(json.loads(settings_file.read_text())["idleDim"])
            self.assertFalse((home / ".config/omarchy/plugins/local.idle-dim").exists())

            rev = tune.revert_recipe(ctx, "idle-dim-service")
            self.assertEqual(rev["status"], "reverted")
            self.assertFalse(settings_file.exists())

        # 5. AI skill bridge surfaces when core settings are done but draw is still above target
        high_but_clean_doc = {
            "analysis": {
                "summary": {
                    "laptop": "ThinkPad X1 Nano",
                    "panel_type": "ips",
                    "has_battery": True,
                    "on_battery": True,
                    "watts_median": 5.8,
                    "full_wh": 50.0,
                    "est_hours": 8.6,
                    "quick_win_recipes": [],
                    "idle_target": {
                        "class_label": "Ultrabook",
                        "target_low_w": 3.0,
                        "target_high_w": 4.5,
                        "score_pct": 69,
                        "tier": "close",
                        "status_line": "1.3 W from the target zone",
                    },
                },
                "findings": [],
            },
            "snapshot": {"display": {"keyboard_backlights": []}},
        }
        st_high = wizard.summarize_human_status(high_but_clean_doc)
        high_keys = [k for k, _ in wizard.build_home_actions(st_high)]
        self.assertIn("quiet_idle", high_keys)
        self.assertIn("ai_deep_dive", high_keys)
        prompt = wizard.build_ai_prompt(high_but_clean_doc)
        self.assertIn("5.8 W", prompt)
        self.assertIn("3.0–4.5 W", prompt)
        self.assertIn("battery-efficiency", prompt)

        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp)
            self.assertFalse(wizard.is_ai_skill_installed(fake_home))
            (fake_home / ".agents/skills/battery-efficiency").mkdir(parents=True)
            (fake_home / ".agents/skills/battery-efficiency/SKILL.md").write_text("# skill\n")
            self.assertTrue(wizard.is_ai_skill_installed(fake_home))

        # 6. Measurement hygiene rejects CPU spikes, unstable watts, and refuses tainted winners
        from battery import assess_window_quality, compute_cpu_activity

        snap_a = {"100": ("msedge", 100), "101": ("foot", 50), "102": ("python3", 10)}
        snap_b = {"100": ("msedge", 350), "101": ("foot", 200), "102": ("python3", 500)}
        # Over 10s at hz=100: msedge = 25% core, foot = 15% core (ignored during motion), python3 ignored
        cpu_act = compute_cpu_activity(snap_a, snap_b, dt=10.0, hz=100, ignore_comms=("foot",))
        self.assertAlmostEqual(cpu_act["total_cpu_pct"], 25.0, places=1)
        self.assertEqual(cpu_act["top_culprits"][0]["comm"], "msedge")

        q_noisy = assess_window_quality([5.0, 5.1, 5.0, 5.2, 5.1], cpu_act)
        self.assertFalse(q_noisy["clean"])
        self.assertTrue(any("msedge" in r for r in q_noisy["reasons"]))

        q_unstable = assess_window_quality([4.0, 4.1, 7.5, 4.2, 7.8, 4.0], {"total_cpu_pct": 2.0, "top_culprits": []})
        self.assertFalse(q_unstable["clean"])
        self.assertTrue(any("IQR" in r for r in q_unstable["reasons"]))

        q_clean = assess_window_quality([4.5, 4.6, 4.5, 4.6, 4.55], {"total_cpu_pct": 3.0, "top_culprits": []})
        self.assertTrue(q_clean["clean"])

        # Visuals & themes refuse to recommend cutting/switching on noisy trials
        noisy_scorecard = audit_visuals.summarize_visual_budget(
            [{"name": "blur", "baseline_w": 7.0, "candidate_w": 5.5, "quality_clean": False}],
            full_wh=50.0,
        )
        self.assertEqual(noisy_scorecard[0]["verdict"], "inconclusive-noisy")
        self.assertEqual(wizard.build_visuals_post_actions({"scorecard": noisy_scorecard, "trials": []}), [])

        noisy_theme_actions = wizard.build_theme_post_actions(
            {
                "discovered": {"active_theme": "light"},
                "recommendations": {"panel": {"panel_type": "oled"}},
                "live_measurement": {
                    "theme_a": "light",
                    "theme_b": "dark",
                    "delta_b_minus_a_w": -1.2,
                    "estimated_hours_change": 2.0,
                    "confidence": "low",
                },
            },
            on_battery=True,
        )
        self.assertEqual(len(noisy_theme_actions), 1)
        self.assertEqual(noisy_theme_actions[0][0], "keep")

        # Display curve refuses to recommend a brightness knee if a knee step was noisy
        tainted_curve = audit_display.summarize_brightness_curve(
            [
                {"pct": 35, "watts_median": 4.5, "quality": {"clean": True, "reasons": []}},
                {"pct": 60, "watts_median": 4.9, "quality": {"clean": True, "reasons": []}},
                {"pct": 85, "watts_median": 8.0, "quality": {"clean": False, "reasons": ["Background CPU"]}},
            ],
            full_wh=50.0,
        )
        self.assertTrue(tainted_curve["low_confidence"])
        self.assertIsNone(tainted_curve["recommended_pct"])
        self.assertEqual(tainted_curve["noisy_steps"], [85])

    def test_radios_video_decode_firmware_and_bios_collector(self):
        doctor = load("doctor")
        pi = load("platform_inventory")

        # 1. Bluetooth discovering, disconnected Wi-Fi, missing VA-API driver, mpv without hwdec, firmware updates, quickshare orphan
        snap = {
            "hardware": {"vendor": "LENOVO", "product": "X1", "cpu": "11th Gen Intel(R) Core(TM) i5-1130G7"},
            "batteries": [{"name": "BAT0", "full_wh": 50.0}],
            "sampling": {"states": ["Discharging"], "watts_median": 4.2, "total_full_wh": 50.0, "top_cpu": []},
            "display": {"backlights": [{"device": "intel_backlight", "pct": 35.0}], "keyboard_backlights": []},
            "power_policies": {"wifi_power_save": {"wlp0s20f3": "Power save: on"}, "nvme": [], "powerprofilesctl": "power-saver"},
            "omarchy": {
                "idle": {"screensaver": 0, "lock": 180},
                "user_plugins": [
                    {"id": "omarchy-watts", "enabled": True, "kinds": ["service", "bar-widget"]},
                    {"id": "macondo.quickshare", "enabled": False, "kinds": ["service", "bar-widget"]},
                ],
                "watts_settings": {"idleDim": True, "idleDimTimeout": 60, "idleDimPercent": 10},
                "running_user_services": ["omarchy-quickshare.service"],
            },
            "platform_inventory": {
                "hyprland_options": {},
                "gpu_drivers": [{"card": "card1", "driver": "i915"}],
                "gpu_power": {"hybrid_gpu": False, "active_dgpus": []},
                "power_services": {"stdout": ""},
                "video_decode": {
                    "vainfo": None,
                    "vaapi_drivers": [],
                    "browser_flag_files": {},
                    "mpv": {"installed": True, "hwdec": None, "config_path": None},
                },
                "radio_state": {
                    "bluetooth": {
                        "powered": True,
                        "discovering": True,
                        "discoverable": False,
                        "connected_count": 0,
                        "usb_bt_devices": [{"device": "3-10", "vendor_product": "8087:0026", "runtime_status": "active"}],
                    },
                    "wifi_interfaces": [{"name": "wlp0s20f3", "operstate": "down", "connected": False, "rfkill_blocked": False}],
                    "wifi_disconnected_powered": True,
                },
                "firmware_updates": {
                    "available": True,
                    "updates": [{"name": "System Firmware", "current_version": "0.1.70", "latest_version": "0.1.72", "urgency": "high"}],
                },
            },
        }
        rep = doctor.analyze_report(snap)
        by_id = {f["id"]: f for f in rep["findings"]}
        self.assertEqual(by_id["bluetooth-discovering"]["severity"], "ADVISORY")
        self.assertIn("USB/xHCI active", by_id["bluetooth-discovering"]["title"])
        self.assertEqual(by_id["wifi-disconnected-scanning"]["severity"], "ADVISORY")
        self.assertEqual(by_id["vaapi-video-decode"]["severity"], "ADVISORY")
        self.assertEqual(by_id["mpv-hwdec"]["severity"], "ADVISORY")
        self.assertEqual(by_id["firmware-updates"]["severity"], "ADVISORY")
        self.assertIn("0.1.70→0.1.72", by_id["firmware-updates"]["title"])
        opt_svcs = rep["summary"]["background_drains"]["optional_services"]
        self.assertEqual(opt_svcs[0]["unit"], "omarchy-quickshare.service")
        self.assertIn("macondo.quickshare", opt_svcs[0]["why"])

        # 2. Healthy idle BT + VA-API driver installed + mpv configured -> PASS, no advisories
        snap["platform_inventory"]["radio_state"]["bluetooth"]["discovering"] = False
        snap["platform_inventory"]["radio_state"]["bluetooth"]["usb_bt_devices"][0]["runtime_status"] = "suspended"
        snap["platform_inventory"]["radio_state"]["wifi_disconnected_powered"] = False
        snap["platform_inventory"]["video_decode"]["vaapi_drivers"] = ["iHD_drv_video.so"]
        snap["platform_inventory"]["video_decode"]["mpv"]["hwdec"] = "vaapi"
        snap["platform_inventory"]["firmware_updates"]["updates"] = []
        rep_ok = doctor.analyze_report(snap)
        ok_by_id = {f["id"]: f for f in rep_ok["findings"]}
        self.assertEqual(ok_by_id["bluetooth-idle"]["severity"], "PASS")
        self.assertEqual(ok_by_id["vaapi-video-decode"]["severity"], "PASS")
        self.assertNotIn("bluetooth-discovering", ok_by_id)
        self.assertNotIn("wifi-disconnected-scanning", ok_by_id)
        self.assertNotIn("mpv-hwdec", ok_by_id)
        self.assertNotIn("firmware-updates", ok_by_id)

        # 3. video_decode_info detects Edge flags, VA-API drivers, and mpv hwdec from fake FS
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            (t / ".config/mpv").mkdir(parents=True)
            (t / ".config/microsoft-edge-stable-flags.conf").write_text("--ozone-platform=wayland\n")
            (t / ".config/mpv/mpv.conf").write_text("# comment\nhwdec=vaapi\n")
            dri = t / "dri"
            dri.mkdir()
            (dri / "iHD_drv_video.so").write_text("")
            vd = pi.video_decode_info(home=t, dri_dirs=[dri])
            self.assertIn("microsoft-edge-stable-flags.conf", vd["browser_flag_files"])
            self.assertIn("iHD_drv_video.so", vd["vaapi_drivers"])
            self.assertEqual(vd["mpv"]["hwdec"], "vaapi")

            # 4. capture_bios_attributes records power/sleep fields and strictly skips passwords/keys
            fw_root = t / "firmware-attributes" / "thinklmi" / "attributes"
            for name, val, pos in (
                ("SleepState", "Windows10", "Windows10;Linux"),
                ("CPUPowerManagement", "Automatic", "Disable;Automatic"),
                ("BIOSPasswordAtReboot", "Enable", "Disable;Enable"),
                ("USBKeyProvisioning", "Disable", "Disable;Enable"),
            ):
                d = fw_root / name
                d.mkdir(parents=True)
                (d / "current_value").write_text(val + "\n")
                (d / "possible_values").write_text(pos + "\n")
            out_dir = t / "out"
            out_dir.mkdir()
            bios = collect.capture_bios_attributes(out_dir, root=t / "firmware-attributes")
            self.assertIn("SleepState", bios["thinklmi"])
            self.assertIn("CPUPowerManagement", bios["thinklmi"])
            self.assertNotIn("BIOSPasswordAtReboot", bios["thinklmi"])
            self.assertNotIn("USBKeyProvisioning", bios["thinklmi"])
            self.assertTrue((out_dir / "bios_attributes.json").is_file())


if __name__ == "__main__":
    unittest.main()


"""Hardware-independent regression tests: python3 -m unittest discover -s skills/battery-efficiency/tests -v"""
import importlib.util
import sys
import tempfile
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

if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Shared, zero-dependency Linux battery discovery, power, and energy accounting.

Handles:
- System battery discovery (excluding peripheral `scope=Device` batteries)
- Multi-battery laptops (summing discharging batteries)
- Signed `power_now` / `current_now` drivers (e.g. Apple Silicon `macsmc-battery`)
- `charge_now` + `voltage_now` fallback when `energy_now` is not exposed
- Real-world battery hours calculations from measured `full_wh`
"""

from __future__ import annotations

import os
import statistics
import time
from pathlib import Path


def read_text(path: Path) -> str:
    try:
        return path.read_text(errors="replace").strip()
    except OSError:
        return ""


def read_int(path: Path) -> int | None:
    raw = read_text(path)
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def parse_uevent(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in read_text(path).splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k] = v
    return out


def discover_system_batteries(root: Path = Path("/sys/class/power_supply")) -> list[Path]:
    """Return sorted sysfs paths for present system batteries (excluding Device scope)."""
    bats: list[Path] = []
    if not root.is_dir():
        return bats
    for d in sorted(root.iterdir()):
        if not d.is_dir():
            continue
        if read_text(d / "type") != "Battery":
            continue
        if read_text(d / "scope") == "Device":
            continue
        if read_text(d / "present") == "0":
            continue
        if (d / "uevent").is_file() or (d / "status").is_file():
            bats.append(d)
    return bats


def _field_float(fields: dict[str, str], key: str, path: Path | None = None) -> float | None:
    raw = fields.get(key)
    if raw is None and path is not None:
        raw = read_text(path) or None
    if raw is None or raw == "":
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def battery_energy_uwh(bat: Path, fields: dict[str, str] | None = None) -> int | None:
    """Return remaining energy in micro-watt-hours (µWh), falling back to charge * voltage."""
    f = fields if fields is not None else parse_uevent(bat / "uevent")
    energy = _field_float(f, "POWER_SUPPLY_ENERGY_NOW", bat / "energy_now")
    if energy is not None and energy >= 0:
        return int(round(energy))

    charge = _field_float(f, "POWER_SUPPLY_CHARGE_NOW", bat / "charge_now")
    voltage = _field_float(f, "POWER_SUPPLY_VOLTAGE_NOW", bat / "voltage_now")
    if voltage is None:
        voltage = _field_float(f, "POWER_SUPPLY_VOLTAGE_MIN_DESIGN", bat / "voltage_min_design")
    if charge is not None and voltage is not None and charge >= 0 and voltage > 0:
        # µAh * µV / 1e6 = µWh
        return int(round(charge * voltage / 1e6))
    return None


def _capacity_wh(bat: Path, fields: dict[str, str], energy_key: str, charge_key: str) -> float | None:
    energy = _field_float(fields, energy_key)
    if energy is not None and energy > 0:
        return round(energy / 1e6, 2)
    charge = _field_float(fields, charge_key)
    voltage = _field_float(fields, "POWER_SUPPLY_VOLTAGE_MIN_DESIGN")
    if voltage is None or voltage <= 0:
        voltage = _field_float(fields, "POWER_SUPPLY_VOLTAGE_NOW")
    if charge is not None and voltage is not None and charge > 0 and voltage > 0:
        return round(charge * voltage / 1e12, 2)
    return None


def battery_watts_sample(bats: list[Path]) -> tuple[str, float | None]:
    """Sample total discharging wattage across all system batteries.

    Returns `(status, watts)` where `watts` is `None` unless discharging with valid readings
    and no battery is simultaneously charging.
    """
    total = 0.0
    any_discharging = False
    any_charging = False
    all_discharging_valid = True
    fallback_state = ""

    for d in bats:
        fields = parse_uevent(d / "uevent")
        if fields.get("POWER_SUPPLY_PRESENT") == "0":
            continue
        status = fields.get("POWER_SUPPLY_STATUS") or read_text(d / "status")
        if not fallback_state and status:
            fallback_state = status
        if status == "Charging":
            any_charging = True
        if status == "Discharging":
            any_discharging = True
            w: float | None = None
            power = _field_float(fields, "POWER_SUPPLY_POWER_NOW", d / "power_now")
            if power is not None:
                w = abs(power) / 1e6
            else:
                cur = _field_float(fields, "POWER_SUPPLY_CURRENT_NOW", d / "current_now")
                volt = _field_float(fields, "POWER_SUPPLY_VOLTAGE_NOW", d / "voltage_now")
                if cur is not None and volt is not None:
                    w = abs(cur) * abs(volt) / 1e12
            if w is not None and w >= 0:
                total += w
            else:
                all_discharging_valid = False

    if any_charging:
        return "Charging", None
    if any_discharging:
        return "Discharging", (round(total, 3) if all_discharging_valid else None)
    return (fallback_state or "Unknown"), None


def battery_metadata(bats: list[Path]) -> list[dict]:
    """Return detailed static/health metadata for each system battery."""
    items: list[dict] = []
    for d in bats:
        f = parse_uevent(d / "uevent")
        design_raw = f.get("POWER_SUPPLY_ENERGY_FULL_DESIGN") or f.get("POWER_SUPPLY_CHARGE_FULL_DESIGN")
        full_raw = f.get("POWER_SUPPLY_ENERGY_FULL") or f.get("POWER_SUPPLY_CHARGE_FULL")
        health = None
        if design_raw and full_raw:
            try:
                if float(design_raw) > 0:
                    health = round(100.0 * float(full_raw) / float(design_raw), 1)
            except ValueError:
                pass
        design_wh = _capacity_wh(d, f, "POWER_SUPPLY_ENERGY_FULL_DESIGN", "POWER_SUPPLY_CHARGE_FULL_DESIGN")
        full_wh = _capacity_wh(d, f, "POWER_SUPPLY_ENERGY_FULL", "POWER_SUPPLY_CHARGE_FULL")
        energy_uwh = battery_energy_uwh(d, f)
        end_thresh = read_int(d / "charge_control_end_threshold")
        start_thresh = read_int(d / "charge_control_start_threshold")
        items.append(
            {
                "name": d.name,
                "status": f.get("POWER_SUPPLY_STATUS") or read_text(d / "status"),
                "capacity_pct": f.get("POWER_SUPPLY_CAPACITY") or read_text(d / "capacity"),
                "cycle_count": f.get("POWER_SUPPLY_CYCLE_COUNT") or read_text(d / "cycle_count"),
                "design_wh": design_wh,
                "full_wh": full_wh,
                "energy_now_wh": round(energy_uwh / 1e6, 2) if energy_uwh is not None else None,
                "health_pct": health,
                "model": f.get("POWER_SUPPLY_MODEL_NAME", ""),
                "charge_control_start_threshold": start_thresh,
                "charge_control_end_threshold": end_thresh,
            }
        )
    return items


def total_full_wh(metadata: list[dict]) -> float | None:
    """Sum `full_wh` across batteries (falling back to `design_wh` if `full_wh` missing)."""
    vals = [
        b["full_wh"] if b.get("full_wh") is not None else b.get("design_wh")
        for b in metadata
    ]
    valid = [float(v) for v in vals if v is not None and float(v) > 0]
    return round(sum(valid), 2) if valid else None


def hours_at_watts(full_wh: float | None, watts: float | None) -> float | None:
    """Estimated full-charge runtime in hours at a steady discharge wattage."""
    if full_wh is None or watts is None or full_wh <= 0 or watts <= 0:
        return None
    return round(full_wh / watts, 2)


def hours_gained(full_wh: float | None, before_w: float | None, after_w: float | None) -> float | None:
    """Estimated extra runtime hours when reducing steady draw from before_w to after_w."""
    h_before = hours_at_watts(full_wh, before_w)
    h_after = hours_at_watts(full_wh, after_w)
    if h_before is None or h_after is None:
        return None
    return round(h_after - h_before, 2)


# ---------------------------------------------------------------------------
# Measurement hygiene & noise rejection (zero-dependency /proc CPU + IQR check)
# ---------------------------------------------------------------------------

_IGNORE_CPU_PREFIXES = (
    "python",
    "kworker",
    "ksoftirqd",
    "rcu_",
    "migration",
    "irq/",
    "kswapd",
    "jbd2",
    "watchdog",
    "cpuhp",
)


def proc_cpu_snapshot() -> dict[str, tuple[str, int]]:
    """Snapshot per-PID (comm, utime+stime ticks) from /proc without spawning subprocesses."""
    out: dict[str, tuple[str, int]] = {}
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return out
    for pid_dir in proc_root.iterdir():
        if not pid_dir.name.isdigit():
            continue
        try:
            raw = (pid_dir / "stat").read_text()
            lpar = raw.find("(")
            rpar = raw.rfind(")")
            if lpar < 0 or rpar <= lpar:
                continue
            comm = raw[lpar + 1 : rpar]
            rest = raw[rpar + 2 :].split()
            ticks = int(rest[11]) + int(rest[12])
            out[pid_dir.name] = (comm, ticks)
        except (OSError, ValueError, IndexError):
            continue
    return out


def compute_cpu_activity(
    snap_a: dict[str, tuple[str, int]],
    snap_b: dict[str, tuple[str, int]],
    dt: float,
    *,
    hz: int | None = None,
    ignore_comms: tuple[str, ...] = (),
) -> dict:
    """Compute aggregated user-process CPU % of one core between two /proc snapshots."""
    clk = hz if hz is not None else os.sysconf("SC_CLK_TCK")
    elapsed = max(float(dt), 0.001)
    ignore_low = tuple(c.lower() for c in ignore_comms)

    by_comm: dict[str, float] = {}
    for pid, (comm, ticks_b) in snap_b.items():
        if pid not in snap_a:
            continue
        delta = ticks_b - snap_a[pid][1]
        if delta <= 0:
            continue
        low = comm.lower()
        if any(low.startswith(p) for p in _IGNORE_CPU_PREFIXES):
            continue
        if any(low == ig or low.startswith(ig) for ig in ignore_low):
            continue
        pct = 100.0 * delta / clk / elapsed
        by_comm[comm] = by_comm.get(comm, 0.0) + pct

    total_pct = round(sum(by_comm.values()), 1)
    top_culprits = [
        {"comm": comm, "cpu_pct": round(pct, 1)}
        for comm, pct in sorted(by_comm.items(), key=lambda kv: kv[1], reverse=True)
        if pct >= 5.0
    ][:3]
    return {"total_cpu_pct": total_pct, "top_culprits": top_culprits}


def assess_window_quality(
    samples: list[float],
    cpu_info: dict | None = None,
    *,
    max_total_cpu_pct: float = 18.0,
    max_single_cpu_pct: float = 12.0,
    max_iqr_w: float = 1.2,
) -> dict:
    """Assess whether a wattage measurement window is clean or tainted by background noise."""
    reasons: list[str] = []
    cpu_info = cpu_info or {}
    total_cpu = float(cpu_info.get("total_cpu_pct") or 0.0)
    culprits = list(cpu_info.get("top_culprits") or [])

    single_peak = max((float(c.get("cpu_pct") or 0.0) for c in culprits), default=0.0)
    if total_cpu >= max_total_cpu_pct or single_peak >= max_single_cpu_pct:
        who = ", ".join(f"{c['comm']} {c['cpu_pct']:.0f}%" for c in culprits[:2])
        detail = f" ({who})" if who else ""
        reasons.append(f"Background CPU activity {total_cpu:.0f}% of a core{detail}")

    iqr_w = 0.0
    if len(samples) >= 5:
        qs = statistics.quantiles(samples, n=4)
        iqr_w = round(qs[2] - qs[0], 2)
        if iqr_w >= max_iqr_w:
            reasons.append(f"Unstable wattage readings (IQR {iqr_w:.2f} W)")

    return {
        "clean": len(reasons) == 0,
        "reasons": reasons,
        "total_cpu_pct": round(total_cpu, 1),
        "top_culprits": culprits,
        "iqr_w": iqr_w,
    }


def check_background_quiet_preflight(
    seconds: float = 3.0,
    *,
    ignore_comms: tuple[str, ...] = (),
    verbose: bool = True,
) -> dict:
    """Quick pre-sweep noise check so users get warned if an app is actively spiking CPU."""
    snap_a = proc_cpu_snapshot()
    t0 = time.monotonic()
    time.sleep(max(0.5, seconds))
    dt = time.monotonic() - t0
    snap_b = proc_cpu_snapshot()
    cpu_info = compute_cpu_activity(snap_a, snap_b, dt, ignore_comms=ignore_comms)
    quality = assess_window_quality([], cpu_info)
    if verbose and not quality["clean"]:
        who = ", ".join(f"{c['comm']} (~{c['cpu_pct']:.0f}%)" for c in quality["top_culprits"][:2])
        detail = who or f"{quality['total_cpu_pct']:.0f}% core"
        print(
            f"  Heads up: background CPU is busy right now ({detail}).\n"
            f"  Results will be cleaner if you pause busy tabs/apps (noisy steps will auto-retry once).",
            flush=True,
        )
    return quality


def sample_battery_window_guarded(
    bats: list[Path],
    settle_secs: int,
    sample_secs: int,
    *,
    interval: float = 2.0,
    max_retries: int = 1,
    retry_cooldown_secs: int = 10,
    ignore_comms: tuple[str, ...] = (),
    label: str = "",
    verbose: bool = True,
) -> dict:
    """Settle and sample battery watts while checking /proc CPU and watt stability.

    If a transient background spike taints a window, waits briefly and retries once,
    keeping whichever attempt was cleaner and tagging `quality.clean` honestly.
    """
    best: dict | None = None
    retried = False

    for attempt in range(max(1, max_retries + 1)):
        wait_secs = settle_secs if attempt == 0 else retry_cooldown_secs
        if wait_secs > 0:
            time.sleep(wait_secs)

        snap_a = proc_cpu_snapshot()
        t0 = time.monotonic()
        samples: list[float] = []
        deadline = t0 + max(1, sample_secs)
        while time.monotonic() < deadline:
            st, w = battery_watts_sample(bats)
            if st == "Discharging" and w is not None:
                samples.append(w)
            time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
        dt = time.monotonic() - t0
        snap_b = proc_cpu_snapshot()

        cpu_info = compute_cpu_activity(snap_a, snap_b, dt, ignore_comms=ignore_comms)
        quality = assess_window_quality(samples, cpu_info)
        res = {
            "samples": len(samples),
            "watts_median": round(statistics.median(samples), 2) if samples else None,
            "watts_min": round(min(samples), 2) if samples else None,
            "watts_max": round(max(samples), 2) if samples else None,
            "quality": quality,
            "retried": retried,
        }

        if best is None:
            best = res
        elif res["quality"]["clean"] and not best["quality"]["clean"]:
            best = res
        elif (
            res["quality"]["clean"] == best["quality"]["clean"]
            and res["quality"]["total_cpu_pct"] < best["quality"]["total_cpu_pct"]
        ):
            best = res

        if res["quality"]["clean"]:
            return res

        if attempt < max_retries:
            retried = True
            if verbose:
                reason = "; ".join(quality["reasons"])
                tag = f" during '{label}'" if label else ""
                print(
                    f"  ↳ Noise detected{tag} ({reason}) — waiting {retry_cooldown_secs}s to re-measure cleanly...",
                    flush=True,
                )

    assert best is not None
    best["retried"] = retried
    return best

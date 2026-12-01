"""Read-only Xe telemetry. Missing attributes are unknown, not zero."""
from pathlib import Path
import time
import json
import re

def read(path):
    try:
        return path.read_text().strip()
    except OSError:
        return None

def number(path):
    try:
        return int(read(path))
    except (TypeError, ValueError):
        return None

def devices(root=Path("/sys/class/drm")):
    result = []
    for card in sorted(root.glob("card*")):
        if not re.fullmatch(r"card\d+", card.name):
            continue
        dev = card / "device"
        if not (dev / "driver").exists():
            continue
        result.append((card.name, dev.resolve(), (dev / "driver").resolve().name))
    return result

def xe_gts(dev):
    return sorted(set(dev.glob("tile*/gt*")) | set(dev.glob("gt*")))

def residency_percent(before, after, elapsed_ms):
    if before is None or after is None or elapsed_ms <= 0:
        return None
    delta = after - before
    if delta < 0 or delta > elapsed_ms:
        return None
    return round(100 * delta / elapsed_ms, 2)

def sample_xe(out, duration, stop, cards, interval=5):
    previous = {}
    deadline = time.monotonic() + duration
    with out.open("w") as f:
        while not stop.is_set() and time.monotonic() < deadline:
            rows = []
            for card, dev, driver in cards:
                if driver != "xe":
                    continue
                for gt in xe_gts(dev):
                    idle = gt / "gtidle"
                    freq = gt / "freq0"
                    if not idle.is_dir() and not freq.is_dir():
                        continue
                    now = time.monotonic()
                    key = str(gt)
                    value = number(idle / "idle_residency_ms")
                    old, old_t = previous.get(key, (None, now))
                    previous[key] = (value, now)
                    rows.append({
                        "card": card, "gt": str(gt.relative_to(dev)),
                        "name": read(idle / "name"),
                        "idle_status": read(idle / "idle_status"),
                        "idle_residency_ms": value,
                        "interval_idle_pct": residency_percent(old, value, (now-old_t)*1000),
                        "runtime_status": read(dev / "power/runtime_status"),
                        "frequency_mhz": {name: number(freq / name) for name in
                            ("act_freq", "cur_freq", "min_freq", "max_freq", "rpn_freq", "rp0_freq")},
                    })
            f.write(json.dumps({"t": time.time(), "gts": rows}) + "\n")
            f.flush()
            stop.wait(min(interval, max(0, deadline-time.monotonic())))

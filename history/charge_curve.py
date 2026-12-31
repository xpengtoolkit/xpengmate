"""EVConduit's sampled charge curve is not a cumulative energy meter."""
from __future__ import annotations

import math

# A decimated source session normally has far fewer points. Hold larger payloads for review.
MAX_SAMPLES = 86_400
FIELDS = {"input_kw": "power_kw", "soc": "soc_pct", "volt": "pack_volt_v", "amp": "pack_amp_a",
          "temp": "pack_temp_c"}

def measurement(value):
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("boolean is not a charge curve measurement")
    try:
        n = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("invalid charge curve number") from exc
    if not math.isfinite(n):
        raise ValueError("nonfinite charge curve number")
    return n

def validated(curve, duration=None):
    if not isinstance(curve, dict) or not isinstance(curve.get("t"), list):
        raise ValueError("missing EVConduit curve offsets")
    times = curve["t"]
    if len(times) > MAX_SAMPLES:
        raise ValueError("EVConduit charge curve exceeds sample limit")
    clean = {}
    for field in ("t", *FIELDS):
        if field not in curve:
            continue
        values = curve[field]
        if not isinstance(values, list) or len(values) != len(times):
            raise ValueError("unaligned EVConduit charge curve array")
        clean[field] = [measurement(v) for v in values]
    previous = None
    for value in clean["t"]:
        if (value is None or value < 0 or (duration is not None and value > duration)
                or (previous is not None and value <= previous)):
            raise ValueError("EVConduit curve offset outside ordered session")
        previous = value
    if "stride" in curve:
        stride = measurement(curve["stride"])
        if stride is None or stride <= 0:
            raise ValueError("invalid EVConduit curve stride")
        clean["stride"] = stride  # metadata, not proof of continuous sampling
    return clean

def build_curve(curve):
    """Keep the signed raw measurements; a single observed point is still evidence."""
    samples = curve.get("samples")
    if not isinstance(samples, list) or len(samples) > MAX_SAMPLES:
        raise ValueError("invalid EVConduit curve samples")
    if not samples:
        return None
    if not all(isinstance(s, dict) for s in samples):
        raise ValueError("invalid EVConduit charge sample")
    arrays = {"t": [s.get("t_seconds") for s in samples]}
    for key, field in FIELDS.items():
        if any(field in s for s in samples):
            arrays[key] = [s.get(field) for s in samples]
    if "stride" in curve:
        arrays["stride"] = curve["stride"]
    return validated(arrays)

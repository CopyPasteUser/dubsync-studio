"""Small, explicit filter graph optimizations for aligned audio."""
from __future__ import annotations

import math


def delay_filter(delay_ms: int) -> str:
    """Apply integer delay and use a continuous sample clock after inserted silence."""
    if delay_ms < 0:
        raise ValueError("Negative audio delay")
    return f"adelay={delay_ms}:all=1,asetpts=N/SR/TB," if delay_ms else ""


def tempo_filter(slope: float) -> str:
    """Emit atempo only when time-stretching is actually needed."""
    if not math.isfinite(slope) or not 0.5 <= slope <= 2.0:
        raise ValueError(f"Invalid audio slope: {slope}")
    tempo = 1.0 / slope
    if abs(tempo - 1.0) < 1e-6:
        return ""
    formatted = f"{tempo:.9f}".rstrip("0").rstrip(".") or "1"
    return f"atempo={formatted},"

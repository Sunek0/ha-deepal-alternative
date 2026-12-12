"""Small value guards shared by the integration modules."""

from __future__ import annotations

import math
from typing import Any, Optional


def as_number(value: Any) -> Optional[float]:
    """Return a finite number, or None for missing, text or bool values."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None

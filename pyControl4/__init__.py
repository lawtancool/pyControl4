from __future__ import annotations

from typing import Any

from pyControl4.director import C4Director


def parse_c4_bool(value: Any) -> bool | None:
    """Parse a Control4 boolean variable value safely.

    Control4 Director may return booleans as bool, int (0/1), or strings
    like "0", "1", "true", "false". Python's ``bool("0")`` is True, so
    explicit normalization is required.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized == "undefined":
            return None
        if normalized in ("1", "true", "yes", "on"):
            return True
        if normalized in ("0", "false", "no", "off", ""):
            return False
        try:
            return float(normalized) != 0
        except ValueError:
            return bool(normalized)
    return bool(value)


class C4Entity:
    def __init__(self, director: C4Director, item_id: int):
        """Creates a Control4 object.

        Parameters:
            `director` - A `pyControl4.director.C4Director` object that corresponds
                to the Control4 Director that the device is connected to.

            `item_id` - The Control4 item ID.
        """
        self.director = director
        self.item_id = int(item_id)

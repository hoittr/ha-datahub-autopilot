"""Home Assistant's test helpers, under whichever name this environment has them.

Home Assistant 2026.12 and later publish their own pytest plugin as
``pytest-homeassistant`` (versioned like Home Assistant itself). Up to 2026.10
the same helpers came from ``pytest-homeassistant-custom-component``, which
has no release for anything newer. The tests import from here, so one suite
runs on both.
"""

from __future__ import annotations

try:
    from pytest_homeassistant import common
except ImportError:
    from pytest_homeassistant_custom_component import common

MockConfigEntry = common.MockConfigEntry
async_fire_time_changed = common.async_fire_time_changed

__all__ = ["MockConfigEntry", "async_fire_time_changed"]

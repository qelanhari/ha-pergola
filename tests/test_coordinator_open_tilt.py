"""Full opening (100%) must reach 100% whatever `open_cover_tilt` means.

HA 2026.12 (core #194027): the Overkiz bioclimatic pergola now opens its tilt
to `open_tilt_position` = 60 instead of sending the native open.
"""

from __future__ import annotations

import pytest

pytest.importorskip("pytest_homeassistant")

from homeassistant.core import HomeAssistant

from coordinator_harness import COVER

from pytest_homeassistant.common import async_mock_service


def _set_cover(hass: HomeAssistant, **attributes: int) -> None:
    hass.states.async_set(COVER, "open", {"current_tilt_position": 20, **attributes})


class TestFullOpening:
    async def test_legacy_cover_uses_native_open(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """No `open_tilt_position` attribute (HA < 2026.12): native open."""
        open_ = async_mock_service(hass, "cover", "open_cover_tilt")
        set_tilt = async_mock_service(hass, "cover", "set_cover_tilt_position")
        coordinator = await make_coordinator(tilt=20)

        await coordinator._async_move_and_verify(COVER, 100, wait=0)

        assert (len(open_), len(set_tilt)) == (1, 0)

    async def test_open_tilt_at_100_uses_native_open(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        open_ = async_mock_service(hass, "cover", "open_cover_tilt")
        coordinator = await make_coordinator(tilt=20)
        _set_cover(hass, open_tilt_position=100)

        await coordinator._async_move_and_verify(COVER, 100, wait=0)

        assert len(open_) == 1

    async def test_open_tilt_at_60_sets_position_100(
        self, hass: HomeAssistant, make_coordinator
    ) -> None:
        """HA 2026.12: `open_cover_tilt` would stop at 60 and fail the verify."""
        open_ = async_mock_service(hass, "cover", "open_cover_tilt")
        set_tilt = async_mock_service(hass, "cover", "set_cover_tilt_position")
        coordinator = await make_coordinator(tilt=20)
        _set_cover(hass, open_tilt_position=60)

        await coordinator._async_move_and_verify(COVER, 100, wait=0)

        assert not open_
        assert set_tilt[0].data["tilt_position"] == 100

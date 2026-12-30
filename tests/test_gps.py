"""Test GPS readings and the device tracker exposed to Home Assistant."""

import pytest
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.evolute.api import parse_telemetry
from custom_components.evolute.const import (
    BASE_URL,
    DATA_COORDINATOR,
    DOMAIN,
    REFRESH_URL,
)


@pytest.mark.parametrize(
    ("lat", "lon"),
    [
        (0, "0"),
        (None, 37),
        (55, "invalid"),
        (True, 37),
        (91, 37),
        (55, -181),
        ("nan", 37),
        (55, "inf"),
    ],
)
def test_missing_or_invalid_fix(lat, lon):
    sensors, position = parse_telemetry(
        {"sensors": {"lat": lat, "lon": lon, "batteryPercentage": 73}}
    )
    assert position == {}
    assert sensors["batteryPercentage"] == 73


@pytest.mark.parametrize(("lat", "lon"), [(0, 37), (-55, 0)])
def test_gps_zero_values_and_negative_altitude(lat, lon):
    _, position = parse_telemetry(
        {
            "sensors": {
                "lat": lat,
                "lon": lon,
                "speed": "0",
                "height": "-4.5",
                "course": 0,
                "sats": "0",
            }
        }
    )
    assert position == {
        "lat": lat,
        "lon": lon,
        "speed": 0,
        "height": -4.5,
        "course": 0,
        "sats": 0,
    }


def test_invalid_optional_gps_values_do_not_discard_coordinates():
    _, position = parse_telemetry(
        {
            "sensors": {
                "lat": "55",
                "lon": 37,
                "speed": -1,
                "height": "NaN",
                "course": 401,
                "sats": 1.5,
                "hdop": "inf",
            }
        }
    )
    assert position == {"lat": 55, "lon": 37}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_gps_entities_and_battery_in_home_assistant(hass, requests_mock):
    """Follow one fix and its loss through the coordinator and HA registry."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="car",
        data={"car_id": "car", "access_token": "access", "refresh_token": "refresh"},
    )
    entry.add_to_hass(hass)
    requests_mock.post(REFRESH_URL, json={"accessToken": "a", "refreshToken": "r"})
    requests_mock.get(
        f"{BASE_URL}/car-service/car/v2/car",
        json={"imei": "123456789012345", "vin": "EXAMPLE"},
    )
    url = f"{BASE_URL}/client-bff-service/telemetry/123456789012345"
    requests_mock.get(
        url,
        json={
            "sensors": {
                "lat": "55.25",
                "lon": "37.125",
                "speed": "64.5",
                "height": "184",
                "course": "90",
                "sats": "9",
                "hdop": "2",
                "batteryPercentage": "73",
            }
        },
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    try:
        await hass.async_block_till_done()
        ids = {
            entity.translation_key: entity.entity_id
            for entity in er.async_entries_for_config_entry(
                er.async_get(hass), entry.entry_id
            )
        }
        tracker = hass.states.get(ids["tracker"])
        assert tracker.attributes["source_type"] == "gps"
        assert tracker.attributes["latitude"] == 55.25
        assert tracker.attributes["longitude"] == 37.125
        assert tracker.attributes["gps_accuracy"] == 10
        assert "battery_level" not in tracker.attributes
        for key, value in {
            "speed": 64.5,
            "altitude": 184,
            "course": 90,
            "gps_sats": 9,
            "battery_pct": 73,
        }.items():
            assert float(hass.states.get(ids[key]).state) == value

        requests_mock.get(
            url, json={"sensors": {"lat": 0, "lon": 0, "batteryPercentage": 72}}
        )
        await hass.data[DOMAIN][entry.entry_id][DATA_COORDINATOR].async_refresh()
        await hass.async_block_till_done()
        tracker = hass.states.get(ids["tracker"])
        assert tracker.attributes.get("latitude") is None
        assert tracker.attributes.get("longitude") is None
        for key in ("speed", "altitude", "course", "gps_sats"):
            assert hass.states.get(ids[key]).state == "unknown"
        assert float(hass.states.get(ids["battery_pct"]).state) == 72
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_stop()

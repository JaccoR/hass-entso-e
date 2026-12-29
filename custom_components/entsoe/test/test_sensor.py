"""Regression tests for the average price sensor's recorder attributes."""

import json
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from homeassistant.components.recorder.db_schema import StateAttributes
from homeassistant.core import Event, State

from custom_components.entsoe.sensor import EntsoeSensor, sensor_descriptions


class TestPriceHistory(unittest.TestCase):
    def test_quarter_hour_prices_fit_recorder(self):
        start = datetime(2026, 11, 13, tzinfo=timezone(timedelta(hours=1)))
        prices = [
            {"time": str(start + timedelta(minutes=15 * i)), "price": 0.12345}
            for i in range(192)
        ]
        coordinator = SimpleNamespace(
            config_entry=SimpleNamespace(entry_id="test"),
            data=prices,
            get_prices_today=lambda: prices[:96],
            get_prices_tomorrow=lambda: prices[96:],
            get_prices=lambda: prices,
        )
        description = next(
            d for d in sensor_descriptions("EUR", "kWh") if d.key == "avg_price"
        )
        sensor = EntsoeSensor(coordinator, description)
        sensor._attr_native_value = 0.12345
        attrs = sensor.extra_state_attributes
        self.assertEqual(attrs["prices"], prices)

        state = State(
            "sensor.average_electricity_price",
            "0.12345",
            attrs,
            state_info={"unrecorded_attributes": sensor._unrecorded_attributes},
        )
        event = Event("state_changed", {"entity_id": state.entity_id, "new_state": state})
        saved = json.loads(StateAttributes.shared_attrs_bytes_from_event(event, None))

        self.assertEqual(saved.get("prices_today"), prices[:96])
        self.assertEqual(saved.get("prices_tomorrow"), prices[96:])
        self.assertNotIn("prices", saved)

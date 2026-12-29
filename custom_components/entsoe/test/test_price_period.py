"""Tests for the end of a variable-sized price block."""

import unittest
from datetime import datetime, timedelta, timezone

from custom_components.entsoe.api_client import EntsoeClient


class TestPricePeriod(unittest.TestCase):
    def prices(self, curve, points, end="2026-08-11T22:00Z"):
        document = f"""
        <Publication_MarketDocument>
          <TimeSeries>
            <curveType>{curve}</curveType>
            <Period>
              <timeInterval>
                <start>2026-08-10T22:00Z</start>
                <end>{end}</end>
              </timeInterval>
              <resolution>PT15M</resolution>
              {points}
            </Period>
          </TimeSeries>
        </Publication_MarketDocument>"""
        return EntsoeClient("fake-key", "PT15M").parse_price_document(document)

    def test_repeated_last_quarter_hour(self):
        prices = self.prices("A03", """
            <Point><position>1</position><price.amount>40</price.amount></Point>
            <Point><position>95</position><price.amount>12</price.amount></Point>
        """)
        end = datetime(2026, 8, 11, 22, tzinfo=timezone.utc)
        self.assertEqual(len(prices), 96)
        self.assertEqual(prices[end - timedelta(minutes=15)], 12)
        self.assertNotIn(end, prices)

    def test_no_data_before_first_point(self):
        prices = self.prices("A03", """
            <Point><position>3</position><price.amount>0</price.amount></Point>
        """, end="2026-08-10T23:00Z")
        self.assertEqual(list(prices.values()), [0, 0])

    def test_period_duration_determines_the_number_of_prices(self):
        for hours, end in [(23, "2026-08-11T21:00Z"), (25, "2026-08-11T23:00Z")]:
            with self.subTest(hours=hours):
                prices = self.prices("A03", """
                    <Point><position>1</position><price.amount>12</price.amount></Point>
                """, end=end)
                self.assertEqual(len(prices), hours * 4)

    def test_empty_period(self):
        self.assertEqual(self.prices("A03", ""), {})

    def test_fixed_size_curve_is_not_extended(self):
        prices = self.prices("A01", """
            <Point><position>1</position><price.amount>40</price.amount></Point>
        """)
        self.assertEqual(len(prices), 1)

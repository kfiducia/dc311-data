"""Unit tests for arcgis_client.year_layers (no network: `get` is stubbed).

Run:  python -m unittest discover -s pipeline -p 'test_*.py'
"""
import unittest
from datetime import datetime, timezone
from unittest import mock

import arcgis_client as A

LAYERS = {"layers": [
    {"id": 2, "name": "All Service Requests - 2025"},
    {"id": 3, "name": "All Service Requests - 2026"},
    {"id": 4, "name": "All Service Requests - 2027"},   # published early, still empty
    {"id": 9, "name": "Some Other Layer"},
    {"id": 10, "name": "All Service Requests - draft"},
]}


def at(y, m, d, h=0):
    return datetime(y, m, d, h, tzinfo=timezone.utc)


class YearLayersTest(unittest.TestCase):
    def layers(self, now):
        with mock.patch.object(A, "get", return_value=LAYERS):
            return A.year_layers("svc", now=now)

    def test_next_years_layer_is_left_out_before_it_starts(self):
        got = self.layers(at(2026, 12, 7))
        self.assertEqual(got, {2025: 2, 2026: 3})
        self.assertEqual(max(got), 2026)  # what every caller treats as "current"

    def test_new_year_is_included_once_it_starts_in_utc(self):
        self.assertEqual(max(self.layers(at(2027, 1, 1, 0))), 2027)
        self.assertEqual(max(self.layers(at(2026, 12, 31, 23))), 2026)

    def test_non_year_layers_are_ignored(self):
        self.assertNotIn(9, self.layers(at(2026, 6, 1)).values())
        self.assertNotIn(10, self.layers(at(2026, 6, 1)).values())

    def test_defaults_to_the_real_clock(self):
        with mock.patch.object(A, "get", return_value=LAYERS):
            got = A.year_layers("svc")
        self.assertLessEqual(max(got), datetime.now(timezone.utc).year)


if __name__ == "__main__":
    unittest.main()

"""Unit tests for arcgis_client's year-layer helpers (no network: `get` is stubbed).

Run:  python -m unittest discover -s pipeline -p 'test_*.py'
"""
import unittest
from datetime import datetime, timezone
from unittest import mock

import arcgis_client as A

LAYERS = {"layers": [
    {"id": 2, "name": "All Service Requests - 2025"},
    {"id": 3, "name": "All Service Requests - 2026"},
    {"id": 4, "name": "All Service Requests - 2027"},   # published early
    {"id": 9, "name": "Some Other Layer"},
    {"id": 10, "name": "All Service Requests - draft"},
]}


def at(y, m, d, h=0):
    return datetime(y, m, d, h, tzinfo=timezone.utc)


def fake_service(counts):
    """A stand-in for arcgis_client.get: the layer list for the service URL, and
    {"count": counts[layer_id]} for a layer's returnCountOnly query."""
    calls = []

    def get(url, params):
        calls.append(url)
        if params.get("returnCountOnly"):
            return {"count": counts.get(int(url.split("/")[-2]))}
        return LAYERS
    get.calls = calls
    return get


FULL = {2: 470_000, 3: 481_000, 4: 0}       # 2027 published but empty


class YearLayersTest(unittest.TestCase):
    def layers(self, now, counts=FULL):
        with mock.patch.object(A, "get", fake_service(counts)):
            return A.year_layers("svc", now=now)

    def test_next_years_layer_is_left_out_before_it_starts(self):
        got = self.layers(at(2026, 12, 7), {**FULL, 4: 12})  # even if it had rows
        self.assertEqual(got, {2025: 2, 2026: 3})
        self.assertEqual(max(got), 2026)  # what every caller treats as "current"

    def test_new_year_is_included_once_it_starts_and_has_rows(self):
        self.assertEqual(max(self.layers(at(2027, 1, 1, 6), {**FULL, 4: 150})), 2027)
        self.assertEqual(max(self.layers(at(2026, 12, 31, 23), {**FULL, 4: 150})), 2026)

    def test_new_year_with_no_rows_yet_is_not_current(self):
        # Jan 1, 00:30 UTC: the 2027 layer exists but is empty. Publishing it would
        # add a 0 to by_year and make guardrail treat 2027 as the current year.
        self.assertEqual(max(self.layers(at(2027, 1, 1, 0))), 2026)

    def test_zero_count_outside_january_keeps_the_current_year(self):
        # A transient 0 mid-year must not demote 2026 to "last year".
        self.assertEqual(max(self.layers(at(2026, 6, 1), {**FULL, 3: 0})), 2026)

    def test_unknown_count_keeps_the_layer(self):
        self.assertEqual(max(self.layers(at(2027, 1, 2), {**FULL, 4: None})), 2027)

    def test_only_the_newest_layer_is_counted_and_only_in_january(self):
        fake = fake_service({**FULL, 4: 150})
        with mock.patch.object(A, "get", fake):
            A.year_layers("svc", now=at(2027, 1, 4))
        self.assertEqual(fake.calls, ["svc", "svc/4/query"])
        fake = fake_service(FULL)
        with mock.patch.object(A, "get", fake):
            A.year_layers("svc", now=at(2026, 12, 7))
        self.assertEqual(fake.calls, ["svc"])

    def test_non_year_layers_are_ignored(self):
        self.assertNotIn(9, self.layers(at(2026, 6, 1)).values())
        self.assertNotIn(10, self.layers(at(2026, 6, 1)).values())

    def test_defaults_to_the_utc_clock(self):
        # No `now` passed: year_layers must read the UTC clock itself (this is
        # the path every pipeline step takes).
        fake = mock.Mock(wraps=datetime)
        fake.now.return_value = at(2026, 12, 7)
        with mock.patch.object(A, "get", fake_service(FULL)), \
             mock.patch.object(A, "datetime", fake):
            got = A.year_layers("svc")
        fake.now.assert_called_once_with(timezone.utc)
        self.assertEqual(max(got), 2026)


class NewestFullLayerTest(unittest.TestCase):
    LAYERS = {2025: 2, 2026: 3, 2027: 4}

    def pick(self, counts, min_rows=30_000):
        with mock.patch.object(A, "get", fake_service(counts)):
            return A.newest_full_layer(self.LAYERS, min_rows, "svc")

    def test_thin_new_year_falls_back_to_last_year(self):
        # Jan 4: three days of holiday data -> rank from 2026, not 2027
        self.assertEqual(self.pick({**FULL, 4: 21_000}), 3)

    def test_new_year_is_used_once_it_has_enough_rows(self):
        self.assertEqual(self.pick({**FULL, 4: 30_000}), 4)

    def test_unknown_count_uses_that_layer(self):
        self.assertEqual(self.pick({**FULL, 4: None}), 4)

    def test_all_thin_falls_back_to_the_newest(self):
        self.assertEqual(self.pick({2: 5, 3: 5, 4: 5}), 4)


class LatestLayerTest(unittest.TestCase):
    def test_config_ranks_from_the_newest_full_layer(self):
        import config as C
        with mock.patch.object(A, "get", fake_service({**FULL, 4: 21_000})), \
             mock.patch.object(A, "datetime", mock.Mock(wraps=datetime, now=lambda tz: at(2027, 1, 4))):
            self.assertEqual(C._latest_layer(), 3)


if __name__ == "__main__":
    unittest.main()

"""Unit tests for refix.py (no real data, no network).

Run:  python -m unittest discover -s pipeline -p 'test_*.py'
"""
import csv
import tempfile
import unittest
from datetime import date
from pathlib import Path

import numpy as np

import refix as R


def flags(reqs, window=14, data_through=10_000, offset=365):
    """reqs: list of (group, filed day, closed day or -1) -> (elig, real, placebo)."""
    g, t, rt = (np.array(x) for x in zip(*reqs))
    return R.refile_flags(g, t, rt, window, data_through, offset)


class RefileFlagsTest(unittest.TestCase):
    def test_new_request_soon_after_close_counts(self):
        # A filed day 100, closed day 105; B (same group) filed day 110.
        elig, real, _ = flags([(1, 100, 105), (1, 110, -1)])
        self.assertEqual(list(real), [True, False])     # B is still open: never counted
        self.assertEqual(list(elig), [True, False])

    def test_window_edges(self):
        for filed, expect in [(105, False),    # same day as close: a duplicate, not a re-file
                              (106, True),     # first day after
                              (119, True),     # last day of a 14-day window
                              (120, False)]:
            _, real, _ = flags([(1, 100, 105), (1, filed, -1)])
            self.assertEqual(bool(real[0]), expect, filed)

    def test_other_issue_or_other_place_does_not_count(self):
        # group id is (service code, coordinates): a different id is a different issue or spot
        _, real, _ = flags([(1, 100, 105), (2, 110, -1)])
        self.assertFalse(real[0])

    def test_request_does_not_match_itself(self):
        # filed after it was closed (bad data): must not count its own row
        _, real, _ = flags([(1, 110, 105)])
        self.assertFalse(real[0])

    def test_filed_before_close_is_not_a_refile(self):
        # B filed while A was still open is a duplicate complaint
        _, real, _ = flags([(1, 100, 110), (1, 104, -1)])
        self.assertFalse(real[0])

    def test_placebo_looks_a_year_later(self):
        # B filed 365+3 days after A closed: counts toward the placebo, not the real rate
        _, real, plac = flags([(1, 100, 105), (1, 105 + 365 + 3, -1)])
        self.assertFalse(real[0])
        self.assertTrue(plac[0])

    def test_recent_closings_are_not_eligible_until_placebo_window_ends(self):
        # closed day 105: placebo window ends at 105 + 365 + 14 = 484
        elig, real, _ = flags([(1, 100, 105), (1, 110, -1)], data_through=483)
        self.assertFalse(elig[0])
        self.assertFalse(real[0])           # flags are masked to eligible requests
        elig, _, _ = flags([(1, 100, 105), (1, 110, -1)], data_through=484)
        self.assertTrue(elig[0])

    def test_open_request_is_never_eligible(self):
        elig, _, _ = flags([(1, 100, -1)])
        self.assertFalse(elig[0])

    def test_many_groups_do_not_bleed_into_each_other(self):
        # same days, adjacent group ids: only the matching group counts
        reqs = [(g, 100, 105) for g in range(50)] + [(25, 110, -1)]
        _, real, _ = flags(reqs)
        self.assertEqual([i for i, v in enumerate(real) if v], [25])


class FirstGapTest(unittest.TestCase):
    def gaps(self, reqs):
        g, t, rt = (np.array(x) for x in zip(*reqs))
        return R.first_gap(g, t, np.maximum(rt, t))

    def test_days_to_first_refile(self):
        gap = self.gaps([(1, 100, 105), (1, 108, -1), (1, 120, -1)])
        self.assertEqual(gap[0], 3)         # next request in the group is on day 108

    def test_no_refile_and_other_groups(self):
        gap = self.gaps([(1, 100, 105), (2, 108, -1)])
        self.assertEqual(gap[0], R.NO_REFILE)

    def test_same_day_as_close_is_not_a_refile(self):
        gap = self.gaps([(1, 100, 105), (1, 105, -1)])
        self.assertEqual(gap[0], R.NO_REFILE)

    def test_a_request_is_not_its_own_refile(self):
        self.assertEqual(self.gaps([(1, 110, 105)])[0], R.NO_REFILE)   # filed after "close"

    def test_same_day_duplicates_in_one_group(self):
        # A closes on day 105; two duplicate re-files are both filed on day 108
        reqs = [(1, 100, 105), (1, 108, -1), (1, 108, -1)]
        gap = self.gaps(reqs)
        self.assertEqual(gap[0], 3)
        # the duplicates have no re-file of their own, not each other (same day, not after a close)
        self.assertEqual(list(gap[1:]), [R.NO_REFILE, R.NO_REFILE])
        g, t, rt = (np.array(x) for x in zip(*reqs))
        _, real, _ = R.refile_flags(g, t, rt, 14, 10_000)
        self.assertEqual([bool(x) for x in real], [True, False, False])

    def test_agrees_with_refile_flags(self):
        reqs = [(1, 100, 105), (1, 108, 109), (1, 130, -1), (2, 100, 101), (2, 140, -1)]
        g, t, rt = (np.array(x) for x in zip(*reqs))
        gap = R.first_gap(g, t, np.maximum(rt, t))
        _, real, _ = R.refile_flags(g, t, rt, 14, 10_000)
        self.assertEqual([bool(x) for x in real], [bool(1 <= x <= 14) for x in gap])


class SpeedBucketTest(unittest.TestCase):
    def test_buckets(self):
        names = [R.SPEED_BUCKETS[R.speed_bucket(d)][1] for d in (0, 1, 2, 3, 4, 7, 8, 14, 15, 30, 31, 900)]
        self.assertEqual(names, ["Same day", "1 day", "2-3 days", "2-3 days", "4-7 days", "4-7 days",
                                 "8-14 days", "8-14 days", "15-30 days", "15-30 days",
                                 "Over 30 days", "Over 30 days"])


class GroupIdsTest(unittest.TestCase):
    def test_same_code_and_spot_share_an_id(self):
        lat = np.array([3_889_000, 3_889_000, 3_889_000, 3_889_001])
        lon = np.array([-7_700_000, -7_700_000, -7_700_000, -7_700_000])
        code = np.array([1, 1, 2, 1])
        g = R.group_ids(lat, lon, code)
        self.assertEqual(g[0], g[1])
        self.assertNotEqual(g[0], g[2])     # other service
        self.assertNotEqual(g[0], g[3])     # ~1 m away


class ClassifyTest(unittest.TestCase):
    def test_recurring_services(self):
        for s in ["Parking Enforcement", "Parking Meter Repair", "Bulk Collection",
                  "Scheduled Yard Waste", "DC Government Information",
                  "Recycling Collection - Missed", "Trash Cart - Delivery"]:
            self.assertTrue(R.is_recurring(s), s)
        for s in ["Pothole", "Streetlight Repair Investigation",
                  "Rodent Inspection and Treatment", "Illegal Dumping"]:
            self.assertFalse(R.is_recurring(s), s)


def write_year(path, rows):
    with open(path, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["date", "resolved", "lat", "lon", "ward", "code", "service", "agency"])
        w.writerows(rows)


class LoadAndSummarizeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_load_drops_unplaceable_and_future_rows(self):
        rows = [
            ["2020-01-01", "2020-01-05", "38.9", "-77.0", "Ward 1", "S1", "Pothole", ""],
            ["2020-01-10", "", "38.9", "-77.0", "Ward 1", "S1", "Pothole", ""],        # open
            ["2020-01-02", "2020-01-03", "", "", "Ward 1", "S1", "Pothole", ""],       # no coords
            ["2020-01-02", "2020-01-03", "38.9", "-77.0", "Ward 1", "", "Pothole", ""],  # no code
            ["2099-01-01", "", "38.9", "-77.0", "Ward 1", "S1", "Pothole", ""],        # future
        ]
        rows += [["2020-02-01", "2020-02-02", "38.8", "-77.1", "", "S2", "Graffiti", ""]
                 for _ in range(R.PLACEHOLDER_MAX_PER_YEAR + 1)]                        # default pin
        write_year(self.tmp / "_all_2020.csv", rows)
        out = R.load_rows({2020: self.tmp / "_all_2020.csv"}, today=date(2020, 12, 31))
        self.assertEqual(len(out["t"]), 2)
        self.assertEqual(out["skipped"]["no coordinates"], 1)
        self.assertEqual(out["skipped"]["no date or code"], 1)
        self.assertEqual(out["skipped"]["future-dated"], 1)
        self.assertEqual(out["skipped"]["placeholder pin"], R.PLACEHOLDER_MAX_PER_YEAR + 1)
        self.assertEqual(list(out["rt"]), [date(2020, 1, 5).toordinal(), -1])

    def test_load_drops_non_finite_coordinates_and_future_close_dates(self):
        write_year(self.tmp / "_all_2020.csv", [
            ["2020-01-01", "2020-01-05", "nan", "-77.0", "", "S1", "Pothole", ""],
            ["2020-01-01", "2020-01-05", "38.9", "inf", "", "S1", "Pothole", ""],
            ["2020-01-01", "2999-01-01", "38.9", "-77.0", "", "S1", "Pothole", ""],
        ])
        out = R.load_rows({2020: self.tmp / "_all_2020.csv"}, today=date(2020, 12, 31))
        self.assertEqual(out["skipped"]["no coordinates"], 2)
        self.assertEqual(list(out["rt"]), [-1])      # close date in the future -> still open

    def test_group_ids_refuses_more_codes_than_it_can_pack(self):
        with self.assertRaises(ValueError):
            R.group_ids(np.array([1]), np.array([1]), np.array([4096]))

    def test_summarize_counts_by_cohort_service_and_year(self):
        # 3 pothole requests at one spot: #1 closed Jan 5, re-filed Jan 10 (real);
        # #2 closed Jan 12; #3 (Jan 10) open. One closed bulk request elsewhere.
        # A filler far later in time keeps data_through well past the placebo windows.
        rows = [
            ["2020-01-01", "2020-01-05", "38.9", "-77.0", "", "S1", "Pothole", ""],
            ["2020-01-10", "2020-01-12", "38.9", "-77.0", "", "S1", "Pothole", ""],
            ["2020-01-02", "2020-01-03", "38.7", "-77.2", "", "S9", "Bulk Collection", ""],
            ["2022-06-01", "", "38.6", "-77.3", "", "S1", "Pothole", ""],
        ]
        write_year(self.tmp / "_all_2020.csv", rows)
        rd = R.load_rows({2020: self.tmp / "_all_2020.csv"}, today=date(2023, 1, 1))
        s = R.summarize(rd, 14, min_service_n=1)
        self.assertEqual((s["fix"]["n"], s["fix"]["r"], s["fix"]["p"]), (2, 1, 0))
        self.assertEqual(s["fix"]["years"], {"2020": [2, 1, 0]})
        self.assertEqual(s["recurring"]["n"], 1)
        names = {x["name"]: x for x in s["services"]}
        self.assertFalse(names["Pothole"]["rec"])
        self.assertTrue(names["Bulk Collection"]["rec"])
        self.assertEqual(s["closed_through"],
                         date.fromordinal(rd["data_through"] - 365 - 14).isoformat())

    def test_by_day_and_by_speed_add_up_to_the_fix_cohort(self):
        # pothole A (filed Jan 1, closed Jan 5 = 4 days), re-filed Jan 7 (day 2);
        # pothole B elsewhere (filed Jan 1, closed Jan 1), never re-filed.
        rows = [
            ["2020-01-01", "2020-01-05", "38.9", "-77.0", "", "S1", "Pothole", ""],
            ["2020-01-07", "2020-01-30", "38.9", "-77.0", "", "S1", "Pothole", ""],
            ["2020-01-01", "2020-01-01", "38.5", "-77.5", "", "S1", "Pothole", ""],
            ["2022-06-01", "", "38.6", "-77.3", "", "S1", "Pothole", ""],
        ]
        write_year(self.tmp / "_all_2020.csv", rows)
        rd = R.load_rows({2020: self.tmp / "_all_2020.csv"}, today=date(2023, 1, 1))
        s = R.summarize(rd, 14, min_service_n=1)
        self.assertEqual(s["fix"]["r"], sum(s["by_day"]["real"]))      # same re-files, split by day
        self.assertEqual(s["by_day"]["real"][1], 1)                    # day 2
        self.assertEqual(sum(b["n"] for b in s["by_speed"]), s["fix"]["n"])
        self.assertEqual(sum(b["r"] for b in s["by_speed"]), s["fix"]["r"])
        by = {b["label"]: b for b in s["by_speed"]}
        self.assertEqual(by["4-7 days"]["r"], 1)                       # A took 4 days to close
        self.assertEqual(by["Same day"]["n"], 1)                       # B

    def test_clean_agency_merges_spelling_variants(self):
        self.assertEqual(R.clean_agency("SWMA- Solid Waste Management  Admistration "),
                         R.clean_agency("SWMA- Solid Waste Management Administration"))
        self.assertEqual(R.clean_agency(None), "")

    def test_agency_rows_rank_by_excess_and_need_enough_requests(self):
        names = ["", "A", "B", "C"]
        idx = np.array([1, 1, 2, 2, 3, 0])
        use = np.array([True] * 6)
        real = np.array([True, True, True, False, False, True])
        plac = np.array([False, False, False, False, False, False])
        rows = R.agency_rows(names, idx, use, real, plac, min_n=2)
        self.assertEqual([r["name"] for r in rows], ["A", "B"])      # C too small, blank name dropped
        self.assertEqual([(r["n"], r["r"], r["p"]) for r in rows], [(2, 2, 0), (2, 1, 0)])
        self.assertEqual(R.agency_rows(None, None, use, real, plac), [])

    def test_build_has_every_window(self):
        write_year(self.tmp / "_all_2020.csv",
                   [["2020-01-01", "2020-01-05", "38.9", "-77.0", "", "S1", "Pothole", ""]])
        rd = R.load_rows({2020: self.tmp / "_all_2020.csv"}, today=date(2021, 1, 1))
        out = R.build(rd)
        self.assertEqual(sorted(out["by_window"]), ["14", "30", "7"])
        self.assertEqual(out["headline_window"], 14)


if __name__ == "__main__":
    unittest.main()

"""Unit tests for refix_areas.py's pure helpers (no data files, no network).

Run:  python -m unittest discover -s pipeline -p 'test_*.py'
"""
import unittest

import numpy as np

import refix_areas as A


class CountsByAreaTest(unittest.TestCase):
    def test_counts_skip_unplaced_and_ineligible(self):
        idx = np.array([0, 0, 1, -1, 1])
        mask = np.array([True] * 5)
        elig = np.array([True, True, True, True, False])
        real = np.array([True, False, True, True, False])
        plac = np.array([False, False, True, False, False])
        n, r, p = A.counts_by_area(idx, 2, mask, elig, real, plac)
        self.assertEqual((list(n), list(r), list(p)), ([2, 1], [1, 1], [0, 1]))

    def test_mask_restricts_the_requests_counted(self):
        idx = np.array([0, 0, 0])
        mask = np.array([True, False, True])
        ones = np.array([True, True, True])
        n, r, _ = A.counts_by_area(idx, 1, mask, ones, ones, ~ones)
        self.assertEqual((list(n), list(r)), ([2], [2]))


class AreaCubeTest(unittest.TestCase):
    def setUp(self):
        # 6 requests: 2 wards (0, 1) over 3 SMDs; the last request is unplaced.
        self.smd = np.array([0, 0, 1, 2, 2, -1])
        self.ward = np.array([0, 0, 0, 1, 1, -1])
        self.city = np.where(self.smd >= 0, 0, -1)
        self.levels = [(0, self.city, 1), (1, self.ward, 2), (3, self.smd, 3)]
        self.label = np.array([0, 1, 1, 0, 1, 1])
        self.fix = np.array([True, True, True, True, False, True])   # request 4 is not fix-type
        self.elig = np.array([True] * 6)
        self.real = np.array([True, False, True, False, True, True])
        self.plac = np.array([False, False, True, False, False, False])

    def cube(self, slots):
        return A.area_cube(self.levels, self.fix, self.label, slots, self.elig, self.real, self.plac)

    def test_every_level_adds_up_to_the_city(self):
        c = self.cube([1])
        for first, size in [(1, 2), (3, 3)]:        # wards, SMDs
            self.assertEqual(list(c[first:first + size].sum(axis=0)), list(c[0]))

    def test_unplaced_and_non_fix_requests_are_left_out_everywhere(self):
        c = self.cube([])
        self.assertEqual(c[0][0], 4)                # 6 requests - 1 unplaced - 1 not fix-type
        self.assertEqual(c[0][1], 2)                # real among those: requests 0 and 2

    def test_service_slot_counts_only_that_label(self):
        c = self.cube([1])                          # slot 1 = label 1
        self.assertEqual(list(c[0]), [4, 2, 1, 2, 1, 1])   # all | label 1 (requests 1, 2)

    def test_slot_columns_are_n_real_placebo_triples(self):
        self.assertEqual(self.cube([1, 0]).shape, (6, 9))


class DetailCubeTest(unittest.TestCase):
    def setUp(self):
        # 5 requests, 2 wards over one city; filing years 0/1; speed buckets 0/1; request 4 unplaced
        self.ward = np.array([0, 0, 1, 1, -1])
        self.city = np.where(self.ward >= 0, 0, -1)
        self.levels = [(0, self.city, 1), (1, self.ward, 2)]
        self.use = np.array([True, True, True, False, True])        # request 3 is not fix-type
        self.year = np.array([0, 1, 1, 0, 0])
        self.speed = np.array([0, 1, 0, 0, 1])
        self.elig = np.ones(5, dtype=bool)
        self.real = np.array([True, False, True, True, True])
        self.plac = np.array([False, False, True, False, False])
        self.band_r = np.array([0, -1, 3, 1, 2])
        self.band_p = np.array([-1, -1, 1, -1, -1])

    def cube(self):
        return A.detail_cube(self.levels, self.use, self.year, 2, self.speed, self.elig,
                             self.real, self.plac, self.band_r, self.band_p)

    def test_each_cut_adds_up_to_the_areas_counts(self):
        c = self.cube()
        nsp, nb = len(A.R.SPEED_BUCKETS), len(A.TIMING_BANDS)
        for row in c:
            ys = [row[0:6:3].sum(), row[1:6:3].sum(), row[2:6:3].sum()]
            sp = [row[6 + k:6 + 3 * nsp:3].sum() for k in range(3)]
            self.assertEqual(ys, sp)
            tm = [row[6 + 3 * nsp + k:6 + 3 * nsp + 2 * nb:2].sum() for k in range(2)]
            self.assertEqual(tm, ys[1:])

    def test_unplaced_and_non_fix_requests_are_left_out_and_levels_add_up(self):
        c = self.cube()
        self.assertEqual(c[0][0] + c[0][3], 3)                     # requests 0, 1, 2
        self.assertEqual(list(c[1] + c[2]), list(c[0]))

    def test_timing_counts_the_band_of_the_first_refile(self):
        c = self.cube()
        t0 = 6 + 3 * len(A.R.SPEED_BUCKETS)
        self.assertEqual(list(c[0][t0:t0 + 8]), [1, 0, 0, 1, 0, 0, 1, 0])   # [real, placebo] per band: real in 0 and 3, placebo in 1


class BandOfTest(unittest.TestCase):
    def test_edges(self):
        g = np.array([0, 1, 2, 3, 7, 8, 14, 15, 30, 31, 10**6])
        self.assertEqual(list(A.band_of(g)), [-1, 0, 0, 1, 1, 2, 2, 3, 3, -1, -1])


class TopServicesTest(unittest.TestCase):
    def test_largest_fix_type_first_and_capped(self):
        labels = ["a", "b", "c", "d"]
        label_idx = np.array([0, 1, 1, 2, 2, 2, 3])
        fix = np.array([True, True, True, True, True, True, False])
        elig = np.ones(7, dtype=bool)
        self.assertEqual(A.top_services(labels, label_idx, fix, elig, k=2), [2, 1])
        self.assertEqual(A.top_services(labels, label_idx, fix, elig, k=10), [2, 1, 0])  # d is not fix-type


if __name__ == "__main__":
    unittest.main()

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

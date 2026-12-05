# -*- coding: utf-8 -*-
"""抽卷算法单元测试（纯标准库，可直接 ``python -m unittest``）。"""

import hashlib
import random
import unittest

from app import sampling


ANCHOR_1 = "302fc4f5f9b1ec56b42c6aa8b5901d7101f56cbec9b2b38825dd16a3ff586c0b"
ANCHOR_2 = "c2b4063dbfcc28703792ce84472ac9f8955fba1ce7a18c762425b08ac78a4ad4"

VOLUMES = [f"JUAN-{i:03d}" for i in range(1, 21)]


class DigestTests(unittest.TestCase):
    def test_digest_matches_manual_sha256(self):
        self.assertEqual(sampling.digest_for(42, "JUAN-001"), ANCHOR_1)
        manual = hashlib.sha256("42:JUAN-001".encode("utf-8")).hexdigest()
        self.assertEqual(sampling.digest_for(42, "JUAN-001"), manual)

    def test_negative_seed_uses_plain_integer_concat(self):
        # 负种子直接拼接成 "-7:卷A-001"，UTF-8 编码后哈希。
        self.assertEqual(sampling.digest_for(-7, "卷A-001"), ANCHOR_2)
        manual = hashlib.sha256("-7:卷A-001".encode("utf-8")).hexdigest()
        self.assertEqual(ANCHOR_2, manual)


class SamplingOrderTests(unittest.TestCase):
    def test_order_independent_of_registry_row_order(self):
        rng = random.Random(20261205)
        shuffled = VOLUMES[:]
        rng.shuffle(shuffled)
        self.assertNotEqual(shuffled, VOLUMES)

        sample_a = sampling.expected_sample(VOLUMES, seed=42, quota=8)
        sample_b = sampling.expected_sample(shuffled, seed=42, quota=8)
        self.assertEqual(sample_a, sample_b)
        self.assertEqual(len(sample_a), 8)
        # 每个卷号只出现一次。
        self.assertEqual(len(sample_a), len(set(sample_a)))

    def test_full_ordering_sorted_by_digest_then_volume(self):
        ordered = sampling.sorted_volumes(VOLUMES, seed=42)
        keys = [(sampling.digest_for(42, v), v) for v in ordered]
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(sorted(ordered), sorted(VOLUMES))

    def test_different_seeds_may_differ_but_are_deterministic(self):
        s1 = sampling.expected_sample(VOLUMES, seed=1, quota=10)
        s2 = sampling.expected_sample(VOLUMES, seed=2, quota=10)
        self.assertEqual(s1, sampling.expected_sample(VOLUMES, 1, 10))
        self.assertEqual(len(s1), 10)
        self.assertEqual(len(s2), 10)

    def test_quota_larger_than_registry_returns_all(self):
        sample = sampling.expected_sample(VOLUMES, seed=42, quota=999)
        self.assertEqual(sorted(sample), sorted(VOLUMES))
        self.assertEqual(len(sample), 20)

    def test_quota_zero_returns_empty(self):
        self.assertEqual(sampling.expected_sample(VOLUMES, 42, 0), [])


class CsvParseTests(unittest.TestCase):
    def test_bom_header_blank_and_multicolumn(self):
        raw = (
            "﻿卷号,备注,日期\n"
            "JUAN-001,正常,2026-01-01\n"
            "\n"
            " JUAN-002 ,缺页,\n"
            ",,\n"
            "JUAN-003, ,\n"
        ).encode("utf-8")
        self.assertEqual(
            sampling.parse_volume_csv(raw),
            ["JUAN-001", "JUAN-002", "JUAN-003"],
        )

    def test_english_header_and_whitespace(self):
        raw = b"volume_no,note\nA001,x\n A002 ,y\n"
        self.assertEqual(sampling.parse_volume_csv(raw), ["A001", "A002"])

    def test_no_header_single_column(self):
        raw = "X1\nX2\nX3\n".encode("utf-8")
        self.assertEqual(sampling.parse_volume_csv(raw), ["X1", "X2", "X3"])

    def test_chinese_volume_not_mistaken_for_header(self):
        # 只有第一行才按表头跳过；正文中的“卷”字头数据必须保留。
        raw = "卷-001\n卷-002\n".encode("utf-8")
        self.assertEqual(sampling.parse_volume_csv(raw), ["卷-001", "卷-002"])


class DuplicateTests(unittest.TestCase):
    def test_find_duplicates_reports_each_once_in_order(self):
        self.assertEqual(
            sampling.find_duplicates(["a", "b", "a", "c", "b", "a"]),
            ["a", "b"],
        )
        self.assertEqual(sampling.find_duplicates(["x", "y"]), [])


class VerifyTests(unittest.TestCase):
    def setUp(self):
        self.expected = sampling.expected_sample(VOLUMES, 42, 7)

    def test_exact_match_passes(self):
        r = sampling.verify(VOLUMES, self.expected, 42, 7, version_id=1)
        self.assertTrue(r.passed)
        self.assertEqual(r.missing, [])
        self.assertEqual(r.extra, [])
        self.assertTrue(r.order_ok)
        self.assertEqual(r.duplicates, [])

    def test_missing_and_extra(self):
        # 去掉前两个应抽卷号，再塞两个确定不在名单里的卷号。
        pool = [v for v in VOLUMES if v not in self.expected]
        self.assertGreaterEqual(len(pool), 2)
        extra_a, extra_b = pool[0], pool[1]
        uploaded = self.expected[2:] + [extra_a, extra_b]
        r = sampling.verify(VOLUMES, uploaded, 42, 7, version_id=1)
        self.assertFalse(r.passed)
        self.assertEqual(r.missing, self.expected[:2])
        self.assertEqual(r.extra, [extra_a, extra_b])
        # 共有卷号相对顺序仍一致。
        self.assertTrue(r.order_ok)

    def test_relative_order_inversion_detected(self):
        uploaded = self.expected[:]
        first, second = uploaded[1], uploaded[0]
        uploaded[0], uploaded[1] = first, second
        r = sampling.verify(VOLUMES, uploaded, 42, 7, version_id=1)
        self.assertFalse(r.passed)
        self.assertFalse(r.order_ok)
        # 逆序对以应抽顺序的两个卷号表示。
        self.assertEqual(r.inversions[0], [second, first])
        self.assertEqual(r.missing, [])
        self.assertEqual(r.extra, [])

    def test_duplicate_upload_is_separately_reported(self):
        uploaded = self.expected + [self.expected[0]]
        r = sampling.verify(VOLUMES, uploaded, 42, 7, version_id=1)
        self.assertFalse(r.passed)
        self.assertEqual(r.duplicates, [self.expected[0]])

    def test_quota_exceeds_registry_flag(self):
        r = sampling.verify(VOLUMES, VOLUMES, 42, 999, version_id=1)
        self.assertTrue(r.quota_exceeds_registry)
        self.assertEqual(r.expected, sampling.sorted_volumes(VOLUMES, 42))

    def test_to_dict_is_json_friendly(self):
        r = sampling.verify(VOLUMES, self.expected, 42, 7, version_id=1)
        import json
        payload = json.dumps(r.to_dict(), ensure_ascii=False)
        self.assertIn("passed", json.loads(payload))


class MatchingVersionsTests(unittest.TestCase):
    def test_matches_regardless_of_row_order_and_lists_old_versions(self):
        v1 = VOLUMES[:]
        v2 = VOLUMES[:] + ["JUAN-021"]  # 新版多一卷
        v3 = ["OTHER-1", "OTHER-2", "OTHER-3"]
        shuffled_v1 = VOLUMES[:]
        random.Random(7).shuffle(shuffled_v1)

        uploaded = sampling.expected_sample(v1, seed=99, quota=6)

        matches = sampling.find_matching_versions(
            candidates=[(1, v1), (2, v2), (3, v3), (4, shuffled_v1)],
            uploaded=uploaded, seed=99, quota=6,
        )
        hit_ids = {m["version_id"] for m in matches}
        # v1 与仅换了行序的 v4 都能抽出同一名单；v2/v3 不能。
        self.assertEqual(hit_ids, {1, 4})

    def test_duplicate_upload_matches_nothing(self):
        uploaded = sampling.expected_sample(VOLUMES, 5, 4) + ["X"]
        matches = sampling.find_matching_versions(
            [(1, VOLUMES)], uploaded, seed=5, quota=4,
        )
        self.assertEqual(matches, [])


class HypergeomTests(unittest.TestCase):
    def test_pmf_matches_direct_combinatorics(self):
        from math import comb
        for n_pop, n, d in [(200, 30, 20), (50, 50, 10), (100, 1, 5),
                            (30, 25, 20), (10, 3, 10)]:
            pmf = sampling.hypergeom_pmf(n, d, n_pop)
            direct = [
                comb(d, k) * comb(n_pop - d, n - k) / comb(n_pop, n)
                for k in range(n + 1)
            ]
            self.assertEqual(len(pmf), n + 1)
            for a, b in zip(pmf, direct):
                self.assertAlmostEqual(a, b, places=12)
            self.assertAlmostEqual(sum(pmf), 1.0, places=12)

    def test_pmf_support_truncation_and_degenerate_cases(self):
        # 缺页数为 0：必然抽不到缺页卷。
        pmf = sampling.hypergeom_pmf(5, 0, 10)
        self.assertEqual(pmf[0], 1.0)
        self.assertTrue(all(p == 0 for p in pmf[1:]))
        # 全是缺页卷：必然抽 n 卷缺页。
        pmf = sampling.hypergeom_pmf(10, 10, 10)
        self.assertAlmostEqual(pmf[10], 1.0)
        # 支撑区间被截断：N=10, D=3, n=8，X 最小为 1。
        pmf = sampling.hypergeom_pmf(8, 3, 10)
        self.assertEqual(pmf[0], 0.0)
        self.assertAlmostEqual(sum(pmf), 1.0)

    def test_cdf_boundaries_and_cumulative(self):
        n_pop, n, d = 200, 30, 20
        lo = max(0, n - (n_pop - d))
        hi = min(n, d)
        self.assertEqual(sampling.hypergeom_cdf(lo - 1, n, d, n_pop), 0.0)
        self.assertEqual(sampling.hypergeom_cdf(hi, n, d, n_pop), 1.0)
        pmf = sampling.hypergeom_pmf(n, d, n_pop)
        self.assertAlmostEqual(
            sampling.hypergeom_cdf(7, n, d, n_pop), sum(pmf[:8]), places=14
        )

    def test_risk_functions_are_complementary(self):
        # 合格档误拒 = 1 - CDF；不合格档误收 = CDF。
        self.assertAlmostEqual(
            sampling.producer_risk(30, 3, 200, 5),
            1 - sampling.hypergeom_cdf(3, 30, 5, 200), places=14,
        )
        self.assertAlmostEqual(
            sampling.consumer_risk(30, 3, 200, 20),
            sampling.hypergeom_cdf(3, 30, 20, 200), places=14,
        )

    def test_invalid_params_raise(self):
        with self.assertRaises(ValueError):
            sampling.hypergeom_pmf(11, 5, 10)   # n > N
        with self.assertRaises(ValueError):
            sampling.hypergeom_pmf(5, 11, 10)   # D > N
        with self.assertRaises(ValueError):
            sampling.hypergeom_cdf(0, -1, 5, 10)


class FindMinPlanTests(unittest.TestCase):
    def test_plan_meets_both_limits_and_is_minimal(self):
        plan = sampling.find_min_plan(200, 5, 20, 0.05, 0.10)
        self.assertLessEqual(plan.alpha_actual, 0.05)
        self.assertLessEqual(plan.beta_actual, 0.10)

        def feasible(nn, cc):
            return (sampling.producer_risk(nn, cc, 200, 5) <= 0.05 + 1e-12
                    and sampling.consumer_risk(nn, cc, 200, 20) <= 0.10 + 1e-12)

        # 名额 n-1 下不存在任何可行容许数。
        self.assertFalse(
            any(feasible(plan.n - 1, cc) for cc in range(plan.n))
        )
        # 同一名额下更小的容许数不可行（c 最小）。
        if plan.c > 0:
            self.assertFalse(feasible(plan.n, plan.c - 1))
        self.assertTrue(feasible(plan.n, plan.c))

    def test_tighter_limits_need_no_smaller_sample(self):
        loose = sampling.find_min_plan(200, 5, 20, 0.10, 0.20)
        tight = sampling.find_min_plan(200, 5, 20, 0.05, 0.10)
        self.assertLessEqual(loose.n, tight.n)

    def test_zero_defect_quality_level(self):
        plan = sampling.find_min_plan(100, 0, 10, 0.05, 0.10)
        self.assertEqual(plan.alpha_actual, 0.0)
        self.assertLessEqual(plan.beta_actual, 0.10)

    def test_near_certainty_limits_fall_back_toward_full_inspection(self):
        plan = sampling.find_min_plan(20, 1, 2, 1e-12, 1e-12)
        self.assertEqual(plan.n, 20)
        self.assertEqual(plan.c, 1)

    def test_max_supported_size_runs(self):
        plan = sampling.find_min_plan(sampling.MAX_REGISTRY_SIZE,
                                      20, 200, 0.05, 0.10)
        self.assertLessEqual(plan.alpha_actual, 0.05)
        self.assertLessEqual(plan.beta_actual, 0.10)

    def test_validation_errors(self):
        cases = [
            dict(registry_size=0, d0=1, d1=2, alpha_limit=.5, beta_limit=.5),
            dict(registry_size=10, d0=2, d1=2, alpha_limit=.5, beta_limit=.5),
            dict(registry_size=10, d0=3, d1=2, alpha_limit=.5, beta_limit=.5),
            dict(registry_size=10, d0=1, d1=11, alpha_limit=.5, beta_limit=.5),
            dict(registry_size=10, d0=1, d1=2, alpha_limit=0, beta_limit=.5),
            dict(registry_size=10, d0=1, d1=2, alpha_limit=.5, beta_limit=1),
        ]
        for kw in cases:
            with self.assertRaises(ValueError):
                sampling.find_min_plan(**kw)
        with self.assertRaises(ValueError):
            sampling.find_min_plan(sampling.MAX_REGISTRY_SIZE + 1,
                                   1, 2, .5, .5)


class PlanInputParsingTests(unittest.TestCase):
    def test_probability_variants(self):
        self.assertEqual(sampling.parse_probability("0.05", "x"), 0.05)
        self.assertEqual(sampling.parse_probability("5%", "x"), 0.05)
        self.assertEqual(sampling.parse_probability(" 5 ", "x"), 0.05)
        self.assertAlmostEqual(sampling.parse_probability("99.9%", "x"), 0.999)

    def test_probability_rejects_bad_values(self):
        for bad in ["", "abc", "0", "1", "-1", "120%", "nan"]:
            with self.assertRaises(ValueError):
                sampling.parse_probability(bad, "x")

    def test_positive_int(self):
        self.assertEqual(sampling.parse_positive_int(" 7 ", "x"), 7)
        for bad in ["0", "-1", "abc", ""]:
            with self.assertRaises(ValueError):
                sampling.parse_positive_int(bad, "x")
        with self.assertRaises(ValueError):
            sampling.parse_positive_int("11", "x", upper=10)


if __name__ == "__main__":
    unittest.main(verbosity=2)

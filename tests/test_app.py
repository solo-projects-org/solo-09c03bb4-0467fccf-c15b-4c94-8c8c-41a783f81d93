# -*- coding: utf-8 -*-
"""Flask 端到端测试：上传更正、方案试算/采用、绑定核验、错版退回、留痕。"""

import io
import json
import unittest

from app import create_app, db, sampling


def csv_file(rows, name="registry.csv"):
    data = "\n".join(rows).encode("utf-8")
    return (io.BytesIO(data), name)


VOLUMES = [f"JUAN-{i:03d}" for i in range(1, 21)]


class WebFlowTests(unittest.TestCase):
    def setUp(self):
        import os
        import tempfile
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.unlink(self.db_path)
        self.app = create_app(db_path=self.db_path)
        self.client = self.app.test_client()

    def tearDown(self):
        import os
        self.app = None
        if os.path.exists(self.db_path):
            os.unlink(self.db_path)

    def _upload_registry(self, rows, name="registry.csv"):
        return self.client.post(
            "/upload",
            data={"registry_file": csv_file(rows, name)},
            content_type="multipart/form-data",
            follow_redirects=True,
        )

    def _adopt_plan(self, version_id=1, d0="2", d1="8",
                    alpha="0.05", beta="0.10"):
        """试算并采用方案，返回 (响应, 方案行)。"""
        resp = self.client.post(
            f"/versions/{version_id}/plan/adopt",
            data={"d0": d0, "d1": d1,
                  "alpha_limit": alpha, "beta_limit": beta},
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302)
        with db.get_db(self.db_path) as conn:
            plan = db.list_plans(conn, version_id=version_id)[0]
        return resp, plan

    def _verify(self, plan, seed, quota, rows, filename="sample.csv",
                version_id=None):
        return self.client.post(
            f"/verify?plan_id={plan['id']}",
            data={
                "plan_id": str(plan["id"]),
                "version_id": str(plan["version_id"]
                                  if version_id is None else version_id),
                "seed": str(seed),
                "quota": str(quota),
                "sample_file": csv_file(rows, filename),
            },
            content_type="multipart/form-data",
        )

    # ---- 底册上传（沿用原有语义） -------------------------------------
    def test_full_upload_verify_and_persistence_flow(self):
        # 1) 首版上传（带表头、空行）。
        resp = self._upload_registry(["卷号,备注", ""] + VOLUMES[:10])
        self.assertEqual(resp.status_code, 200)
        with db.get_db(self.db_path) as conn:
            self.assertEqual(db.latest_version_id(conn), 1)
            self.assertEqual(db.get_volumes(conn, 1), VOLUMES[:10])

        # 2) 重号更正被拒绝，仍是一版，旧版可核验。
        resp = self._upload_registry(["JUAN-001", "JUAN-001", "JUAN-002"])
        self.assertIn("重号", resp.get_data(as_text=True))
        with db.get_db(self.db_path) as conn:
            self.assertEqual(db.latest_version_id(conn), 1)
            self.assertEqual(len(db.list_versions(conn)), 1)

        # 3) 空文件更正同样被拒绝。
        self._upload_registry([])
        with db.get_db(self.db_path) as conn:
            self.assertEqual(db.latest_version_id(conn), 1)

        # 4) 第二版：完整 20 卷（行序打乱不影响抽样）。
        shuffled = VOLUMES[:]
        import random
        random.Random(11).shuffle(shuffled)
        self._upload_registry(shuffled, name="registry_v2.csv")
        with db.get_db(self.db_path) as conn:
            self.assertEqual(db.latest_version_id(conn), 2)
            self.assertEqual(db.get_volumes(conn, 2), shuffled)

        # 5) 试算并采用方案（基于第 2 版）。
        _, plan = self._adopt_plan(version_id=2)
        self.assertEqual(plan["version_id"], 2)
        self.assertLessEqual(plan["alpha_actual"], plan["alpha_limit"])
        self.assertLessEqual(plan["beta_actual"], plan["beta_limit"])
        n, c = plan["sample_size"], plan["accept_number"]

        expected = sampling.expected_sample(VOLUMES, seed=42, quota=n)

        # 6) 正确清单核验通过，记录绑定方案。
        resp = self._verify(plan, 42, n, expected)
        text = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("核验通过", text)
        self.assertIn(f"方案 #{plan['id']}", text)

        # 7) 重号清单单独报错，且生成核验记录（文件本身已受理）。
        dup_list = expected + [expected[0]]
        resp = self._verify(plan, 42, n, dup_list)
        text = resp.get_data(as_text=True)
        self.assertIn("重号报错", text)
        self.assertIn(expected[0], text)

        # 8) 漏抽 + 多抽 + 顺序颠倒。
        bad = expected[2:]
        bad[0], bad[1] = bad[1], bad[0]
        bad += ["JUAN-019"]
        resp = self._verify(plan, 42, n, bad)
        text = resp.get_data(as_text=True)
        self.assertIn("核验不符", text)
        self.assertIn("漏抽卷号", text)
        self.assertIn("多抽卷号", text)
        self.assertIn("JUAN-019", text)
        self.assertIn("不一致", text)

        # 9) 核验记录已留存且全部带 plan_id。
        with db.get_db(self.db_path) as conn:
            rows = db.list_verifications(conn)
            self.assertEqual(len(rows), 3)
            self.assertTrue(all(r["plan_id"] == plan["id"] for r in rows))
            self.assertEqual(rows[0]["selected_version_id"], 2)

    # ---- 试算页与表单校验 ---------------------------------------------
    def test_plan_trial_page_renders_and_recalculates(self):
        self._upload_registry(VOLUMES)
        resp = self.client.get("/versions/1/plan")
        self.assertEqual(resp.status_code, 200)
        text = resp.get_data(as_text=True)
        self.assertIn("抽检方案试算", text)
        # 初次 GET 没有试算结果，也没有采用按钮。
        self.assertNotIn("试算结果", text)
        self.assertNotIn("采用该方案并进入清单核验", text)

        resp = self.client.post(
            "/versions/1/plan",
            data={"d0": "2", "d1": "8",
                  "alpha_limit": "5%", "beta_limit": "10%"},
        )
        text = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("试算结果", text)
        # 试算不落库。
        with db.get_db(self.db_path) as conn:
            self.assertEqual(db.list_plans(conn), [])

        # 反复试算：改严上限，名额不减。
        first = sampling.find_min_plan(20, 2, 8, 0.05, 0.10)
        second_resp = self.client.post(
            "/versions/1/plan",
            data={"d0": "2", "d1": "8",
                  "alpha_limit": "1%", "beta_limit": "5%"},
        )
        second = sampling.find_min_plan(20, 2, 8, 0.01, 0.05)
        self.assertGreaterEqual(second.n, first.n)
        self.assertIn("采用该方案", second_resp.get_data(as_text=True))
        with db.get_db(self.db_path) as conn:
            self.assertEqual(db.list_plans(conn), [])

    def test_plan_form_validation(self):
        self._upload_registry(VOLUMES)
        bad_cases = [
            {"d0": "8", "d1": "2", "alpha_limit": "0.05",
             "beta_limit": "0.10"},                       # D1 <= D0
            {"d0": "-1", "d1": "2", "alpha_limit": "0.05",
             "beta_limit": "0.10"},                       # D0 负
            {"d0": "2", "d1": "99", "alpha_limit": "0.05",
             "beta_limit": "0.10"},                       # D1 超卷数
            {"d0": "2", "d1": "8", "alpha_limit": "0",
             "beta_limit": "0.10"},                       # α 越界
            {"d0": "2", "d1": "8", "alpha_limit": "abc",
             "beta_limit": "0.10"},                       # α 非数字
            {"d0": "2", "d1": "8", "alpha_limit": "0.05",
             "beta_limit": "120%"},                       # β 超 100%
        ]
        for data in bad_cases:
            resp = self.client.post("/versions/1/plan", data=data)
            self.assertEqual(resp.status_code, 200)
            self.assertIn("flash-error", resp.get_data(as_text=True))
        with db.get_db(self.db_path) as conn:
            self.assertEqual(db.list_plans(conn), [])

    def test_plan_entry_blocked_over_max_size(self):
        big = [f"V-{i:05d}" for i in range(sampling.MAX_REGISTRY_SIZE + 1)]
        self._upload_registry(big)
        resp = self.client.get(f"/versions/1/plan", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        resp = self.client.get("/versions/1")
        self.assertIn("超过试算支持上限", resp.get_data(as_text=True))
        # 直接 POST 采用也被拒。
        resp = self.client.post(
            "/versions/1/plan/adopt",
            data={"d0": "1", "d1": "2",
                  "alpha_limit": "0.05", "beta_limit": "0.10"},
            follow_redirects=True,
        )
        self.assertIn("超出试算支持范围", resp.get_data(as_text=True))
        with db.get_db(self.db_path) as conn:
            self.assertEqual(db.list_plans(conn), [])

    # ---- 采用方案与核验绑定 -------------------------------------------
    def test_adopt_redirects_into_verify_and_locks_version_quota(self):
        self._upload_registry(VOLUMES)
        _, plan = self._adopt_plan()
        resp = self.client.get(f"/verify?plan_id={plan['id']}")
        text = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn(f"方案 #{plan['id']}", text)
        self.assertIn(f'value="{plan["sample_size"]}"', text)
        self.assertIn("readonly", text)

    def test_verify_without_plan_is_rejected(self):
        self._upload_registry(VOLUMES[:5])
        resp = self.client.get("/verify")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("已采用的抽检方案", resp.get_data(as_text=True))
        resp = self.client.post(
            "/verify",
            data={"version_id": "1", "seed": "1", "quota": "2",
                  "sample_file": csv_file(["X"], "x.csv")},
            content_type="multipart/form-data",
        )
        self.assertEqual(resp.status_code, 400)
        with db.get_db(self.db_path) as conn:
            self.assertEqual(db.list_verifications(conn), [])

    def test_wrong_version_rejected_without_record(self):
        self._upload_registry(VOLUMES[:10])
        self._upload_registry(VOLUMES)
        _, plan = self._adopt_plan(version_id=2)
        n = plan["sample_size"]
        uploaded = sampling.expected_sample(VOLUMES, seed=8, quota=n)

        before = self._count_verifications()
        resp = self._verify(plan, 8, n, uploaded, version_id=1)  # 错版
        self.assertEqual(resp.status_code, 400)
        self.assertIn("退回", resp.get_data(as_text=True))
        self.assertIn("未生成核验记录", resp.get_data(as_text=True))
        self.assertEqual(self._count_verifications(), before)

    def test_wrong_quota_rejected_without_record(self):
        self._upload_registry(VOLUMES)
        _, plan = self._adopt_plan()
        n = plan["sample_size"]
        uploaded = sampling.expected_sample(VOLUMES, seed=8, quota=n - 1)

        before = self._count_verifications()
        resp = self._verify(plan, 8, n - 1, uploaded)  # 错名额
        self.assertEqual(resp.status_code, 400)
        self.assertIn("名额", resp.get_data(as_text=True))
        self.assertIn("未生成核验记录", resp.get_data(as_text=True))
        self.assertEqual(self._count_verifications(), before)

    def test_unknown_plan_id_rejected(self):
        self._upload_registry(VOLUMES[:5])
        resp = self.client.get("/verify?plan_id=999")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("不存在或尚未采用", resp.get_data(as_text=True))

    def test_negative_seed_accepted_under_plan(self):
        self._upload_registry(VOLUMES[:8])
        _, plan = self._adopt_plan(d0="1", d1="4")
        n = plan["sample_size"]
        expected = sampling.expected_sample(VOLUMES[:8], seed=-17, quota=n)
        resp = self._verify(plan, -17, n, expected)
        self.assertIn("核验通过", resp.get_data(as_text=True))

    def test_non_utf8_uploads_are_rejected(self):
        gbk_bytes = "卷号\n第一卷\n".encode("gbk")
        resp = self.client.post(
            "/upload",
            data={"registry_file": (io.BytesIO(gbk_bytes), "gbk.csv")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertIn("UTF-8", resp.get_data(as_text=True))
        with db.get_db(self.db_path) as conn:
            self.assertIsNone(db.latest_version_id(conn))

        self._upload_registry(VOLUMES[:5])
        _, plan = self._adopt_plan(d0="1", d1="3")
        resp = self.client.post(
            f"/verify?plan_id={plan['id']}",
            data={
                "plan_id": str(plan["id"]),
                "version_id": "1", "seed": "1",
                "quota": str(plan["sample_size"]),
                "sample_file": (io.BytesIO(gbk_bytes), "gbk.csv"),
            },
            content_type="multipart/form-data",
        )
        self.assertIn("UTF-8", resp.get_data(as_text=True))
        self.assertEqual(self._count_verifications(), 0)

    # ---- 留痕：方案快照不可变，后续试算不改旧记录 ---------------------
    def test_plan_snapshot_immutable_and_audit_trail(self):
        self._upload_registry(VOLUMES)
        _, plan1 = self._adopt_plan(d0="2", d1="8",
                                    alpha="0.05", beta="0.10")
        n1 = plan1["sample_size"]
        expected1 = sampling.expected_sample(VOLUMES, seed=42, quota=n1)
        self._verify(plan1, 42, n1, expected1)

        # 再采用一组更严上限的新方案；旧方案行与旧核验记录必须原样保留。
        _, plan2 = self._adopt_plan(d0="1", d1="9",
                                    alpha="0.01", beta="0.05")
        self.assertNotEqual(plan1["id"], plan2["id"])
        with db.get_db(self.db_path) as conn:
            old = db.get_plan(conn, plan1["id"])
            self.assertEqual(old["sample_size"], n1)
            self.assertEqual(old["d0"], 2)
            self.assertEqual(old["d1"], 8)
            verifs = db.list_verifications(conn)
            self.assertEqual(len(verifs), 1)
            self.assertEqual(verifs[0]["plan_id"], plan1["id"])
            self.assertEqual(verifs[0]["quota"], n1)
            # 方案 JSON 快照完整可查。
            snapshot = json.loads(old["plan_json"])
            self.assertEqual(snapshot["n"], n1)
            self.assertEqual(snapshot["alpha_limit"], 0.05)

        # 新方案下的核验只认新名额。
        n2 = plan2["sample_size"]
        expected2 = sampling.expected_sample(VOLUMES, seed=7, quota=n2)
        resp = self._verify(plan2, 7, n2, expected2)
        self.assertIn("核验通过", resp.get_data(as_text=True))
        with db.get_db(self.db_path) as conn:
            verifs = db.list_verifications(conn)
            self.assertEqual(len(verifs), 2)
            self.assertEqual(verifs[1]["plan_id"], plan1["id"])
            self.assertEqual(verifs[0]["plan_id"], plan2["id"])

    def test_version_detail_lists_plans_and_trial_entry(self):
        self._upload_registry(VOLUMES[:3])
        resp = self.client.get("/versions/1")
        self.assertIn("抽检方案试算", resp.get_data(as_text=True))
        self._adopt_plan(d0="0", d1="2")
        resp = self.client.get("/versions/1")
        text = resp.get_data(as_text=True)
        self.assertIn("已采用的抽检方案", text)
        self.assertIn("按此方案核验", text)

    def test_version_detail_page(self):
        self._upload_registry(VOLUMES[:3])
        resp = self.client.get("/versions/1")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("JUAN-001", resp.get_data(as_text=True))
        resp = self.client.get("/versions/999", follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("不存在", resp.get_data(as_text=True))

    def _count_verifications(self) -> int:
        with db.get_db(self.db_path) as conn:
            return len(db.list_verifications(conn))


if __name__ == "__main__":
    unittest.main(verbosity=2)

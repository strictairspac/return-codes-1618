"""批量改道预演的语义等价、汇总版本、签发恢复与幂等测试。"""

import http.client
import json
import subprocess
import sys
import threading
from pathlib import Path

from app.access import Actor
from app.domain.contracts import POLICY, RECORDS
from app.errors import Conflict, Forbidden
from app.replay.core import (
    compile_world,
    destination_of,
    estimate_reroutes,
    full_replay,
    classify_order,
)
from app.replay.store import get_active_summary
from app.http_api import create_server
from tests.support import CatalogCase, EDITOR, PUBLISHER, VIEWER

REVIEW_RECORD = {
    "id": "RT-REVIEW", "label": "不合适直转复核", "terms": ["不合适"],
    "route": "open-box-review", "sealed": None,
}

ORDERS = [
    {"id": "B1", "text": "外箱裂角", "channel": "web", "sealed": None},
    {"id": "B2", "text": "裂角", "channel": "web", "sealed": False},
    {"id": "U1", "text": "不合适", "channel": "web", "sealed": None},
    {"id": "U2", "text": "不合适", "channel": "web", "sealed": False},
    {"id": "W1", "text": "寄错", "channel": "counter", "sealed": None},
]


def merge_policy(source=POLICY, **overrides):
    policy = json.loads(json.dumps(source))
    policy["edition"] = source.get("edition", 1) + 1
    for rule in policy["rules"]:
        if rule["channel"] == "web" and rule["from"] == "裂角":
            rule["to"] = "破裂"
    policy.update(overrides)
    return policy


class MatcherEquivalenceTests(CatalogCase):
    def test_fast_matcher_matches_domain_engine_on_demo_cases(self):
        from app.domain.engine import evaluate
        world = compile_world(POLICY, RECORDS)
        for query, _expected in [
            ({"text": "外箱裂角", "channel": "web"}, "RT-BREAK"),
            ({"text": "码不对", "channel": "phone", "sealed": True}, "RT-SEALED"),
            ({"text": "码不对", "channel": "phone"}, None),
            ({"text": "没有破裂，寄错", "channel": "counter"}, "RT-WRONG"),
            ({"text": "未知描述", "channel": "web"}, None),
        ]:
            ref = evaluate(query, RECORDS, POLICY, {})
            fast = classify_order(world, query, with_evidence=True)
            self.assertEqual(
                [i["id"] for i in ref["items"]], [i["id"] for i in fast["items"]])
            self.assertEqual(ref.get("question"), fast.get("question"))
            self.assertEqual(ref.get("pending_codes"), fast.get("pending_codes"))
            self.assertEqual(ref.get("reason"), fast.get("reason"))
            ref_dest = destination_of(ref)
            fast_dest = destination_of(fast)
            self.assertEqual(ref_dest["key"], fast_dest["key"])

    def test_merge_keeps_liejiao_route_but_full_batch_catches_bushishi(self):
        before = compile_world(POLICY, RECORDS)
        after = compile_world(merge_policy(), [*RECORDS, REVIEW_RECORD])
        report = full_replay(ORDERS, before, after, lanes=4)
        self.assertEqual(report["total"], 5)
        by_id = {record["order_id"]: record for record in report["rerouted_orders"]}
        # 裂角并入破裂：两个规范词都属于 RT-BREAK / damage-inspection，不改道。
        self.assertNotIn("B1", by_id)
        self.assertNotIn("B2", by_id)
        # 不合适在新词典下被直接挂到拆封复核队列：包装追问 -> open-box-review。
        self.assertIn("U1", by_id)
        u1 = by_id["U1"]
        self.assertEqual(u1["before"]["key"], "clarify:packaging")
        self.assertEqual(u1["after"]["key"], "route:open-box-review")
        self.assertEqual(u1["after"]["code"], "RT-REVIEW")
        self.assertIn("包装追问", u1["before_destination"])
        self.assertIn("拆封复核", u1["after_destination"])
        # sealed=false 的不合适原本就进 RT-OPEN，新代码加入后形成等权歧义。
        self.assertIn("U2", by_id)
        self.assertEqual(by_id["U2"]["before"]["key"], "route:open-box-review")
        self.assertEqual(by_id["U2"]["after"]["key"], "clarify:tie")
        # 无关短语不受影响。
        self.assertNotIn("W1", by_id)
        self.assertEqual(report["rerouted_count"], len(report["rerouted_orders"]))


class EstimatorTests(CatalogCase):
    def test_adaptive_estimate_is_within_five_percent_of_full(self):
        rng = __import__("random").Random(11)
        orders = []
        for i in range(2000):
            roll = rng.random()
            if roll < 0.12:
                orders.append({"id": f"E{i}", "text": "不合适", "channel": "web", "sealed": None})
            elif roll < 0.3:
                orders.append({"id": f"E{i}", "text": rng.choice(["裂角", "外箱裂角", "破裂"]),
                               "channel": "web", "sealed": None})
            else:
                orders.append({"id": f"E{i}", "text": rng.choice(["寄错", "买多", "发错型号", "未知描述"]),
                               "channel": rng.choice(["web", "phone", "counter"]),
                               "sealed": rng.choice([None, True, False])})
        before = compile_world(POLICY, RECORDS)
        after = compile_world(merge_policy(), [*RECORDS, REVIEW_RECORD])
        exact = full_replay(orders, before, after, lanes=8)
        estimate = estimate_reroutes(orders, before, after, lanes=8, seed="unit-seed")
        self.assertGreater(exact["rerouted_count"], 50)
        error = abs(estimate["estimated_rerouted"] - exact["rerouted_count"]) / exact["rerouted_count"]
        self.assertLessEqual(error, 0.05, (error, estimate["estimated_rerouted"],
                                             exact["rerouted_count"]))
        # 自适应要么精度达标，要么扩到全量（此时数字必然相等）。
        self.assertIn(estimate["stopped"], {"precision", "census"})


class SummaryVersionTests(CatalogCase):
    def setUp(self):
        super().setUp()
        self.generation = self.seed()
        self.payload_p1 = {
            "batch_id": "night-batch", "mode": "full", "lanes": 8,
            "orders": ORDERS,
            "baseline_policy": POLICY, "baseline_terms": RECORDS,
            "candidate_policy": merge_policy(), "candidate_terms": [*RECORDS, REVIEW_RECORD],
        }
        self.payload_p2 = {
            "batch_id": "night-batch", "mode": "full", "lanes": 8,
            "orders": [{"id": "L1", "text": "外箱裂角", "channel": "web", "sealed": None}],
            "baseline_policy": POLICY, "baseline_terms": RECORDS,
            "candidate_policy": merge_policy(), "candidate_terms": RECORDS,
        }

    def test_key_idempotency_and_content_dedup_do_not_duplicate_rows(self):
        first = self.catalog.replay_batch(PUBLISHER, self.payload_p1, key="same-key")
        self.assertFalse(first["reused"])
        sid = first["summary_id"]
        # 同账号同键同内容：直接读回原响应，不产生新版本。
        again = self.catalog.replay_batch(PUBLISHER, self.payload_p1, key="same-key")
        self.assertEqual(again["summary_id"], sid)
        self.assertEqual(again["rerouted_count"], first["rerouted_count"])
        # 同批同内容但换键/无键：内容指纹去重，复用同一汇总，明细不重复。
        rerun = self.catalog.replay_batch(PUBLISHER, self.payload_p1)
        self.assertTrue(rerun["reused"])
        self.assertEqual(rerun["summary_id"], sid)
        with self.catalog.store.transaction() as db:
            rows = db.execute("SELECT COUNT(*) AS n FROM replay_reroutes WHERE summary_id=?",
                              (sid,)).fetchone()["n"]
            summaries = db.execute("SELECT COUNT(*) AS n FROM replay_summaries WHERE batch_id=?",
                                   ("night-batch",)).fetchone()["n"]
        self.assertEqual(rows, first["rerouted_count"])
        self.assertEqual(summaries, 1)
        # 同键不同内容必须拒绝。
        changed = dict(self.payload_p1, orders=ORDERS[:1])
        with self.assertRaises(Conflict):
            self.catalog.replay_batch(PUBLISHER, changed, key="same-key")

    def test_failed_sign_keeps_previous_summary_and_rerun_is_stable(self):
        v1 = self.catalog.replay_batch(PUBLISHER, self.payload_p1, key="run-v1")
        self.catalog.sign_replay(PUBLISHER, {"batch_id": "night-batch",
                                             "summary_id": v1["summary_id"],
                                             "expected_generation": self.generation})
        active = self.catalog.replay_summary(PUBLISHER, "night-batch")
        self.assertEqual(active["summary_id"], v1["summary_id"])
        self.assertEqual(active["rerouted_count"], v1["rerouted_count"])

        v2 = self.catalog.replay_batch(PUBLISHER, self.payload_p2, key="run-v2")
        self.assertGreater(v2["version"], v1["version"])
        # 签发时线上代次不匹配 -> 失败，事务回滚，旧版汇总仍是当前版本。
        with self.assertRaises(Conflict):
            self.catalog.sign_replay(PUBLISHER, {"batch_id": "night-batch",
                                                 "summary_id": v2["summary_id"],
                                                 "expected_generation": self.generation + 99})
        active_after_failure = self.catalog.replay_summary(PUBLISHER, "night-batch")
        self.assertEqual(active_after_failure["summary_id"], v1["summary_id"])
        self.assertEqual(active_after_failure["rerouted_count"], v1["rerouted_count"])
        # 重跑第二批：复用 v2，改道单和数字不重复。
        v2_rerun = self.catalog.replay_batch(PUBLISHER, self.payload_p2)
        self.assertTrue(v2_rerun["reused"])
        self.assertEqual(v2_rerun["summary_id"], v2["summary_id"])
        with self.catalog.store.transaction() as db:
            pointer = db.execute("SELECT summary_id FROM replay_active WHERE batch_id=?",
                                 ("night-batch",)).fetchone()["summary_id"]
            v2_rows = db.execute("SELECT COUNT(*) AS n FROM replay_reroutes WHERE summary_id=?",
                                 (v2["summary_id"],)).fetchone()["n"]
        self.assertEqual(pointer, v1["summary_id"])
        self.assertEqual(v2_rows, v2["rerouted_count"])

        # 代次匹配后签发 v2，再显式恢复上一版 v1。
        self.catalog.sign_replay(PUBLISHER, {"batch_id": "night-batch",
                                             "summary_id": v2["summary_id"],
                                             "expected_generation": self.generation})
        self.assertEqual(self.catalog.replay_summary(PUBLISHER, "night-batch")["summary_id"],
                         v2["summary_id"])
        restored = self.catalog.restore_replay(PUBLISHER, {"batch_id": "night-batch",
                                                           "summary_id": v1["summary_id"]})
        self.assertEqual(restored["summary_id"], v1["summary_id"])
        self.assertEqual(self.catalog.replay_summary(PUBLISHER, "night-batch")["summary_id"],
                         v1["summary_id"])

    def test_viewer_cannot_replay_or_sign(self):
        with self.assertRaises(Forbidden):
            self.catalog.replay_batch(VIEWER, self.payload_p1)
        with self.assertRaises(Forbidden):
            self.catalog.sign_replay(VIEWER, {"batch_id": "night-batch"})

    def test_editor_can_replay_but_not_sign(self):
        result = self.catalog.replay_batch(EDITOR, self.payload_p1)
        self.assertEqual(result["total"], 5)
        with self.assertRaises(Forbidden):
            self.catalog.sign_replay(EDITOR, {"batch_id": "night-batch",
                                              "summary_id": result["summary_id"]})


class ReplayHttpTests(CatalogCase):
    def setUp(self):
        super().setUp()
        self.generation = self.seed()
        tokens = {"viewer-token-000000000000000001": VIEWER,
                  "editor-token-000000000000000002": Actor("http-editor", "editor"),
                  "publisher-token-000000000000000003": PUBLISHER}
        self.server = create_server(("127.0.0.1", 0), self.catalog, tokens)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                        kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def post(self, path, token, body):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            conn.request("POST", path, json.dumps(body),
                         {"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def test_replay_endpoint_and_sign_roles(self):
        payload = {"batch_id": "http-batch", "orders": ORDERS,
                   "baseline_policy": POLICY, "baseline_terms": RECORDS,
                   "candidate_policy": merge_policy(),
                   "candidate_terms": [*RECORDS, REVIEW_RECORD]}
        status, body = self.post("/v1/replay", "viewer-token-000000000000000001", payload)
        self.assertEqual(status, 403)
        status, body = self.post("/v1/replay", "editor-token-000000000000000002", payload)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["total"], 5)
        self.assertEqual(body["rerouted_count"], 2)  # U1 追问→路由，U2 路由→等权歧义
        status, signed = self.post("/v1/replay/sign", "editor-token-000000000000000002",
                                    {"batch_id": "http-batch", "summary_id": body["summary_id"]})
        self.assertEqual(status, 403)
        status, signed = self.post("/v1/replay/sign", "publisher-token-000000000000000003",
                                   {"batch_id": "http-batch", "summary_id": body["summary_id"],
                                    "expected_generation": self.generation})
        self.assertEqual(status, 200, signed)
        self.assertTrue(signed["active"])


class ReplayCliTests(CatalogCase):
    def test_cli_replay_file_roundtrip_and_rerun(self):
        orders_path = self.database.parent / "returns.json"
        orders_path.write_text(json.dumps(ORDERS, ensure_ascii=False), encoding="utf-8")
        summary_path = self.database.parent / "summary.json"

        def run(*extra):
            return subprocess.run(
                [sys.executable, "-m", "app", "--db", str(self.database),
                 "--actor", "cli-night", "--role", "publisher", "replay",
                 "--orders", str(orders_path), "--merge", "裂角:破裂:web",
                 "--batch-id", "cli-batch", "--key", "cli-key-1",
                 "--out", str(summary_path), *extra],
                capture_output=True, text=True, timeout=30)

        first = run()
        self.assertEqual(first.returncode, 0, first.stderr)
        report = json.loads(first.stdout)
        self.assertEqual(report["total"], 5)
        self.assertIn("rerouted_count", report)
        self.assertTrue(summary_path.exists())
        on_disk = json.loads(summary_path.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["batch_id"], "cli-batch")
        # 同键重跑：幂等读回，退出码 0 且汇总 id 不变。
        second = run()
        self.assertEqual(second.returncode, 0, second.stderr)
        again = json.loads(second.stdout)
        self.assertEqual(again["summary_id"], report["summary_id"])
        self.assertEqual(again["rerouted_count"], report["rerouted_count"])

"""预演编排：解析请求、选取两个词典世界、执行回放并落版本汇总。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app import journal, releases
from app.domain.contracts import POLICY, RECORDS
from app.errors import BusinessError, Conflict
from app.jsoncodec import digest, load
from app.policies import get as get_policy

from app.replay.core import run_replay
from app.replay.inputs import apply_merge, load_orders, load_records, resolve_policy
from app.replay.store import _fast_dump
from app.replay import store


def _resolve_path(value: str, base_dir: Path | None) -> str:
    path = Path(value).expanduser()
    if path.exists():
        return str(path)
    if base_dir is not None:
        sibling = base_dir / value
        if sibling.exists():
            return str(sibling)
    return value


def _load_terms(spec: Any, base_dir: Path | None):
    if spec is None:
        return None
    if isinstance(spec, str):
        spec = _resolve_path(spec, base_dir)
    return load_records(spec)


def _looks_like_policy(value: Any) -> bool:
    return isinstance(value, dict) and ("rules" in value or "channels" in value)


def _load_policy(spec: Any, db, base_dir: Path | None, default: dict):
    if spec is None:
        return dict(default)
    if isinstance(spec, str) and not spec.startswith("revision:") and ":" not in spec:
        spec = _resolve_path(spec, base_dir)
    if isinstance(spec, dict) and "policy_file" in spec:
        spec = _resolve_path(spec["policy_file"], base_dir)
    return resolve_policy(spec, db=db, default=default)


def _live_world(store) -> tuple[dict, list[dict], int | None, int | None, str]:
    """读取当前线上发布作为基线世界；没有发布时回退内置演示词典。"""
    with store.transaction() as db:
        current = releases.active(db)
        if current is None:
            return dict(POLICY), [dict(row) for row in RECORDS], None, None, "builtin"
        policy = get_policy(db, current["revision"])
        records = [body for _, _, body in releases.checked_snapshot(db, current)]
        return policy, records, current["generation"], current["revision"], "live"


def prepare_request(payload: dict, store, base_dir: Path | None = None) -> dict:
    if not isinstance(payload, dict):
        raise BusinessError("预演请求必须是 JSON 对象")
    mode = payload.get("mode", "full")
    if mode not in {"full", "estimate"}:
        raise BusinessError("mode 必须是 full 或 estimate")
    lanes = payload.get("lanes", 24)
    if type(lanes) is not int or not 1 <= lanes <= 64:
        raise BusinessError("lanes 必须是 1–64 的整数")
    sample_size = payload.get("sample_size")
    if sample_size is not None and (type(sample_size) is not int or not 1 <= sample_size <= 200_000):
        raise BusinessError("sample_size 必须是 1–200000 的整数")
    seed = str(payload.get("seed") or "night-shift-replay")

    orders_spec = payload.get("orders")
    orders_file_keys = ("orders_file", "orders_path", "returns_file", "returns_path",
                        "tickets_file", "batch_file", "data_file", "input_file", "input_path")
    if orders_spec is None:
        for key in orders_file_keys:
            if payload.get(key):
                orders_spec = _resolve_path(str(payload[key]), base_dir)
                break
    if orders_spec is None:
        raise BusinessError("请提供当天待处理退货（orders 或 orders_file）")
    orders = load_orders(orders_spec)

    base_policy, base_records, live_generation, live_revision, baseline_source = _live_world(store)

    # 共享词条文件同时作用于两个世界（当晚的两万条原因词条是现行词典全集）。
    shared_terms_spec = (payload.get("terms") or payload.get("terms_file")
                         or payload.get("terms_path") or payload.get("reason_terms_file")
                         or payload.get("dictionary_file") or payload.get("records"))
    if isinstance(shared_terms_spec, str):
        shared_terms_spec = _resolve_path(shared_terms_spec, base_dir)
    shared_terms = _load_terms(shared_terms_spec, base_dir)

    baseline_world = payload.get("baseline") if isinstance(payload.get("baseline"), dict) else {}
    candidate_world = payload.get("candidate") if isinstance(payload.get("candidate"), dict) else {}

    def _policy_spec(world: dict):
        if world.get("policy") or world.get("policy_file"):
            return world.get("policy") or world.get("policy_file")
        if _looks_like_policy(world):
            return world
        return None

    baseline_policy = _load_policy(
        payload.get("baseline_policy") or payload.get("baseline_policy_file")
        or _policy_spec(baseline_world), store, base_dir, base_policy)
    baseline_terms = _load_terms(
        payload.get("baseline_terms") or payload.get("baseline_terms_file")
        or baseline_world.get("terms") or baseline_world.get("terms_file")
        or baseline_world.get("records"), base_dir)
    if baseline_terms is None:
        baseline_terms = shared_terms if shared_terms is not None else base_records

    merge = payload.get("merge")
    candidate_policy_spec = (payload.get("candidate_policy")
                             or payload.get("candidate_policy_file")
                             or _policy_spec(candidate_world)
                             or payload.get("policy") or payload.get("policy_file"))
    if merge is not None:
        candidate_policy = apply_merge(baseline_policy, merge)
    elif candidate_policy_spec is not None:
        candidate_policy = _load_policy(candidate_policy_spec, store, base_dir, baseline_policy)
    else:
        candidate_policy = dict(baseline_policy)

    candidate_terms = _load_terms(
        payload.get("candidate_terms") or payload.get("candidate_terms_file")
        or candidate_world.get("terms") or candidate_world.get("terms_file")
        or candidate_world.get("records"), base_dir)
    if candidate_terms is None:
        candidate_terms = shared_terms if shared_terms is not None else baseline_terms

    batch_id = payload.get("batch_id") or payload.get("batch_key")
    if batch_id is not None and not isinstance(batch_id, str):
        raise BusinessError("batch_id 必须是字符串")

    identity = digest({
        "orders": orders,
        "baseline_policy": baseline_policy,
        "baseline_records": baseline_terms,
        "candidate_policy": candidate_policy,
        "candidate_records": candidate_terms,
        "mode": mode, "lanes": lanes, "seed": seed, "sample_size": sample_size,
    })
    store_request = {
        "batch_id": batch_id, "mode": mode, "lanes": lanes, "seed": seed,
        "sample_size": sample_size, "persist": payload.get("persist", True),
        "baseline_source": baseline_source, "baseline_generation": live_generation,
        "baseline_revision": live_revision,
        "orders_count": len(orders),
        "orders_fingerprint": digest(orders),
        "baseline_terms_count": len(baseline_terms),
        "candidate_terms_count": len(candidate_terms),
        "baseline_policy_fingerprint": digest(baseline_policy),
        "candidate_policy_fingerprint": digest(candidate_policy),
        "merge": merge,
        "identity": identity,
    }
    return {
        "payload": payload, "orders": orders,
        "baseline_policy": baseline_policy, "baseline_records": baseline_terms,
        "candidate_policy": candidate_policy, "candidate_records": candidate_terms,
        "mode": mode, "lanes": lanes, "seed": seed, "sample_size": sample_size,
        "batch_id": batch_id, "identity": identity, "store_request": store_request,
        "persist": payload.get("persist", True),
    }


class ReplayService:
    def __init__(self, store):
        self.store = store

    def run(self, actor, payload: dict, key: str | None = None, base_dir: Path | None = None) -> dict:
        actor.require("preview")
        prepared = prepare_request(payload, self.store, base_dir)
        identity = prepared["identity"]
        if key:
            with self.store.transaction() as db:
                saved = db.execute(
                    "SELECT fingerprint,response FROM requests WHERE actor=? AND key=?",
                    (actor.name, key)).fetchone()
            if saved is not None:
                if saved["fingerprint"] != identity:
                    raise Conflict("Idempotency key belongs to different batch content")
                return load(saved["response"])

        try:
            result = run_replay(prepared["orders"], prepared["baseline_policy"],
                                prepared["baseline_records"], prepared["candidate_policy"],
                                prepared["candidate_records"], lanes=prepared["lanes"],
                                mode=prepared["mode"], seed=prepared["seed"],
                                sample_size=prepared["sample_size"])
        except (ValueError, TypeError, KeyError, OverflowError) as error:
            raise BusinessError(f"预演输入或词典无效: {str(error)[:300]}") from error
        result["batch_fingerprint"] = identity

        if not prepared["persist"]:
            result["stored"] = False
            return result

        with self.store.transaction(write=True) as db:
            if key:  # 写锁内复查，串行化同一幂等键的并发重跑
                saved = db.execute(
                    "SELECT fingerprint,response FROM requests WHERE actor=? AND key=?",
                    (actor.name, key)).fetchone()
                if saved is not None:
                    if saved["fingerprint"] != identity:
                        raise Conflict("Idempotency key belongs to different batch content")
                    return load(saved["response"])
            meta = store.persist_summary(db, actor.name, prepared["store_request"], result)
            journal.append(db, actor.name, "replay", None, {
                "batch_id": meta["batch_id"], "summary_id": meta["summary_id"],
                "version": meta["version"], "reused": meta["reused"],
                "mode": result["mode"], "total": result["total"],
                "rerouted_count": result["rerouted_count"],
            })
            response = {**result, **meta, "stored": True}
            if key:
                db.execute("INSERT INTO requests(actor,key,fingerprint,response) VALUES (?,?,?,?)",
                           (actor.name, key, identity, _fast_dump(response)))
        return response

    def list_summaries(self, actor, batch_id: str | None = None, limit: int = 100) -> dict:
        actor.require("preview")
        with self.store.transaction() as db:
            return {"summaries": store.list_summaries(db, batch_id, limit)}

    def get_summary(self, actor, batch_id: str, active: bool = True) -> dict:
        actor.require("preview")
        if not isinstance(batch_id, str) or not batch_id.strip():
            raise BusinessError("batch_id 不能为空")
        with self.store.transaction() as db:
            return store.get_active_summary(db, batch_id.strip()) if active else store.get_summary(db, batch_id.strip())

    def sign(self, actor, payload: dict) -> dict:
        actor.require("publish")
        batch_id = payload.get("batch_id")
        if not isinstance(batch_id, str) or not batch_id.strip():
            raise BusinessError("batch_id 不能为空")
        summary_id = payload.get("summary_id")
        if summary_id is not None and type(summary_id) is not int:
            raise BusinessError("summary_id 必须是整数")
        expected = payload.get("expected_generation")
        if expected is not None and type(expected) is not int:
            raise BusinessError("expected_generation 必须是整数")
        with self.store.transaction(write=True) as db:
            result = store.sign_summary(db, actor.name, batch_id.strip(), summary_id, expected)
            journal.append(db, actor.name, "replay-sign",
                           result.get("active_release_generation"),
                           {"batch_id": batch_id, "summary_id": result["summary_id"],
                            "version": result["version"]})
        return result

    def restore(self, actor, payload: dict) -> dict:
        actor.require("publish")
        batch_id = payload.get("batch_id")
        summary_id = payload.get("summary_id")
        if not isinstance(batch_id, str) or not batch_id.strip() or type(summary_id) is not int:
            raise BusinessError("restore 需要 batch_id 和整数 summary_id")
        with self.store.transaction(write=True) as db:
            result = store.restore_summary(db, actor.name, batch_id.strip(), summary_id)
            journal.append(db, actor.name, "replay-restore", None,
                           {"batch_id": batch_id, "summary_id": summary_id})
        return result

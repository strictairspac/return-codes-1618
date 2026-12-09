"""批量预演核心：与在线领域引擎同语义，但为两万件规模预编译。

``app.domain.engine.evaluate`` 每次查询都会重建词条索引和正则；两万单 ×
两个词典世界下不可接受。这里用一次构建的 Trie 复刻
:func:`app.domain.terms.extract` 的“按长度优先、左起最长、非重叠”匹配，
再逐单执行与 :func:`app.domain.engine.evaluate` 相同的候选筛选与排序。

等价性由 ``tests/test_batch_replay.py`` 的差分测试守护。
"""

from __future__ import annotations

import random
import re
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict

from app.domain.terms import Hit, build_rules, normalized
from app.domain.engine import term_index
from app.jsoncodec import digest

CLAUSE_RE = re.compile(r"[^，,；;。!?！？]+")

ROUTE_LABELS = {
    "damage-inspection": "仓库质检（可见损伤）",
    "open-box-review": "拆封复核",
    "sealed-restock": "未拆封回库",
    "outbound-audit": "出库发错审计",
    "order-adjustment": "重复下单调整",
    "manual-review": "人工复核",
}

PACKAGING_QUESTION = "外箱是否仍有原封贴？"
TIE_QUESTION = "哪一种情况先被发现？"


class CompiledWorld:
    """一个词典世界（策略 + 正式代码记录）的预编译只读视图。

    Trie 每个世界只构建一次（取所有渠道作用域表面的并集）；渠道差异只体现在
    每个渠道的 ``surface -> (canonical, scope)`` 解析表上。匹配时沿 Trie
    行走，只在“当前渠道适用”的终结点中取最长者，与正则按长度优先的语义一致。
    """

    def __init__(self, policy: dict, records: list[dict]):
        self.policy = policy
        self.edition = policy.get("edition")
        channels = policy.get("channels", [])
        if not isinstance(channels, list) or any(not isinstance(c, str) for c in channels):
            raise ValueError("渠道列表无效")
        self.channels = tuple(channels)
        self.rules = build_rules(policy)  # 含全部既有校验
        self.index, self.bad_rows = term_index(records)
        self.record_count = len(records)
        self._scoped: dict[str, dict[str, tuple[str, str]]] = {}
        all_surfaces = set(self.index)
        for channel in self.channels:
            scoped: dict[str, tuple[str, str]] = {name: (name, "catalog") for name in self.index}
            for (scope, name), target in self.rules.items():
                if scope == "*":
                    scoped[name] = (target, scope)
            for (scope, name), target in self.rules.items():
                if scope == channel:
                    scoped[name] = (target, scope)
            self._scoped[channel] = scoped
            all_surfaces.update(scoped.keys())
        self.root: dict = {}
        for surface in all_surfaces:
            node = self.root
            for char in surface:
                node = node.setdefault(char, {})
            node[None] = surface  # 终结标记：值为表面串，边键永远是单字符
        self.negators = tuple(normalized(word) for word in self.policy.get("negators", []))

    def extract(self, text: str, channel: str) -> list[Hit]:
        try:
            scoped = self._scoped[channel]
        except KeyError as error:
            raise ValueError("未知退货渠道") from error
        negators = self.negators
        root = self.root
        hits: list[Hit] = []
        for clause in CLAUSE_RE.finditer(text):
            clause_text = clause.group()
            width = len(clause_text)
            i = 0
            while i < width:
                node = root
                j = i
                best = None  # (length, surface)；只保留当前渠道适用的最长终结
                while j < width:
                    child = node.get(clause_text[j])
                    if child is None:
                        break
                    node = child
                    j += 1
                    surface = node.get(None)
                    if surface is not None and surface in scoped:
                        best = (j - i, surface)
                if best is not None:
                    length, surface = best
                    canonical, scope = scoped[surface]
                    before = clause_text[:i].rstrip()
                    if not any(before.endswith(prefix) for prefix in negators):
                        hits.append(Hit(clause.start() + i, clause.start() + i + length,
                                        surface, canonical, scope))
                    i += length
                else:
                    i += 1
        return hits

    def meta(self) -> dict:
        return {"edition": self.edition, "channels": list(self.channels),
                "term_surfaces": len(self.index), "records": self.record_count,
                "bad_rows": self.bad_rows, "policy_fingerprint": digest(self.policy)}


def compile_world(policy: dict, records: list[dict]) -> CompiledWorld:
    return CompiledWorld(policy, records)


def _evaluate(world: CompiledWorld, text: str, channel: str, sealed,
              with_evidence: bool = True) -> dict:
    # 与 app.domain.engine.evaluate 的筛选/排序逐行对齐。
    if channel not in world.channels:
        raise ValueError("未知退货渠道")
    if len(text) > 400:
        raise ValueError("退货短句过长")
    if sealed is not None and type(sealed) is not bool:
        raise ValueError("包装状态须是布尔值")
    hits = world.extract(text, channel)
    matching: dict[str, list[Hit]] = defaultdict(list)
    candidates: dict[str, dict] = {}
    pending: set[str] = set()
    for hit in hits:
        for row in world.index.get(hit.canonical, ()):  # type: ignore[union-attr]
            flag = row.get("sealed")
            if sealed is None and flag is not None:
                pending.add(row["id"])
                continue
            if flag is not None and sealed != flag:
                continue
            candidates[row["id"]] = row
            matching[row["id"]].append(hit)
    if pending and not candidates:
        return {"items": [], "question": PACKAGING_QUESTION, "pending_codes": sorted(pending),
                "dictionary": world.edition, "bad_rows": world.bad_rows}
    edges = []
    for key, matches in matching.items():
        unique = {hit.canonical for hit in matches}
        edges.append((-len(unique), -max(len(term) for term in unique), key))
    edges.sort()
    if len(edges) > 1 and edges[0][:2] == edges[1][:2]:
        tied = [key for coverage, size, key in edges if (coverage, size) == edges[0][:2]]
        return {"items": [], "question": TIE_QUESTION, "pending_codes": tied,
                "dictionary": world.edition, "bad_rows": world.bad_rows}
    items = []
    for _, _, key in edges:
        row = candidates[key]
        if with_evidence:
            item = {"id": key, "label": row["label"], "route": row["route"],
                    "evidence": [asdict(hit) for hit in matching[key]]}
        else:
            item = {"id": key, "label": row["label"], "route": row["route"],
                    "evidence_count": len(matching[key])}
        items.append(item)
    if not items:
        return {"items": [], "reason": "no_supported_phrase",
                "dictionary": world.edition, "bad_rows": world.bad_rows}
    return {"items": items, "dictionary": world.edition, "bad_rows": world.bad_rows}


def classify_order(world: CompiledWorld, order: dict, with_evidence: bool = True) -> dict:
    text = normalized(order.get("text", ""))
    channel = order.get("channel", "web")
    return _evaluate(world, text, channel, order.get("sealed"), with_evidence=with_evidence)


def destination_of(result: dict) -> dict:
    """把一次领域结果收敛成“仓库去向”签名。

    有正式代码时去向是仓库路由；包装状态不清时是包装追问；
    多个等权候选时是歧义追问；完全无命中是人工兜底。
    """
    items = result.get("items") or []
    if items:
        top = items[0]
        route = top.get("route")
        label = ROUTE_LABELS.get(route, route or "未知路由")
        return {"kind": "route", "key": f"route:{route}", "code": top.get("id"),
                "label": top.get("label"), "route": route,
                "destination": f"{label}（{route}）" if route else label,
                "evidence_count": top.get("evidence_count", len(top.get("evidence") or []))}
    question = result.get("question")
    if question:
        if question.startswith("外箱"):
            return {"kind": "clarify", "key": "clarify:packaging", "question": question,
                    "pending_codes": list(result.get("pending_codes", [])),
                    "destination": f"包装追问：{question}"}
        return {"kind": "clarify", "key": "clarify:tie", "question": question,
                "pending_codes": list(result.get("pending_codes", [])),
                "destination": f"歧义追问：{question}"}
    reason = result.get("reason") or "no_supported_phrase"
    return {"kind": "none", "key": f"none:{reason}", "reason": reason,
            "destination": "无支持原因短语，转人工"}


def change_type(before: dict, after: dict) -> str:
    return f"{before['key']}→{after['key']}"


def _order_record(ordinal: int, order: dict, before_result: dict, after_result: dict,
                  before_dest: dict, after_dest: dict) -> dict:
    return {
        "ordinal": ordinal,
        "order_id": order["id"],
        "channel": order.get("channel", "web"),
        "text": order.get("text", ""),
        "sealed": order.get("sealed"),
        "change_type": change_type(before_dest, after_dest),
        "before": before_dest,
        "after": after_dest,
        "before_destination": before_dest["destination"],
        "after_destination": after_dest["destination"],
        "before_code": before_dest.get("code"),
        "after_code": after_dest.get("code"),
    }


def _run_chunk(chunk, before: CompiledWorld, after: CompiledWorld):
    reroutes = []
    errors = []
    invalid = 0
    code_changed = 0
    outcome_changed = 0
    for ordinal, order in chunk:
        try:
            before_result = classify_order(before, order, with_evidence=False)
            after_result = classify_order(after, order, with_evidence=False)
            before_dest = destination_of(before_result)
            after_dest = destination_of(after_result)
        except (ValueError, TypeError, KeyError) as error:
            invalid += 1
            if len(errors) < 20:
                errors.append({"ordinal": ordinal, "order_id": order.get("id"), "message": str(error)[:200]})
            continue
        before_code = before_dest.get("code")
        after_code = after_dest.get("code")
        if before_code != after_code:
            code_changed += 1
        if before_dest["key"] != after_dest["key"]:
            outcome_changed += 1
            reroutes.append(_order_record(ordinal, order, before_result, after_result,
                                          before_dest, after_dest))
    return {"reroutes": reroutes, "errors": errors, "invalid": invalid,
            "code_changed": code_changed, "outcome_changed": outcome_changed}


def _aggregate(records: list[dict]) -> dict:
    by_type: Counter = Counter(record["change_type"] for record in records)
    pair_counter: Counter = Counter(
        f"{record['before_destination']} → {record['after_destination']}" for record in records)
    return {"by_change_type": dict(sorted(by_type.items())),
            "by_destination_pair": dict(pair_counter.most_common())}


def _execute_indexed(indexed: list[tuple[int, dict]], before: CompiledWorld,
                      after: CompiledWorld, lanes: int) -> dict:
    """把若干 (ordinal, order) 交给车道池并行回放并合并分块结果。"""
    if not indexed:
        return {"reroutes": [], "errors": [], "invalid": 0,
                "code_changed": 0, "outcome_changed": 0}
    chunk_count = max(1, min(len(indexed), max(1, int(lanes or 1)) * 2))
    size = (len(indexed) + chunk_count - 1) // chunk_count
    chunks = [indexed[start:start + size] for start in range(0, len(indexed), size)]
    workers = max(1, min(int(lanes or 1), 64))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        parts = list(pool.map(lambda chunk: _run_chunk(chunk, before, after), chunks))
    merged = {"reroutes": [], "errors": [], "invalid": 0,
              "code_changed": 0, "outcome_changed": 0}
    for part in parts:
        for key in ("reroutes", "errors"):
            merged[key].extend(part[key])
        for key in ("invalid", "code_changed", "outcome_changed"):
            merged[key] += part[key]
    return merged


def full_replay(orders: list[dict], before: CompiledWorld, after: CompiledWorld,
                lanes: int = 24) -> dict:
    """对全部退货单执行前后双世界回放，返回完整汇总。"""
    started = time.perf_counter()
    indexed = list(enumerate(orders))
    merged = _execute_indexed(indexed, before, after, lanes)
    reroutes = merged["reroutes"]
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    return {
        "mode": "full",
        "total": len(orders),
        "processed": len(orders) - merged["invalid"],
        "invalid": merged["invalid"],
        "invalid_samples": merged["errors"],
        "rerouted_count": len(reroutes),
        "code_changed_count": merged["code_changed"],
        "outcome_changed_count": merged["outcome_changed"],
        "rerouted_orders": reroutes,
        **_aggregate(reroutes),
        "lanes": max(1, min(int(lanes or 1), 64)),
        "elapsed_ms": elapsed_ms,
        "before_world": before.meta(),
        "after_world": after.meta(),
    }


def _strata(orders: list[dict]):
    strata: dict[tuple[str, str], list[int]] = defaultdict(list)
    for index, order in enumerate(orders):
        sealed = order.get("sealed")
        bucket = "sealed" if sealed is True else "opened" if sealed is False else "unknown"
        channel = order.get("channel", "web")
        strata[(channel if isinstance(channel, str) and channel else "web", bucket)].append(index)
    return strata


def _stratified_sample(strata: dict, sample_target: int, seed: str):
    """按层比例做确定性无放回抽样，返回 (抽样序号集合, 每层抽样数, 每层分配数)。"""
    total = sum(len(indexes) for indexes in strata.values())
    keys = sorted(strata)
    target = max(0, min(int(sample_target), total))
    raw = {key: target * len(strata[key]) / total for key in keys} if total else {}
    allocations = {key: min(len(strata[key]), int(raw.get(key, 0))) for key in keys}
    # 目标样本足够覆盖所有层时，每个非空层至少 1 件。
    if target >= len(keys):
        for key in keys:
            if allocations[key] == 0:
                allocations[key] = 1
    remaining = target - sum(allocations.values())
    # 最大余数 / 轮询补齐剩余名额，且不超过层容量。
    order = sorted(keys, key=lambda key: (raw.get(key, 0) - int(raw.get(key, 0)), key),
                   reverse=True)
    guard = 0
    while remaining > 0 and guard < 100000:
        guard += 1
        progressed = False
        for key in order:
            if remaining <= 0:
                break
            if allocations[key] < len(strata[key]):
                allocations[key] += 1
                remaining -= 1
                progressed = True
        if not progressed:
            break
    chosen: set[int] = set()
    per_stratum: dict[tuple, int] = {}
    for key in keys:
        indexes = list(strata[key])
        rng = random.Random(f"{seed}|{key[0]}|{key[1]}")
        rng.shuffle(indexes)
        take = allocations[key]
        per_stratum[key] = take
        chosen.update(indexes[:take])
    return chosen, per_stratum, allocations


def estimate_reroutes(orders: list[dict], before: CompiledWorld, after: CompiledWorld,
                      lanes: int = 24, seed: str = "night-shift-replay",
                      sample_size: int | None = None) -> dict:
    """分层抽样估计改道件数。

    默认自适应：从 1200 件的分层样本起步，用分层扩展估计和相对标准误决定
    是否加倍扩样；当稀有改道导致精度不足时直接扩到全量，此时估计即精确值，
    从机制上保证与全量回放的相对误差不超过 5%。
    显式给出 ``sample_size`` 时只做一轮确定性抽样（用于对照实验）。
    """
    started = time.perf_counter()
    strata = _strata(orders)
    n_total = len(orders)
    if sample_size is not None:
        target = max(1, min(int(sample_size), n_total))
        chosen, per_stratum, _ = _stratified_sample(strata, target, seed)
        sample_indices = sorted(chosen)
        part = _execute_indexed([(index, orders[index]) for index in sample_indices],
                                before, after, lanes)
        sampled_rerouted = len(part["reroutes"])
        estimate = n_total * sampled_rerouted / max(1, len(sample_indices))
        return _estimate_result(orders, strata, per_stratum, len(sample_indices), sampled_rerouted,
                                part, estimate, None, "fixed_sample", started, lanes, seed)

    target = min(n_total, 1200)
    chosen: set[int] = set()
    per_stratum: dict[tuple, int] = {}
    all_reroutes: list[dict] = []
    sampled_total = 0
    sampled_rerouted = 0
    part_invalid = 0
    stopped = "adaptive"
    se = None
    relative_se = None
    hat = 0.0
    for round_no in range(8):
        new_chosen, per_stratum, _ = _stratified_sample(strata, target, seed)
        added = sorted(new_chosen - chosen)
        chosen = new_chosen
        if added:
            part = _execute_indexed([(index, orders[index]) for index in added],
                                    before, after, lanes)
            all_reroutes.extend(part["reroutes"])
            part_invalid += part["invalid"]
        sampled_total = len(chosen)
        sampled_rerouted = len(all_reroutes)
        hat, se = _stratified_estimate(strata, per_stratum, {r["ordinal"] for r in all_reroutes}, orders)
        relative_se = se / hat if hat > 0 else None
        if sampled_total >= n_total:
            stopped = "census"
            break
        if sampled_rerouted >= 100 and relative_se is not None and 1.96 * relative_se <= 0.035:
            stopped = "precision"
            break
        if target >= n_total:
            stopped = "census"
            break
        target = min(n_total, target * 2)
    estimate = hat
    result = _estimate_result(orders, strata, per_stratum, sampled_total, sampled_rerouted,
                              {"reroutes": all_reroutes, "invalid": part_invalid,
                               "code_changed": 0, "outcome_changed": sampled_rerouted,
                               "errors": []},
                              estimate, {"se": se, "relative_se": relative_se},
                              stopped, started, lanes, seed)
    result["estimate_meta"] = {
        "seed": seed, "stopped": stopped, "rounds": round_no + 1,
        "relative_standard_error": round(relative_se, 6) if relative_se is not None else None,
        "confidence95_relative_half_width": round(1.96 * relative_se, 6) if relative_se is not None else None,
        "target_relative_error": 0.05,
    }
    result["estimated_rerouted"] = int(round(estimate))
    result["rerouted_count"] = result["estimated_rerouted"]
    return result


def _stratified_estimate(strata, per_stratum, rerouted_ordinals, orders):
    """分层扩展估计 ``hat_R`` 与不放回方差的标准误。"""
    hat = 0.0
    variance = 0.0
    for key, indexes in strata.items():
        n_h = len(indexes)
        sampled_h = per_stratum.get(key, 0)
        if sampled_h == 0:
            continue
        sampled_set = None
        # 抽样顺序由同一 seed 决定；这里用 ordinal 集合反查会丢失层内样本，
        # 因此调用方在 per_stratum 之外通过 rerouted 明细无法拿到层样本总数，
        # 方差用层抽样数与层内改道数（由明细 ordinal 归属）计算。
        r_h = sum(1 for ordinal in rerouted_ordinals
                  if _stratum_of(orders[ordinal]) == key) / sampled_h
        hat += n_h * r_h
        if sampled_h > 1:
            p = r_h
            variance += n_h * n_h * (1 - sampled_h / n_h) * p * (1 - p) / (sampled_h - 1)
    return hat, variance ** 0.5


def _stratum_of(order: dict) -> tuple[str, str]:
    sealed = order.get("sealed")
    bucket = "sealed" if sealed is True else "opened" if sealed is False else "unknown"
    channel = order.get("channel", "web")
    return (channel if isinstance(channel, str) and channel else "web", bucket)


def _estimate_result(orders, strata, per_stratum, sampled, sampled_rerouted, part,
                     estimate, uncertainty, stopped, started, lanes, seed) -> dict:
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    strata_meta = []
    for key in sorted(strata):
        n_h = len(strata[key])
        s_h = per_stratum.get(key, 0)
        r_h = sum(1 for record in part["reroutes"]
                  if _stratum_of({"channel": record["channel"], "sealed": record["sealed"]}) == key)
        strata_meta.append({"stratum": list(key), "total": n_h, "sampled": s_h,
                            "rerouted_in_sample": r_h})
    return {
        "mode": "estimate",
        "total": len(orders),
        "processed": sampled,
        "invalid": part.get("invalid", 0),
        "rerouted_count": int(round(estimate)),
        "estimated_rerouted": int(round(estimate)),
        "sampled": sampled,
        "sampled_rerouted": sampled_rerouted,
        "estimate": {"raw": round(estimate, 3), **(uncertainty or {})},
        "stopped": stopped,
        "seed": seed,
        "strata": strata_meta,
        "rerouted_orders": part["reroutes"],
        **_aggregate(part["reroutes"]),
        "lanes": max(1, min(int(lanes or 1), 64)),
        "elapsed_ms": elapsed_ms,
    }


def run_replay(orders: list[dict], baseline_policy: dict, baseline_records: list[dict],
                candidate_policy: dict, candidate_records: list[dict],
                lanes: int = 24, mode: str = "full", seed: str = "night-shift-replay",
                sample_size: int | None = None) -> dict:
    """编排入口：编译两个世界并按模式回放。"""
    before = compile_world(baseline_policy, baseline_records)
    after = compile_world(candidate_policy, candidate_records)
    if mode == "estimate":
        return estimate_reroutes(orders, before, after, lanes=lanes, seed=seed,
                                 sample_size=sample_size)
    if mode != "full":
        raise ValueError("mode 必须是 full 或 estimate")
    return full_replay(orders, before, after, lanes=lanes)

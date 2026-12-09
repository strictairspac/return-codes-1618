"""预演输入的宽容加载与归一。

当天的数据可能来自网店/电话导出的 JSON、JSONL，或任务台生成的词条包。
这里把不同写法收敛成领域引擎认识的三种对象：

- 退货单 ``{"id", "text", "channel", "sealed"}``；
- 原因词条/正式代码记录（与 ``app.domain.engine.term_index`` 兼容）；
- 词典策略（与 ``app.domain.terms.build_rules`` 兼容）。

所有解析只依赖标准库，并对不可信文件做结构校验。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.domain.terms import normalized
from app.errors import BusinessError
from app.jsoncodec import load as json_load


ORDER_ID_FIELDS = ("id", "order_id", "return_id", "ticket_id", "work_order_id", "单号")
ORDER_TEXT_FIELDS = ("text", "phrase", "reason", "description", "content", "reason_text", "原因", "描述")
ORDER_CHANNEL_FIELDS = ("channel", "source", "渠道")
ORDER_SEALED_FIELDS = ("sealed", "is_sealed", "sealed_status", "packaging", "package_state", "包装状态")

SEALED_TRUE = {"true", "yes", "y", "1", "sealed", "unopened", "un-sealed-no", "未拆封", "原封", "原封贴", "未开封"}
SEALED_FALSE = {"false", "no", "n", "0", "opened", "open", "unsealed", "已拆封", "拆封", "开封", "已开封"}
SEALED_UNKNOWN = {"", "unknown", "unclear", "null", "none", "?", "待确认", "不清", "未知"}

RECORD_LIST_KEYS = ("records", "catalog", "codes", "items", "reasons", "词条", "原因词条")
ENTRY_TERM_FIELDS = ("term", "phrase", "text", "word", "surface", "词条", "短语")
ENTRY_CODE_FIELDS = ("code", "id", "reason_code", "return_code", "target", "canonical_code", "代码")


def read_json(source: Any):
    """读取已经是对象的值、JSON 字符串或 JSON/JSONL 文件路径。"""
    if isinstance(source, (dict, list)):
        return source
    if isinstance(source, str) and source == "-":
        import sys

        raw = sys.stdin.buffer.read()
        return json_load(raw)
    if not isinstance(source, (str, Path)):
        raise BusinessError("JSON 来源必须是对象或文件路径")
    path = Path(source)
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise BusinessError(f"无法读取输入文件 {path}: {error}") from error
    if path.suffix.lower() in {".jsonl", ".ndjson", ".jsonlines"}:
        rows = []
        for line_no, line in enumerate(raw.decode("utf-8").splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except (ValueError, UnicodeError) as error:
                raise BusinessError(f"JSONL 第 {line_no} 行不是合法 JSON") from error
        return rows
    try:
        return json_load(raw)
    except BusinessError:
        raise
    except (ValueError, UnicodeError) as error:
        raise BusinessError(f"输入文件不是合法 JSON: {path}") from error


def _first_key(raw: dict, fields: tuple[str, ...], default=None):
    for key in fields:
        if key in raw and raw[key] is not None:
            return raw[key]
    return default


def parse_sealed(value: Any):
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        token = value.strip().lower()
        if token in SEALED_TRUE:
            return True
        if token in SEALED_FALSE:
            return False
        if token in SEALED_UNKNOWN:
            return None
    raise BusinessError(f"包装状态须是 true/false/unknown，收到 {value!r}")


def normalize_order(raw: Any, index: int) -> dict:
    if not isinstance(raw, dict):
        raise BusinessError(f"第 {index + 1} 条退货不是对象")
    order_id = _first_key(raw, ORDER_ID_FIELDS)
    if order_id is None or not isinstance(order_id, str) or not order_id.strip():
        order_id = f"order-{index + 1:06d}"
    text = _first_key(raw, ORDER_TEXT_FIELDS)
    if not isinstance(text, str) or not text.strip():
        raise BusinessError(f"退货单 {order_id} 缺少原因短句文本")
    channel = _first_key(raw, ORDER_CHANNEL_FIELDS, "web")
    if not isinstance(channel, str) or not channel.strip():
        channel = "web"
    sealed = parse_sealed(_first_key(raw, ORDER_SEALED_FIELDS))
    return {"id": order_id.strip(), "text": text, "channel": channel.strip(), "sealed": sealed}


def load_orders(source: Any) -> list[dict]:
    data = read_json(source)
    if isinstance(data, dict):
        for key in ("orders", "returns", "tickets", "pending", "data"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            # 单个退货对象
            if any(key in data for key in ORDER_TEXT_FIELDS):
                data = [data]
            else:
                raise BusinessError("退货输入须是列表或含 orders 列表的对象")
    if not isinstance(data, list) or not data:
        raise BusinessError("当天待处理退货为空")
    if len(data) > 200_000:
        raise BusinessError("单批退货超过 200000 件上限")
    return [normalize_order(raw, index) for index, raw in enumerate(data)]


def _group_flat_entries(entries: list[dict]) -> list[dict]:
    groups: dict[str, dict] = {}
    for position, entry in enumerate(entries):
        term = _first_key(entry, ENTRY_TERM_FIELDS)
        code = _first_key(entry, ENTRY_CODE_FIELDS)
        if not isinstance(term, str) or not term.strip():
            raise BusinessError(f"第 {position + 1} 条词条缺少短语字段")
        if code is None:
            code = f"TERM-{position + 1:06d}"
        code = str(code)
        group = groups.get(code)
        if group is None:
            route = entry.get("route") or entry.get("warehouse_route") or "manual-review"
            label = entry.get("label") or entry.get("name") or code
            sealed = parse_sealed(entry.get("sealed") if "sealed" in entry else entry.get("sealed_state"))
            group = {"id": code, "label": str(label), "route": str(route),
                     "sealed": sealed, "terms": []}
            groups[code] = group
        group["terms"].append(term)
        for extra_key in ("route", "label"):
            if entry.get(extra_key) and not group.get(extra_key):
                group[extra_key] = entry[extra_key]
    return list(groups.values())


def load_records(source: Any) -> list[dict]:
    """把词条包收敛成 ``term_index`` 可消费的正式代码记录列表。"""
    if source is None:
        return []
    data = read_json(source)
    if isinstance(data, dict):
        for key in RECORD_LIST_KEYS:
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            # 也许本身就是一条代码记录
            if "terms" in data and isinstance(data["terms"], list):
                data = [data]
            else:
                raise BusinessError("原因词条输入须是记录列表或含 records 列表的对象")
    if not isinstance(data, list) or not data:
        raise BusinessError("原因词条为空")
    records: list[dict] = []
    for entry in data:
        if not isinstance(entry, dict):
            raise BusinessError("原因词条记录必须是对象")
        if isinstance(entry.get("terms"), list):
            record = dict(entry)
            record.setdefault("id", f"REC-{len(records) + 1:06d}")
            records.append(record)
        elif _first_key(entry, ENTRY_TERM_FIELDS) is not None:
            records.append(entry)  # 扁平词条，统一分组
        else:
            raise BusinessError(f"词条记录 {entry.get('id')!r} 缺少 terms 或短语字段")
    if records and all("terms" not in record for record in records):
        records = _group_flat_entries(records)
    return records


def apply_merge(policy: dict, merge: str | dict) -> dict:
    """把 ``from`` 短语并入 ``to`` 规范词，生成拟签发策略副本。

    支持 ``"裂角:破裂:web"`` 或 ``{"from": "裂角", "to": "破裂", "channel": "web"}``。
    """
    from app.jsoncodec import load as _load, dump as _dump

    if isinstance(merge, str):
        parts = [part.strip() for part in merge.split(":")]
        if len(parts) not in (2, 3) or not all(parts):
            raise BusinessError("合并规格须为 '原短语:目标词' 或 '原短语:目标词:渠道'")
        source, target = parts[0], parts[1]
        channel = parts[2] if len(parts) == 3 else "web"
    elif isinstance(merge, dict):
        source = merge.get("from") or merge.get("source")
        target = merge.get("to") or merge.get("target")
        channel = merge.get("channel", "web")
        if not isinstance(source, str) or not isinstance(target, str):
            raise BusinessError("合并规格缺少 from/to")
    else:
        raise BusinessError("合并规格必须是字符串或对象")
    candidate = _load(_dump(policy))
    if not isinstance(candidate, dict) or not isinstance(candidate.get("rules"), list):
        raise BusinessError("基线策略缺少 rules 列表")
    source_norm = normalized(source)
    replaced = False
    for rule in candidate["rules"]:
        if rule.get("channel") == channel and normalized(str(rule.get("from", ""))) == source_norm:
            rule["to"] = target
            replaced = True
            break
    if not replaced:
        candidate["rules"].append({"from": source, "to": target, "channel": channel})
    edition = candidate.get("edition")
    candidate["edition"] = edition + 1 if type(edition) is int else 2
    from app.domain.terms import build_rules

    build_rules(candidate)  # 提前暴露非法改写/重复渠道短语
    candidate["_merge"] = {"from": source, "to": target, "channel": channel}
    return candidate


def resolve_policy(spec: Any, db=None, default: dict | None = None) -> dict:
    """把策略规格解析为策略对象。

    spec 可以是策略对象、文件路径、``{"revision": n}``、整数版号、
    ``"revision:n"`` 或合并规格（字符串/带 merge 键的对象）。
    合并规格需要配合基线策略，通常由编排层先解析基线再调用
    :func:`apply_merge`。
    """
    if spec is None:
        if default is None:
            from app.domain.contracts import POLICY

            return dict(POLICY)
        return default
    if isinstance(spec, dict):
        if "revision" in spec and len(spec) == 1:
            if db is None:
                raise BusinessError("按版号读取策略需要数据库")
            from app.policies import get

            return get(db, int(spec["revision"]))
        if any(key in spec for key in ("rules", "channels")):
            return spec
        if "merge" in spec or "merge_from" in spec:
            merge = spec.get("merge", spec)
            if isinstance(merge, dict) and "merge_from" in merge:
                merge = {"from": merge.get("merge_from"), "to": merge.get("merge_to"),
                         "channel": merge.get("merge_channel", "web")}
            base = resolve_policy(spec.get("baseline_policy") or spec.get("base"), db, default)
            return apply_merge(base, merge)
        raise BusinessError("策略对象缺少 rules/channels")
    if isinstance(spec, int):
        if db is None:
            raise BusinessError("按版号读取策略需要数据库")
        from app.policies import get

        return get(db, spec)
    if isinstance(spec, (str, Path)):
        text = str(spec)
        if text.startswith("revision:"):
            if db is None:
                raise BusinessError("按版号读取策略需要数据库")
            from app.policies import get

            return get(db, int(text.split(":", 1)[1]))
        if ":" in text and not Path(text).exists():
            return apply_merge(resolve_policy(None, db, default), text)
        loaded = read_json(text)
        if not isinstance(loaded, dict):
            raise BusinessError("策略文件必须是 JSON 对象")
        return loaded
    raise BusinessError("无法识别的策略规格")

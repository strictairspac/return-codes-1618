"""预演汇总的版本化存储与签发指针。

保证三条交接纪律：

1. 同一批输入（内容指纹相同）重跑只复用同一版汇总，不新增改道明细；
2. 每次新内容生成新的 ``draft`` 版本，不动当前签发指针；
3. 签发（激活）在一个事务内切换指针；签发失败事务回滚，上一版汇总继续有效；
   也可以显式把指针恢复到任一历史版本。
"""

from __future__ import annotations

import json
from typing import Any

from app.errors import Conflict, Missing
from app.jsoncodec import digest, dump, load
from app.releases import require_generation


def _fast_dump(value: Any) -> str:
    """存储用紧凑序列化：不排序键、不转义中文，显著降低两万改道单的落盘开销。"""
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _batch_id_for(request: dict) -> str:
    batch_id = request.get("batch_id") or request.get("batch_key")
    if isinstance(batch_id, str) and batch_id.strip():
        return batch_id.strip()[:120]
    return "batch-" + digest(request)[:16]


def content_fingerprint(result: dict) -> str:
    """只绑定影响汇总数字与改道单的内容，计时/车道数不参与。"""
    return digest({
        "mode": result.get("mode"),
        "total": result.get("total"),
        "rerouted_count": result.get("rerouted_count"),
        "estimated_rerouted": result.get("estimated_rerouted"),
        "sampled": result.get("sampled"),
        "seed": result.get("seed"),
        "rerouted": [[record["order_id"], record["change_type"],
                      record["before"]["key"], record["after"]["key"]]
                     for record in result.get("rerouted_orders", [])],
    })


def persist_summary(db, actor: str, request: dict, result: dict) -> dict:
    """幂等保存一次预演结果，返回 ``{batch_id, summary_id, version, reused}``。"""
    batch_id = _batch_id_for(request)
    fingerprint = digest(request)
    content_fp = content_fingerprint(result)
    request_view = dump({key: value for key, value in request.items()
                         if key not in {"orders", "terms", "records", "baseline_terms",
                                        "candidate_terms", "baseline_records",
                                        "candidate_records", "baseline_policy_obj",
                                        "candidate_policy_obj"}})
    db.execute(
        "INSERT INTO replay_batches(batch_id,fingerprint,request,created_by) "
        "VALUES (?,?,?,?) ON CONFLICT(batch_id) DO UPDATE SET "
        "fingerprint=excluded.fingerprint, request=excluded.request, "
        "updated_at=CURRENT_TIMESTAMP",
        (batch_id, fingerprint, request_view, actor),
    )
    db.execute("UPDATE replay_batches SET run_count=run_count+1 WHERE batch_id=?", (batch_id,))

    existing = db.execute(
        "SELECT summary_id, version FROM replay_summaries "
        "WHERE batch_id=? AND content_fingerprint=? ORDER BY summary_id DESC LIMIT 1",
        (batch_id, content_fp),
    ).fetchone()
    if existing is not None:
        return {"batch_id": batch_id, "summary_id": existing["summary_id"],
                "version": existing["version"], "reused": True}

    version = db.execute(
        "SELECT COALESCE(MAX(version), 0) + 1 AS next FROM replay_summaries WHERE batch_id=?",
        (batch_id,),
    ).fetchone()["next"]
    cursor = db.execute(
        "INSERT INTO replay_summaries(batch_id,version,content_fingerprint,mode,status,total,"
        "rerouted,estimated_rerouted,sampled,lanes,elapsed_ms,summary,created_by) "
        "VALUES (?,?,?,?, 'draft', ?,?,?,?,?,?,?,?)",
        (batch_id, version, content_fp, result.get("mode", "full"),
         result.get("total", 0), result.get("rerouted_count", 0),
         result.get("estimated_rerouted"), result.get("sampled"),
         result.get("lanes", 24), result.get("elapsed_ms", 0), _fast_dump(result), actor),
    )
    summary_id = cursor.lastrowid
    db.executemany(
        "INSERT INTO replay_reroutes(summary_id,ordinal,order_id,channel,change_type,"
        "before_key,after_key,before_destination,after_destination,detail) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        [(summary_id, record.get("ordinal", index), record["order_id"],
          record.get("channel", "web"), record["change_type"],
          record["before"]["key"], record["after"]["key"],
          record["before_destination"], record["after_destination"], _fast_dump(record))
         for index, record in enumerate(result.get("rerouted_orders", []))],
    )
    return {"batch_id": batch_id, "summary_id": summary_id, "version": version, "reused": False}


def _row_to_summary(row) -> dict:
    result = load(row["summary"])
    return {
        **result,
        "batch_id": row["batch_id"],
        "summary_id": row["summary_id"],
        "version": row["version"],
        "content_fingerprint": row["content_fingerprint"],
        "status": row["status"],
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "signed_at": row["signed_at"] if "signed_at" in row.keys() else None,
    }


def get_summary(db, batch_id: str, summary_id: int | None = None) -> dict:
    if summary_id is not None:
        row = db.execute(
            "SELECT s.*, a.signed_at, a.release_generation AS active_release_generation "
            "FROM replay_summaries s LEFT JOIN replay_active a ON a.summary_id=s.summary_id "
            "WHERE s.summary_id=? AND s.batch_id=?", (summary_id, batch_id)).fetchone()
        if row is None:
            raise Missing("预演汇总版本不存在")
        return _row_to_summary(row)
    row = db.execute(
        "SELECT s.*, a.signed_at, a.release_generation AS active_release_generation "
        "FROM replay_summaries s LEFT JOIN replay_active a ON a.summary_id=s.summary_id "
        "WHERE s.batch_id=? ORDER BY s.version DESC LIMIT 1", (batch_id,)).fetchone()
    if row is None:
        raise Missing("该批次还没有预演汇总")
    return _row_to_summary(row)


def get_active_summary(db, batch_id: str) -> dict:
    """返回当前签发指针指向的汇总；从未签发时回退最新草稿。"""
    row = db.execute(
        "SELECT s.*, a.signed_at, a.release_generation AS active_release_generation "
        "FROM replay_active a JOIN replay_summaries s ON s.summary_id=a.summary_id "
        "WHERE a.batch_id=?", (batch_id,)).fetchone()
    if row is not None:
        return _row_to_summary(row)
    return get_summary(db, batch_id)


def list_summaries(db, batch_id: str | None = None, limit: int = 100) -> list[dict]:
    limit = max(1, min(int(limit), 500))
    if batch_id:
        rows = db.execute(
            "SELECT s.*, a.signed_at FROM replay_summaries s "
            "LEFT JOIN replay_active a ON a.batch_id=s.batch_id AND a.summary_id=s.summary_id "
            "WHERE s.batch_id=? ORDER BY s.version DESC LIMIT ?", (batch_id, limit)).fetchall()
    else:
        rows = db.execute(
            "SELECT s.*, a.signed_at FROM replay_summaries s "
            "LEFT JOIN replay_active a ON a.batch_id=s.batch_id AND a.summary_id=s.summary_id "
            "ORDER BY s.summary_id DESC LIMIT ?", (limit,)).fetchall()
    return [{
        "batch_id": row["batch_id"], "summary_id": row["summary_id"], "version": row["version"],
        "mode": row["mode"], "status": row["status"], "total": row["total"],
        "rerouted_count": row["rerouted"], "estimated_rerouted": row["estimated_rerouted"],
        "sampled": row["sampled"], "created_by": row["created_by"], "created_at": row["created_at"],
        "signed_at": row["signed_at"],
    } for row in rows]


def sign_summary(db, actor: str, batch_id: str, summary_id: int | None = None,
                 expected_generation: int | None = None) -> dict:
    """把指定（默认最新）汇总版本签发为当前版本。

    ``expected_generation`` 与线上发布代次做 CAS；不一致即抛 Conflict，
    调用方事务回滚，旧签发指针保持不变。
    """
    batch = db.execute("SELECT batch_id FROM replay_batches WHERE batch_id=?", (batch_id,)).fetchone()
    if batch is None:
        raise Missing("预演批次不存在，请先运行全量预演")
    if expected_generation is not None:
        require_generation(db, expected_generation)  # 不一致抛 Conflict
    target = get_summary(db, batch_id, summary_id)
    # 切换指针与状态在同一事务内完成；任何异常都会整体回滚。
    previous = db.execute("SELECT summary_id FROM replay_active WHERE batch_id=?", (batch_id,)).fetchone()
    db.execute(
        "INSERT INTO replay_active(batch_id,summary_id,signed_by,release_generation) "
        "VALUES (?,?,?,?) ON CONFLICT(batch_id) DO UPDATE SET "
        "summary_id=excluded.summary_id, signed_by=excluded.signed_by, "
        "release_generation=excluded.release_generation, signed_at=CURRENT_TIMESTAMP",
        (batch_id, target["summary_id"], actor, expected_generation),
    )
    db.execute("UPDATE replay_summaries SET status='signed' WHERE summary_id=?",
               (target["summary_id"],))
    if previous is not None and previous["summary_id"] != target["summary_id"]:
        db.execute("UPDATE replay_summaries SET status='superseded' WHERE summary_id=?",
                   (previous["summary_id"],))
    return {**target, "status": "signed", "signed_by": actor, "active": True,
            "previous_summary_id": previous["summary_id"] if previous else None}


def restore_summary(db, actor: str, batch_id: str, summary_id: int) -> dict:
    """显式把签发指针恢复到历史汇总版本（回滚上一版汇总）。"""
    target = get_summary(db, batch_id, summary_id)
    previous = db.execute("SELECT summary_id FROM replay_active WHERE batch_id=?", (batch_id,)).fetchone()
    db.execute(
        "INSERT INTO replay_active(batch_id,summary_id,signed_by,release_generation) "
        "VALUES (?,?,?,NULL) ON CONFLICT(batch_id) DO UPDATE SET "
        "summary_id=excluded.summary_id, signed_by=excluded.signed_by, "
        "release_generation=NULL, signed_at=CURRENT_TIMESTAMP",
        (batch_id, summary_id, actor),
    )
    db.execute("UPDATE replay_summaries SET status='signed' WHERE summary_id=?", (summary_id,))
    if previous is not None and previous["summary_id"] != summary_id:
        db.execute("UPDATE replay_summaries SET status='superseded' WHERE summary_id=?",
                   (previous["summary_id"],))
    return {**target, "status": "signed", "restored_by": actor, "active": True,
            "previous_summary_id": previous["summary_id"] if previous else None}


def reroute_rows(db, summary_id: int) -> list[dict[str, Any]]:
    rows = db.execute(
        "SELECT detail FROM replay_reroutes WHERE summary_id=? ORDER BY ordinal", (summary_id,)).fetchall()
    return [load(row["detail"]) for row in rows]

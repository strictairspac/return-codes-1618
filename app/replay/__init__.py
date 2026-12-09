"""当天待处理退货的全量改道预演。

把一整天的退货单同时放在“现行词典”和“拟签发词典”两个世界里回放，
逐单比较仓库去向，产出总件数、改道件数和改道单前后去向。

模块划分：
- ``core``    与 ``app.domain.engine`` 同语义的预编译匹配器、全量回放与抽样估计；
- ``inputs``  退货单、原因词条和策略文件的宽容加载与归一；
- ``store``   汇总版本、改道明细、签发指针与幂等持久化；
- ``service`` 面向 ``CatalogService`` / CLI / HTTP 的编排。
"""

from app.replay.core import (
    ROUTE_LABELS,
    CompiledWorld,
    classify_order,
    compile_world,
    destination_of,
    estimate_reroutes,
    full_replay,
    run_replay,
)
from app.replay.inputs import (
    apply_merge,
    load_orders,
    load_records,
    normalize_order,
    resolve_policy,
)
from app.replay.store import (
    get_active_summary,
    get_summary,
    list_summaries,
    persist_summary,
    restore_summary,
    sign_summary,
)
from app.replay.service import ReplayService, prepare_request

__all__ = [
    "ROUTE_LABELS",
    "CompiledWorld",
    "classify_order",
    "compile_world",
    "destination_of",
    "estimate_reroutes",
    "full_replay",
    "run_replay",
    "apply_merge",
    "load_orders",
    "load_records",
    "normalize_order",
    "resolve_policy",
    "get_active_summary",
    "get_summary",
    "list_summaries",
    "persist_summary",
    "restore_summary",
    "sign_summary",
    "ReplayService",
    "prepare_request",
]

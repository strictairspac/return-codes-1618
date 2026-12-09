# 变更发布

导入采用按记录单调递增的序列号。同序列重放只允许内容完全相同。撤回使用 withdrawn=true。
把一页的 ceiling 和返回的 after 带到下一页，可以稳定遍历一次相同的草稿输入区间。

线上返回 generation、revision 和 snapshot，可复核实际使用的发布、策略和文档快照。
预览在同一事务上读取草稿输入和策略。发布可以比较 expected_high_water、expected_checksum 或 expected_preview_checksum。
同时指定 examples 和 require_match=true 时，发布要求每条业务样例命中预期首条结果。
发生写竞争时，先读当前发布，再由操作人决定是否重新提交。

回滚使用目标历史版本的成员范围，在里面使用现行记录和现行策略。已撤回的数据继续保持撤回。

可观察查询把命中结果挂到当时的 generation。回执只接受实际曝光的条目及同一身份，重复事件计一次。

如果导入草稿或回滚后的在线成员范围与输入不一致，业务操作返回版本冲突。发布员明确发布后，业务操作才会继续。

## 批次改道预演汇总

`app/replay`（CLI `replay`、HTTP `/v1/replay`）把当天全部待处理退货在基线与候选词典两个世界逐单回放，汇总落 `replay_summaries`/`replay_reroutes` 版本表。同内容重跑复用同一版本与明细（`reused=true`），同 `Idempotency-Key` 读回原响应。`replay-sign` 在事务内切换 `replay_active` 指针并可用 `expected_generation` 与线上代次做 CAS；签发失败事务回滚，上一版汇总继续生效，`replay-restore` 可显式回退历史版本。汇总签发与词典 `publish` 是两道独立关卡。字段与性能见 [replay.md](replay.md)。

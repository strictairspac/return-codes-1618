# 当天退货全量改道预演（裂角并入破裂）

晚班要把 web 渠道词条「裂角」的规范指向从「箱角碎」改为「破裂」后签发。
旧预演只回放 `外箱裂角` 一个短语：两个规范词都属于 `RT-BREAK / damage-inspection`，
仓库去向确实没变——但只看这一个短语会漏掉全量批次里其它短语在词典版本变化下的
去向迁移（此前发布后，带「不合适」且包装状态不清的退货从包装追问直接进了
`open-box-review` 拆封复核）。

`replay` 把当天**全部待处理退货**同时放进两个词典世界逐单回放：

- 基线世界：线上已发布代次的策略 + 快照词条（或请求里显式给出的基线文件）；
- 候选世界：拟签发策略（可用 `--merge 裂角:破裂:web` 直接构造）+ 候选词条。

每单收敛成一个仓库去向签名：`route:<route>`（正式代码的仓库路由）、
`clarify:packaging`（包装追问）、`clarify:tie`（等权歧义追问）、
`none:<reason>`（无命中转人工）。两个世界签名不同即计为一张**改道单**，
明细保留前后代码、路由、追问与中文去向。

## 一条命令跑完当晚批次

```sh
export CATALOG_DB=data/catalog.sqlite3
# 两万件退货（JSON 数组或 JSONL）、两万条原因词条（记录包或扁平词条）
python3 -m app --actor night-lead --role publisher replay \
  --orders /data/returns-2026-12-09.jsonl \
  --terms  /data/reason-terms-2026-12-09.json \
  --merge  裂角:破裂:web \
  --batch-id night-merge-liejiao-20261209 \
  --key    night-merge-liejiao-20261209 \
  --lanes  24 \
  --out    /data/summary-night-20261209.json
```

- `--terms` 是两个世界共用的现行词条全集；需要分别对比新旧词条包时用
  `--baseline-terms` 与 `--candidate-terms`，策略同理用
  `--baseline-policy/--candidate-policy`（支持 JSON 路径、`revision:N`、
  `revision:<n>`）或 `--baseline-revision/--candidate-revision`。
- 也可以把全部参数写进一个请求 JSON（字段名见
  [`examples/replay/replay-request.json`](../examples/replay/replay-request.json)），
  相对路径按请求文件所在目录解析：

```sh
python3 -m app --role publisher replay examples/replay/replay-request.json --key demo
```

兼容命令名：`replay-batch`、`batch-replay`；HTTP 路径
`POST /v1/replay`（别名 `/v1/replay-batch`、`/v1/batch-replay`）。

## 汇总字段

 stdout 与 `--out` 文件是同一份汇总 JSON（`--out` 为缩进可读版）：

| 字段 | 含义 |
|---|---|
| `total` | 当天待处理退货总件数 |
| `rerouted_count` | 改道件数（前后仓库去向签名不同；`mode=full` 为全量精确值） |
| `code_changed_count` | 首条正式代码变化的件数（路由可能相同，如裂角在 RT-BREAK 内换规范词） |
| `outcome_changed_count` | 领域结果身份变化的件数 |
| `rerouted_orders[]` | 改道单明细：`order_id/channel/text/sealed`、`change_type`、`before/after`（`code/route/question/pending_codes/destination`）、`before_destination/after_destination` |
| `by_change_type` / `by_destination_pair` | 改道类型与「前去向 → 后去向」计数 |
| `mode` / `sampled` / `estimated_rerouted` / `estimate_meta` | 估计模式的抽样与误差元数据 |
| `elapsed_ms` / `lanes` / `before_world` / `after_world` | 计算耗时、路数与两个世界的版号/词条规模/指纹 |
| `batch_id` / `summary_id` / `version` / `reused` / `stored` | 版本化汇总与幂等复用标记 |

## 估计与 5% 误差

`--mode estimate` 用按 `(渠道, 包装状态)` 分层的确定性无放回抽样
（种子由 `--seed` 或请求 `seed` 决定，同批重跑数字一致），输出
`estimated_rerouted` 与 `rerouted_count`（估计取整）。默认自适应：
从 1200 件起步，用分层扩展估计与不放回标准误判断精度，
要求 95% 相对半宽 ≤ 3.5% 且样本改道 ≥ 100，否则加倍扩样；
稀有改道导致精度不足时直接扩到全量——此时估计就是精确回放，
从机制上保证与全量回放的相对误差不超过 5%。
`--sample-size N` 可做固定样本对照实验。

在 20,000 件退货 / 20,098 个词条表面的合成当晚数据上（含 1,997 张
 planted 改道单），8 个不同种子的自适应估计最大相对误差为 0.6%。

## 性能与内存（本机实测，Python 3.11.2，标准库）

| 场景 | 墙钟 | 峰值 RSS |
|---|---|---|
| 2 万单 × 2 万词条，纯裂角合并（0 改道），24 路 | 0.49 s | 103 MiB |
| 同上但含 1,997 张改道单与完整明细 | 0.56–0.58 s | 108 MiB |
| 估计模式（自适应抽到 19,200 件） | 0.63 s | 107 MiB |
| 极端：20,000 张全部改道、21 MB 汇总落盘并写 `--out` | 1.09 s | 212 MiB |

要求的单次 ≤ 1.2 s、峰值 ≤ 310 MiB 在上述场景均满足。核心匹配器是
一次构建的 Trie，复刻 `app.domain.terms.extract` 的「长度优先、左起最长、
非重叠」语义；与原正则引擎的差分测试见
`tests/test_batch_replay.py::MatcherEquivalenceTests`。24 路为
`ThreadPoolExecutor` 分块并行，匹配结构只读、线程安全；数据只加载一份，
不按路复制。

## 版本汇总、签发失败恢复与重跑不重复

- 每次预演按内容指纹生成 `replay_summaries` 新版本（`draft`），
  改道单写入 `replay_reroutes`；**不移动**签发指针。
- 同一批输入（含模式/种子/改道明细的内容指纹）重跑只复用同一
  `summary_id/version`（`reused=true`），不新增改道行；同一 `--key`
  同账号同内容由幂等回执表直接读回原响应，换内容同键返回 409。
- 签发汇总：

```sh
echo '{"batch_id":"night-merge-liejiao-20261209","summary_id":2,"expected_generation":7}' \
  > /tmp/sign.json
python3 -m app --role publisher replay-sign /tmp/sign.json
```

  `expected_generation` 与线上发布代次做 CAS；不匹配（或后续事务异常）
  时整个签发事务回滚，`replay_active` 仍指向上一版汇总。查询当前生效版：

```sh
python3 -m app --role publisher replay-summary night-merge-liejiao-20261209
python3 -m app --role publisher replay-summaries --batch-id night-merge-liejiao-20261209
```

  需要显式回退到历史版本时用 `replay-restore`（请求体含 `batch_id` 与
  `summary_id`）。汇总签发与词典正式签发（`publish` 候选策略 revision）
  是两道独立关卡；`publish` 的 CAS/校验失败同样不会改动已生效的汇总。

## HTTP

| 方法 | 路径 | 角色 | 说明 |
|---|---|---|---|
| POST | `/v1/replay` | editor+ | 同 CLI 请求体；内联大批量时请求体上限放宽到 64 MiB；`Idempotency-Key` 同既有约定 |
| GET | `/v1/replay/summaries?batch_id=&limit=` | editor+ | 汇总版本列表 |
| GET | `/v1/replay/summary?batch_id=&latest=0` | editor+ | 当前签发版（无签发指针时回退最新草稿）；`latest=1` 取最新草稿 |
| POST | `/v1/replay/sign` | publisher | 激活汇总版本，支持 `expected_generation` CAS |
| POST | `/v1/replay/restore` | publisher | 恢复指定历史汇总版本 |

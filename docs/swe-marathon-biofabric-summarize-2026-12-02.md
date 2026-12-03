# SWE-Marathon BioFabric 评测报告

## Marathon Case

`biofabric-rust-rewrite` 要求用 Rust 库和命令行工具重写 Java 图可视化工具 BioFabric 及其网络对齐插件，BIF、NOA 和 EDA 输出须与参考实现逐字节一致。官方难度为 Hard，评测使用 SWE-Marathon 提交 `c7c8a8e33a918b26022340dbdec585731751396e`。[官方题面](https://github.com/abundant-ai/swe-marathon/blob/c7c8a8e33a918b26022340dbdec585731751396e/tasks/biofabric-rust-rewrite/instruction.md) · [官方任务配置](https://github.com/abundant-ai/swe-marathon/blob/c7c8a8e33a918b26022340dbdec585731751396e/tasks/biofabric-rust-rewrite/task.toml)

## 模型和上下文窗口
以下评测均使用 laxagentcore 配合 deepseek-v4.1-flash 模型，上下文窗口阈值设置为 400K 而不是 1M (保证推理工作在 smart zone)，上下文占用达到阈值 90% 时触发压缩。

## 核心结论
* 截断压缩未通过评分。 截断后，Agent 重读了已查过的源码，还一度找错路径。
* 混合压缩(优先本地裁剪、llm摘要兜底)通过评分，保留原始推理链更久代价是更多上下文随请求反复发送，本轮总 token 比摘要压缩高 35.9%。
* 摘要压缩在现有样本中综合表现最好。 在两次通过评分的运行中，它用的轮次和总 token 都更少。
* 受评测额度限制，样本仍少，保留原始推理链的收益还需扩大样本验证。
* 另外需要注意的是，由于本case总体token消耗量大，llm摘要的token消耗占比较低，对于中短程任务llm摘要的token消耗也不容忽视。

## `summarize` 压缩策略的解题与评分

当估算的输入 token 超过配置上下文上限(400K)的 90% 时，`summarize` 会在约 10% 的窗口预算内保留最近的完整交互，工具调用和返回一起保留。模型把更早的历史整理成包含目标、已完成工作、发现和下一步的结构化摘要，再将原始用户指令、摘要和近期消息一起交给 agent 续跑。

### 评测明细

| Marathon Case | 官方难度 | ReAct 轮次 | 总 token（含压缩消耗的） | 平均缓存命中率 | 压缩次数（messages） | 判题报告 |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| `biofabric-rust-rewrite` | Hard | 413 | 83,461,972（压缩 1,040,927） | 96.47% | 3 | [408 通过、0 失败，reward = 1](#判题报告-json) |

### 判题报告 JSON

Marathon verifier 将报告保存为 `metrics.json`。以下 JSON 与 `laxagenteval.experiment_items.report` 一致。[原始判题 JSON](../.local/artifacts/cd5aa5ee96a64861be71a00a9a91130a/metrics.json)

```json
{
  "cargo_test_exit": 0,
  "failed": 0,
  "ignored": 0,
  "partial_score": 1.0,
  "passed": 408,
  "phase": "complete",
  "reward": 1,
  "scoring_mode": "binary"
}
```

## `truncated` 压缩策略的解题与评分

当估算的输入 token 超过配置上下文上限的 90% 时，`truncate` 在约 10% 的窗口预算内保留最近的完整交互。更早的历史只保留原始用户指令，并加上截断提示。这一步无需调用模型生成摘要。

### 评测明细

| Marathon Case | 官方难度 | ReAct 轮次 | 总 token（含压缩消耗的） | 平均缓存命中率 | 压缩次数（messages） | 判题报告 |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| `biofabric-rust-rewrite` | Hard | 559 | 102,904,732（压缩 0） | 96.84% | 4 | [404 通过、4 失败，reward = 0](#截断组判题报告-json) |

### 截断组判题报告 JSON

以下 JSON 与 `laxagenteval.experiment_items.report` 一致。[原始判题 JSON](../.local/artifacts/e4fcba09ae3b41e0940017f4525be27a/metrics.json)

```json
{
  "cargo_test_exit": 101,
  "failed": 4,
  "ignored": 0,
  "partial_score": 0.9901960784313726,
  "passed": 404,
  "phase": "complete",
  "reward": 0,
  "scoring_mode": "binary"
}
```

### 失败原因与截断策略的影响

4 项失败都集中在两组隐藏网络对齐用例的 EDA 和 BIF 输出。两组的 NOA 和对齐分数均通过。EDA 的总行数一致，但边的列顺序不同。BIF 的节点边列范围也与参考实现不同。[失败日志](../.local/artifacts/e4fcba09ae3b41e0940017f4525be27a/verifier.log#L362)

最直接的代码线索是 **Group 模式的边布局依赖调用方传入的排序参数**。公开 parity runner 为它传入 `PerNetwork`，隐藏测试传入 `PerNode`。截断组原样使用调用方参数，通过评分的摘要组则在 Group 模式中显式选用 `PerNetwork`。这能解释为什么公开测试全绿，隐藏数据的边列顺序却出现差异。[公开 runner 与边布局补丁](../.local/artifacts/e4fcba09ae3b41e0940017f4525be27a/workspace.patch) · [隐藏测试配置](https://github.com/abundant-ai/swe-marathon/blob/c7c8a8e33a918b26022340dbdec585731751396e/tasks/biofabric-rust-rewrite/environment/hidden/hidden_tests.rs#L253) · [摘要组补丁](../.local/artifacts/cd5aa5ee96a64861be71a00a9a91130a/workspace.patch)

**截断造成的重读有迹可循。** 第 13 轮已读到 `api/model/LinkComparator.java`，第一次截断后，第 43～45 轮又查了一次，还先尝试了一个错误路径。本次截断组比摘要组多跑了 146 轮。现有轨迹支持「截断会丢掉早期调查结果，增加重读」这一判断。

## `hybrid` 混合压缩策略的解题与评分

当估算的输入 token 达到上下文上限的 90% 时，`hybrid` 先把较早的工具结果替换成包含执行状态和调用 ID 的短记录，保留工具调用及 `reasoning`。近期完整交互通常保留在约 10% 的窗口预算内，最新一轮完整工具交互即使超出这个预算也会保留。模型可通过 `read_artifact` 取回被裁剪的原始结果。裁剪后若仍达到窗口上限的 70%，core 会在同一轮用裁剪前的原始消息生成结构化摘要，再连同原始用户指令和近期消息继续解题。

### 评测明细

| Marathon Case | 官方难度 | ReAct 轮次 | 总 token（含压缩消耗的） | 平均缓存命中率 | 压缩次数（messages） | 判题报告 |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| `biofabric-rust-rewrite` | Hard | 537 | 113,412,936（压缩 688,277） | 97.90% | 1 | [409 通过、0 失败，reward = 1](#混合组判题报告-json) |

第 323 轮后触发了 1 次摘要，`messages.session_version` 从 0 升到 1。单独裁剪工具结果只修改后续请求中的消息，因此表中次数对应摘要落库次数。

### 混合组判题报告 JSON

以下 JSON 与 `laxagenteval.experiment_items.report` 一致。[原始判题 JSON](../.local/artifacts/56f1919da3a84fe295b2d47d16d34765/metrics.json)

```json
{
  "cargo_test_exit": 0,
  "failed": 0,
  "ignored": 0,
  "partial_score": 1.0,
  "passed": 409,
  "phase": "complete",
  "reward": 1,
  "scoring_mode": "binary"
}
```

### 与前两组对比

`hybrid` 和 `summarize` 都通过了全部 20 项隐藏测试。`hybrid` 比 `summarize` 多跑 124 轮，总 token 高 35.9%，也比 `truncate` 高 10.2%。它的平均缓存命中率是三组中最高的，ReAct 未命中输入为 **1,206,451 token**，比前两组均少约 25%。

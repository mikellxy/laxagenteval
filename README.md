# laxagenteval

Agent 自动化评测平台

## 系统架构
![laxagenteval 架构](./assets/laxagenteval-architecture-homepage.png)

* **Eval API** 基于 Langfuse Dataset 管理评测用例，校验提示词、用例元数据和运行环境配置，提供批量实验的创建、启动和状态查询。
* **Eval Runner** 为解题和评分分别创建独立的 Docker 容器，调用 agent 解题并导出 Git patch，在评分容器中应用补丁、运行判题脚本，并向 Langfuse 上报轨迹和评分。

## 评测报告

- [SWE-bench Verified 50 题评测结果](./docs/swe-bench-verified-50-2026-11-26.md)
- [SWE-Marathon BioFabric 三种上下文压缩策略评测报告](./docs/swe-marathon-biofabric-summarize-2026-12-02.md)

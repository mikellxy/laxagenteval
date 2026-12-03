# SWE-bench Verified 50 题评测结果

本批次共 50 道题，全部取得有效的官方判题结果。**49/50 通过（98%）**。唯一未通过的是 `psf__requests-1724`。

- 实验：50道verified评测（`4d972277e49b4c5180056fabfe4fd601`），[Langfuse 实验记录](http://localhost:3000/project/cmwvworht0009p52pryias7wx/experiments/results?baseline=d18881ac9a254469b09fa71a0f498e82)。
- 执行时间：2026-11-26 13:14:47 至 2026-11-26 21:38:54（北京时间）。
- 数据集：`swe-bench/verified`，快照时间 `2026-11-26T05:13:41.452Z`，Verified 修订 `78f471bf655a3137b2e8a75af1501690ec009ec3`。
- 判题：SWE-bench harness `5.0.2`。通过情况取自 `swebench_resolved`，已逐题与官方判题报告核对。

## 按难度汇总

难度沿用录入时的映射，依据 Verified 标注的预计人工修复时间。

| 难度 | 预计人工修复时间 | 题数 | 通过 | 未通过 | 通过率 |
| --- | --- | ---: | ---: | ---: | ---: |
| Hard | 1 小时以上 | 20 | 20 | 0 | 100% |
| Medium | 15 分钟至 1 小时 | 20 | 20 | 0 | 100% |
| Easy | 少于 15 分钟 | 10 | 9 | 1 | 90% |

Hard 中有 19 题预计需 1–4 小时，`sphinx-doc__sphinx-7590` 预计超过 4 小时。

## 逐题明细

按本次实验顺序排列。ReAct 轮次直接取 laxagentcore 任务轨迹接口的 `react_rounds`，即已持久化的 assistant 消息数，包含最终回复。工具调用次数取 `tool_calls` 列表长度，对应已持久化且有工具名的 tool 消息，同一工具多次调用分别计数。两项均与接口返回的 JSONL 逐条核对。

用时按每题的评测开始和结束时间差四舍五入到秒，包含环境准备、Agent 执行和官方判题。

| # | SWE 标识 | 难度 | 判题结果 | ReAct 轮次 | 工具调用次数 | 用时（分:秒） |
| ---: | --- | --- | --- | ---: | ---: | --- |
| 1 | `sphinx-doc__sphinx-7590` | Hard | 通过 | 47 | 82 | 8:29 |
| 2 | `sympy__sympy-12489` | Hard | 通过 | 92 | 91 | 16:12 |
| 3 | `django__django-14007` | Hard | 通过 | 84 | 140 | 15:38 |
| 4 | `django__django-16631` | Hard | 通过 | 44 | 64 | 5:54 |
| 5 | `sympy__sympy-17630` | Hard | 通过 | 81 | 121 | 15:52 |
| 6 | `pydata__xarray-3993` | Hard | 通过 | 71 | 105 | 8:56 |
| 7 | `django__django-13212` | Hard | 通过 | 105 | 133 | 18:34 |
| 8 | `django__django-15503` | Hard | 通过 | 44 | 43 | 5:08 |
| 9 | `pytest-dev__pytest-6197` | Hard | 通过 | 54 | 74 | 10:27 |
| 10 | `django__django-13837` | Hard | 通过 | 35 | 45 | 6:44 |
| 11 | `sphinx-doc__sphinx-8548` | Hard | 通过 | 111 | 138 | 18:01 |
| 12 | `django__django-12708` | Hard | 通过 | 96 | 95 | 11:42 |
| 13 | `sympy__sympy-13852` | Hard | 通过 | 134 | 133 | 28:20 |
| 14 | `django__django-15957` | Hard | 通过 | 90 | 141 | 15:05 |
| 15 | `pytest-dev__pytest-5787` | Hard | 通过 | 107 | 136 | 23:33 |
| 16 | `django__django-13344` | Hard | 通过 | 62 | 94 | 15:59 |
| 17 | `astropy__astropy-13579` | Hard | 通过 | 69 | 68 | 13:06 |
| 18 | `django__django-15268` | Hard | 通过 | 58 | 72 | 8:46 |
| 19 | `pylint-dev__pylint-4551` | Hard | 通过 | 54 | 59 | 6:56 |
| 20 | `astropy__astropy-14369` | Hard | 通过 | 60 | 81 | 9:02 |
| 21 | `matplotlib__matplotlib-20488` | Medium | 通过 | 45 | 63 | 9:37 |
| 22 | `scikit-learn__scikit-learn-12682` | Medium | 通过 | 65 | 78 | 9:21 |
| 23 | `django__django-7530` | Medium | 通过 | 47 | 46 | 4:38 |
| 24 | `sphinx-doc__sphinx-10673` | Medium | 通过 | 131 | 160 | 20:35 |
| 25 | `pytest-dev__pytest-7490` | Medium | 通过 | 75 | 92 | 8:46 |
| 26 | `django__django-13158` | Medium | 通过 | 72 | 101 | 8:59 |
| 27 | `django__django-16612` | Medium | 通过 | 24 | 29 | 2:46 |
| 28 | `django__django-12050` | Medium | 通过 | 45 | 66 | 5:20 |
| 29 | `sympy__sympy-22914` | Medium | 通过 | 87 | 135 | 17:21 |
| 30 | `django__django-15563` | Medium | 通过 | 69 | 68 | 8:13 |
| 31 | `scikit-learn__scikit-learn-14053` | Medium | 通过 | 43 | 58 | 5:49 |
| 32 | `scikit-learn__scikit-learn-12973` | Medium | 通过 | 28 | 50 | 4:43 |
| 33 | `sphinx-doc__sphinx-10466` | Medium | 通过 | 29 | 47 | 2:42 |
| 34 | `sphinx-doc__sphinx-7985` | Medium | 通过 | 48 | 62 | 5:40 |
| 35 | `django__django-13590` | Medium | 通过 | 45 | 44 | 5:14 |
| 36 | `django__django-16877` | Medium | 通过 | 51 | 80 | 6:44 |
| 37 | `pytest-dev__pytest-5631` | Medium | 通过 | 58 | 57 | 6:34 |
| 38 | `sphinx-doc__sphinx-8035` | Medium | 通过 | 81 | 126 | 14:06 |
| 39 | `django__django-13121` | Medium | 通过 | 96 | 95 | 14:57 |
| 40 | `matplotlib__matplotlib-26466` | Medium | 通过 | 53 | 72 | 7:59 |
| 41 | `django__django-14580` | Easy | 通过 | 51 | 51 | 5:09 |
| 42 | `sphinx-doc__sphinx-9281` | Easy | 通过 | 44 | 45 | 3:42 |
| 43 | `django__django-16139` | Easy | 通过 | 58 | 64 | 6:55 |
| 44 | `django__django-15569` | Easy | 通过 | 35 | 34 | 4:22 |
| 45 | `django__django-11603` | Easy | 通过 | 45 | 63 | 10:09 |
| 46 | `sympy__sympy-13372` | Easy | 通过 | 74 | 73 | 11:30 |
| 47 | `sphinx-doc__sphinx-8621` | Easy | 通过 | 67 | 66 | 8:12 |
| 48 | `django__django-11066` | Easy | 通过 | 47 | 52 | 4:34 |
| 49 | `psf__requests-1724` | Easy | **未通过** | 41 | 48 | 9:52 |
| 50 | `pydata__xarray-4629` | Easy | 通过 | 47 | 84 | 7:16 |

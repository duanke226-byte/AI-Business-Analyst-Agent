# AI Business Analyst Agent 技术总览

复盘基线为本地附注标签 `v1.6.0`，提交 `3cb848de894f268409467cf8b6d0af120e00f69e`。源码和测试说明实现与回归覆盖，运行报告说明历史实测结果。本文没有重新执行模型评估。

## 业务背景

目标用户是广告媒介运营、业务分析和数据审计人员。日常问题包括核对跨 Sheet 的投放明细与媒体结案表，按三个媒体层级比较多个产品，以及解释某个月的金额或指标为何和人工报表不同。源表可能存在昵称冲突、Excel 日期格式不一致、合计口径不同以及缺失或空白数据。项目让用户用自然语言提出问题，在必要时确认实体、期间或分母，并能拿到实际 SQL、绑定参数及可下载报告。电商、库存和经营样本主要用于测量泛化和安全边界，封版仅额外验证了有限的退款率与库存对账契约。 [演示](DEMO_GUIDE.md) · [封版核验](docs/reviews/V1.6_SEAL_REVIEW.md)

## 技术演进

| 版本 | 主要变化 | 解决的问题 |
| --- | --- | --- |
| V1.0 | Streamlit、会话库、数据源管理、SQLite 多源查询和只读执行 | 上传文件并通过自然语言发起查询 |
| V1.1 | Schema 可行性、有限字段值样本、历史与当前 Schema 分离、截断持久化 | 处理实际字段值与多轮追问 |
| V1.2 | 查询列和图表规格持久化，Altair 表图与历史恢复 | 保存结果的可读形式 |
| V1.3 | 工作簿预检、选 Sheet、表头确认、分批导入和多表缓存 | XLSX／XLSB 多 Sheet 的性能和授权边界 |
| V1.4 | 字段语义、广告指标、审计、有限 Planner、报告及 WebView2；后续加入名字确认与多产品对齐 | 让投放分析可确认、复算和交付 |
| V1.5 | 结果状态分层、依赖跳过、同口径授权补查、报告 SQL 快照 | 缺证据时保留可用结果并追溯来源 |
| V1.6 | 冻结评估和分层评分，受限交接、派生输入范围校验、退款和库存契约 | 用真实失败证据决定发布边界 |

[项目阶段记录](PROJECT_CONTEXT.md)

## 最终架构与调用关系

```mermaid
flowchart TD
    UI["Streamlit / Windows WebView2"] --> ING["工作簿预检与导入"]
    ING --> DB["授权 SQLite 工作簿与表清单"]
    UI --> R["意图路由与会话范围"]
    R --> W["已识别的确定性任务与口径确认"]
    R --> N["通用 NL2SQL"]
    R --> P["有限 LLM Planner"]
    R --> A["手动审计"]
    P --> V["计划 Validator"]
    V --> E["Executor 与注册工具"]
    E -->|"符合条件且有剩余预算时交接"| N
    N --> G["业务范围校验、受限修复及参数化重建"]
    W --> Q["SQLite 只读查询与权限限制"]
    G --> Q
    A --> M["确定性指标与对账"]
    E --> M
    M --> Q
    Q --> DB
    Q --> H["结果、会话与执行证据"]
    E --> H
    H --> X["历史恢复、图表与 Word / Excel 快照"]
```

1. Windows 启动器连接本机 Streamlit。上传后读取工作簿元数据，再预览和确认被选中的表头及 Sheet。导入缓存及表清单进入数据源注册，授权关联到当前会话。 [启动器](start_agent.pyw) · [工作簿界面](src/workbook_ui.py) · [导入](src/workbook_importer.py) · [数据源](src/data_source_manager.py)
2. `app.py` 取得会话授权与历史。路由先识别查询、审计、结果展示和报告等意图。已有明确规则的投放、月份或经营契约走确定性任务，缺口径则暂存并等待确认。其余请求按实际意图进入通用 NL2SQL 或 Planner。 [主入口](app.py) · [意图](src/chat_intent.py) · [确认](src/query_confirmation.py)
3. 通用查询根据授权 Schema 生成 SQL，检查已确认范围并执行。Planner 生成工具计划，先通过校验，再在预算内调度或安全交接。执行产生的数值、图表和报告从实际结果及已保存证据得出。 [SQL 入口](src/agent.py) · [Planner 界面及交接](src/business_agent_ui.py) · [报告](src/analysis_report.py)

## Agent 组件

| 组件 | 实际职责及代码 |
| --- | --- |
| LLM | DeepSeek 生成 NL2SQL 提案、结构化计划和受限补查选择。普通聊天优先从结构化结果呈现关键事实。Planner 的可选模型步骤只给证据排序，展示内容由程序据此渲染。生产默认为 `deepseek-flash`，默认非思考、SDK 重试为 0。见 [agent.py](src/agent.py) 的 `_call_llm`、`_parse_plan_response`，[agent_planner.py](src/agent_planner.py) 的 `deepseek_request` 和 [agent_executor.py](src/agent_executor.py) 的 `_explain`。 |
| Router | `route_question` 给出初始意图，主入口再结合待确认项及确定性任务决定处理路径。开关只是一项输入，不能代表实际执行了 Planner。 [路由](src/chat_intent.py) · [主入口](app.py) |
| Workflow | 固定输入、确认和计算步骤。产品流程使用 `start_task → finish / save_resume`。月份跟进和两项封版契约各有规则。 [产品](src/product_workflow.py) · [月份](src/monthly_query.py) · [退款与库存](src/operational_scope.py) |
| Planner | `make_plan` 在授权 Schema、注册指标和工具能力内生成计划。计划可以明确要求澄清或声明不支持。 [Planner](src/agent_planner.py) |
| Executor | `start / resume / _run_steps` 调度已校验计划，记录工具状态、SQL、参数与证据。依赖不可用时跳过相关步骤。满足条件时只补查剩余步骤，避免重跑已完成步骤。 [Executor](src/agent_executor.py) · [补查](src/agent_replanning.py) |
| Tool | 注册了 `inspect_schema`、`resolve_fields`、`query_data`、`calculate_metric`、`compare_metric`、`audit_reported_metric`。`query_data` 仅计数，Planner 工具没有通用 SQL 或 Python 执行器。 [工具注册](src/tool_registry.py) |
| Validator | `validate_plan` 检查工具、参数、注册指标、来源和依赖。SQL 层另有只读检查、授权表和 SQLite Authorizer。派生指标须验证实际输入范围，必要时用限定的确定性 SQL 重建。 [计划](src/agent_planner.py) · [SQL](src/query_engine.py) · [范围](src/derived_scope.py) |
| Evaluator | 线上由指标引擎、审计、范围验证、结果状态及对账分担校验；没有独立在线裁判模型。离线 `score_trace` 用冻结评分协议和金标检查实际交付，保留自动判定、独立证据核验及未知状态。 [指标](src/metric_engine.py) · [审计](src/audit_engine.py) · [结果状态](src/result_status.py) · [离线评分](evaluation/business_v1/scorer.py) |

## State、Context、Memory 与数据

| 层 | 作用 |
| --- | --- |
| State | Streamlit 会话状态服务于 UI，持久任务状态、聊天结果、SQL、图表载荷和报告由 `chat_db` 保存。Planner 的 `AgentRunRecord` 保存计划、步骤、终态和预算。执行成功、无匹配记录、某指标不可用可以同时成立。 |
| Context | 每次调用构造当轮问题、当前授权 Schema、有限字段值提示和历史上下文。历史按角色与内容提供，已有 SQL 从保存证据恢复，历史内容不能扩大当前授权。 |
| Memory | 当前会话的结构化确认、业务配置及成功查询载荷可用于恢复口径、结果和图表。确认按会话、源表和版本校验。此处是 SQLite 持久化和规则复用。 |
| 数据源 | 原文件、导入缓存和会话库用途分离。工作簿缓存签名包含导入计划，表清单既用于追溯字段也用于读表授权。同一数据源可以关联多个会话，解除关联与删除源区分。 |

[状态与存储](src/chat_db.py) · [会话状态](src/ui_state.py) · [源版本与确认](src/query_confirmation.py) · [缓存签名](src/workbook_importer.py)

## 技术栈与取舍

Python 3.12 负责业务规则、工具和评估。Streamlit 及 AppTest 降低原型与集成验证门槛，Altair 提供图表。SQLite 文件式部署适合本地工作簿和会话数据，`ATTACH` 支持在授权范围内跨源查询。pandas 用于表格处理，openpyxl 与 python-calamine 分别支撑 XLSX 和 XLSB 读取。OpenAI SDK 接到 DeepSeek 的兼容接口，并通过本地环境配置模型。PyWebView 与系统 WebView2 共用既有工作台。pytest、临时 SQLite、替身及本地 Git 标签服务于回归、证据和版本控制。应用以 Python 模块和显式工具注册组织逻辑，降低复核调用链的成本。 [依赖](requirements.txt) · [启动说明](README.md)

## 安全、预算和反馈

- 授权来源取自当前会话关联与工作簿清单。使用 `mode=ro`、`query_only`、Authorizer 和单条只读 SQL 限制。确定性路径以参数绑定值，普通查询可以产生字面量 SQL，该语句仍走同一只读边界。本地方案没有企业身份认证和真正多租户隔离。 [查询引擎](src/query_engine.py)
- 公共查询表上限 1,000 行，来源和只读预算随实际路径检查。Planner 默认每次任务最多 3 次模型调用、8 次工具调用，计划提示上限 18,000 字符，输出上限 2,400 Token。评估额外使用统一出站账本，在 HTTP 发送前预留最大费用，重启仍保留计数。 [Planner 限制](src/agent_planner.py) · [计量](evaluation/business_v1/deepseek_benchmark_transport.py)
- 可证明的缺列、复合排序等错误才受限修正。业务歧义回到用户确认，保留部分结果或拒绝发布未经核实的数字。报告复用跑过的 SQL 和参数，历史、预览和导出无需重跑业务 SQL 或查询模型。 [修复](src/query_reliability.py) · [报告界面](src/report_ui.py) · [导出](src/report_exports.py)

## 交付与证据边界

| 证据 | 结果 | 可说明什么 |
| --- | --- | --- |
| 封版自动化 | 510 项通过，1 条既有 pandas 警告，compileall 和 Git 差异检查通过 | 代码契约与回归覆盖 |
| 原真实模型冻结评估 | 16 任务组、32 问法、64 臂；原自动判定 8 失败、56 未知；独立核验 5 完整、6 部分、2 合理拒答、23 失败、28 待复核 | 已确认完整占全部计划臂 5/64，约 7.81%，未知未计为成功 |
| 原真实评估成本 | 80 次 HTTP、118,830 Token、约 ¥0.320856（保守折算），平均 11.24 秒/臂 | 本批实际执行成本，未与账户账单逐笔对账 |
| 最后四槽 | 两组新合成业务的开关配对，支持范围内与独立 SQL 一致，未知截止或方向安全停止，0 模型请求 | 确定性业务能力验证 |
| 桌面验收 | 原快捷方式、64 组合本地只读基准、图表历史以及实际 Word 和 Excel 下载回读 | 本机工作流与快照交付证据 |

Phase 5 实际 26 臂触发 Planner，5 臂交接，未观察到注册工具执行或动态重规划。CO09、IN10 的 8 臂遗漏故障注入，无法据此验证恢复能力。Worker 应用层拒读探针通过，但同 Windows 身份使其属于非严格盲测。三品基准的 64 与扩范围后的 66 均能各自对账，产品范围不同。有证据的能力边界还包括任意退款截止日、未知库存方向、未注册指标、部分复杂 SQL 形状和依赖模型的开放语义理解。 [原冻结评估](docs/reviews/V1.6_PHASE_5_FINAL_EVALUATION.md) · [最终复验](docs/reviews/V1.6_SEAL_RETEST_RESULTS.md)

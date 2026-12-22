# AI Business Analyst Agent 中文说明

[![Version V1.6.0](https://img.shields.io/badge/version-v1.6.0-blue)](docs/EVALUATION.md)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![510 Offline Tests Passed](https://img.shields.io/badge/offline%20tests-510%20passed-brightgreen)](docs/EVALUATION.md)
[![GitHub Actions CI](https://github.com/duanke226-byte/AI-Business-Analyst-Agent/actions/workflows/offline-tests.yml/badge.svg?branch=main)](https://github.com/duanke226-byte/AI-Business-Analyst-Agent/actions/workflows/offline-tests.yml)
[![Streamlit](https://img.shields.io/badge/Streamlit-FF4B4B?logo=streamlit&logoColor=white)](https://streamlit.io/)
[![SQLite](https://img.shields.io/badge/SQLite-003B57?logo=sqlite&logoColor=white)](https://www.sqlite.org/)

本地优先的业务分析工作台，可导入 CSV、XLSX 和 XLSB，并对授权 SQLite 表进行只读查询。支持广告指标复算、投放结构、有限 Planner、历史图表及 Word／Excel 执行证据导出。

请从 [英文 README](README.md) 阅读架构、安装和启动方式，再按 [合成示例指南](DEMO_GUIDE.md) 验证 Golden CPM。手动审计不需要 API Key。

V1.6.0 源项目 510 项离线回归通过。Phase 5 真实模型对照与最后四槽确定性验证独立报告，保留未知、八臂故障注入遗漏和非严格盲测说明。 [评估口径](docs/EVALUATION.md) · [技术总结](PROJECT_MASTER_SUMMARY.md)

## 演示

以下为 Streamlit 实际运行截图，全部使用合成数据。Planner 使用离线脚本替身返回模型响应，业务确认、SQLite 查询和报告生成由应用实际执行。

### 多产品投放结构

按媒体类型、媒体、媒体点位对齐两款产品，逐行展示投放金额及占各产品自身总额的比例。

![两款合成产品的三级媒体金额及占比对比](docs/images/demo-media-comparison.png)

### Planner 确认与工具证据

Planner 补查前暂停，请用户确认两张授权表的归因范围一致。确认后可查看工具步骤和实际执行的 SQL。

![Planner 请求确认归因范围](docs/images/demo-planner-confirmation.png)

[工具步骤与实际 SQL](docs/images/demo-planner-evidence.png)

### 分析报告与图表

已保存的 ROI 报告展示计算公式、来源表、实际 SQL 及按序绑定的参数。独立的图表视图展示各市场合成投放金额及对应查询。

![各市场合成投放金额与实际 SQL](docs/images/demo-chart-sql.png)

[完整报告预览与 SQL 证据](docs/images/demo-report-evidence.png)

# AI Business Analyst Agent

[![Version V1.6.0](https://img.shields.io/badge/version-v1.6.0-blue)](docs/EVALUATION.md)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![510 Offline Tests Passed](https://img.shields.io/badge/offline%20tests-510%20passed-brightgreen)](docs/EVALUATION.md)
[![GitHub Actions CI](https://github.com/duanke226-byte/AI-Business-Analyst-Agent/actions/workflows/offline-tests.yml/badge.svg?branch=main)](https://github.com/duanke226-byte/AI-Business-Analyst-Agent/actions/workflows/offline-tests.yml)
[![Streamlit](https://img.shields.io/badge/Streamlit-FF4B4B?logo=streamlit&logoColor=white)](https://streamlit.io/)
[![SQLite](https://img.shields.io/badge/SQLite-003B57?logo=sqlite&logoColor=white)](https://www.sqlite.org/)

A local-first analysis workbench for advertising reconciliation and other bounded business queries. It turns CSV and Excel workbooks into authorized SQLite tables, checks business scope, and keeps the executed SQL and parameters available for review.

[中文说明](README.zh-CN.md) · [Synthetic demo](DEMO_GUIDE.md) · [Evaluation notes](docs/EVALUATION.md)

![Synthetic Golden.xlsx workbook preflight](docs/images/synthetic-workbook-preflight.png)

The screenshot shows only synthetic data. The legacy sidebar caption comes from the sealed app.

## Demo

These screenshots were captured from the running Streamlit app with synthetic data. The Planner demo uses scripted offline model responses. The app performs the confirmation, SQLite queries, and report generation.

### Multi-product media comparison

Spend and each product's share of its own total are shown side by side at the media type, outlet, and placement levels.

![Synthetic comparison of two products across three media levels](docs/images/demo-media-comparison.png)

### Planner confirmation and tool evidence

The Planner pauses to confirm attribution scope before using a second authorized table. The execution evidence shows tool steps and the SQL they ran.

![Planner asks the user to confirm attribution scope](docs/images/demo-planner-confirmation.png)

[Tool steps and executed SQL](docs/images/demo-planner-evidence.png)

### Analysis report and chart

The saved ROI report includes the formula, its source tables, executed SQL, and ordered parameters. The separate chart view plots synthetic spend by market and exposes its query.

![Synthetic spend chart with executed SQL](docs/images/demo-chart-sql.png)

[Full report preview and SQL evidence](docs/images/demo-report-evidence.png)

## What it does

- Imports CSV, XLSX, and XLSB. Excel users preview sheets, confirm headers, and select which tables to expose.
- Routes requests to a deterministic workflow, text-to-SQL, or a bounded tool planner. Ambiguous entities, dates, and metric definitions can trigger clarification.
- Reconciles advertising metrics and compares products across media levels. Supported refund and inventory calculations enforce explicit cohort and movement-direction contracts.
- Shows charts, history, query evidence, and Word/Excel exports from a saved analysis snapshot.

## Architecture

```mermaid
flowchart TD
    UI[Streamlit or Windows WebView2] --> I[Workbook preview and import]
    I --> D[(Authorized SQLite tables)]
    UI --> R[Router and session scope]
    R --> W[Deterministic workflows]
    R --> N[Text to SQL]
    R --> P[Planner and plan validator]
    P --> E[Bounded tool executor]
    N --> V[Scope verification and limited repair]
    W --> Q[Read-only query engine]
    E --> Q
    V --> Q
    Q --> D
    Q --> S[Stored results and SQL evidence]
    E --> S
    S --> O[Charts, history and exports]
```

A request is routed after conversation authorization and pending clarifications are checked. Known calculations run directly. Other questions may generate SQL or a tool plan. Both paths use read-only access and keep the evidence actually used by the answer.

**Stack** — Python 3.12, Streamlit, SQLite, pandas, openpyxl, python-calamine, Altair, OpenAI-compatible DeepSeek API, pytest, and optional PyWebView/WebView2 on Windows.

## Run locally

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m streamlit run app.py
```

On Linux or macOS, use `.venv/bin/python` in place of the Windows interpreter path. Open the local URL printed by Streamlit. On Windows with WebView2 Runtime, use `start_agent.bat` or run `.\.venv\Scripts\pythonw.exe .\start_agent.pyw`.

Manual reconciliation runs without an API key. For live model-backed queries, copy `.env.example` to `.env` and supply your own key. Only public synthetic data is needed for this demo.

## Synthetic business example

```powershell
.\.venv\Scripts\python.exe tests/golden_workbook.py Golden.xlsx
.\.venv\Scripts\python.exe scripts/run_offline_tests.py tests/test_demo_delivery.py -q
```

Import the generated workbook. Compare `Raw_Data` with `Summary` using CPM and the Total comparison row. Recalculated CPM is **16**, reported CPM is **15**, and the relative discrepancy is **6.25%**. The demo test exercises a cross-source chart on the synthetic channel targets. [Detailed walkthrough](DEMO_GUIDE.md)

## Evaluation

| Evidence | Result |
| --- | --- |
| V1.6.0 offline regression | 510 tests passed in the sealed source project |
| Original Phase 5 model evaluation | 64 arms. Automatic scoring marked 8 failures and 56 unknown. Independent review found 5 complete, 6 partial, 2 reasonable refusals, 23 failures, 28 pending |
| Final deterministic validation | Four new synthetic arms. Zero model calls. Supported results matched independent SQL and ambiguous cases stopped safely |

Run offline tests with `python scripts/run_offline_tests.py tests -q` using the activated environment. The offline wrapper disables dotenv loading and blocks non-loopback sockets. [Method and limitations](docs/EVALUATION.md)

## Limits

The local session boundary does not provide enterprise authentication or tenant isolation. Supported refund scopes are limited to the verified paid-order cohort or same-month definition. Inventory reconciliation requires a single item, a single warehouse, two snapshots and verifiable direction. Some valid complex SQL and planner tasks stop when scope or tool eligibility cannot be proved. Eight original evaluation arms omitted planned fault injection, and isolation was not strict blinding.

## Engineering notes

[Architecture and history](PROJECT_MASTER_SUMMARY.md) · [Problems and fixes](PROJECT_PROBLEMS_AND_SOLUTIONS.md) · [Interview guide](AGENT_INTERVIEW_GUIDE.md)

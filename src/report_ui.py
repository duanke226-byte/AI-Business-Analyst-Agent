"""Report preview and downloads from a stored snapshot."""
from functools import partial
import sqlite3

import streamlit as st

from src.analysis_report import METRIC_COLUMNS, has_report_evidence
from src.chat_db import create_analysis_report
from src.report_exports import (EVIDENCE_TITLE, display_value, execution_evidence_rows, export_excel,
                                export_word, report_metadata)


def render_report(run, report, *, key_prefix="report"):
    key = f"{key_prefix}.{run['run_id']}"
    if report is None:
        if not has_report_evidence(run) or not st.button("生成业务分析报告", key=key):
            return
        try:
            report = create_analysis_report(run["conversation_id"], run["run_id"])
        except ValueError as exc:
            st.error(str(exc))
            return
        except sqlite3.Error:
            st.error("报告暂时无法保存，请稍后重试。")
            return
        st.rerun()

    with st.expander("业务分析报告预览与下载"):
        for label, value in report_metadata(report):
            if value is not None:
                st.text(f"{label} · {display_value(value)}")
        for heading, paragraphs in report["sections"].items():
            st.markdown(f"**{heading}**")
            for paragraph in paragraphs or ["—"]:
                st.text(paragraph)
            if heading == "执行摘要":
                st.markdown("**核心指标**")
                rows = []
                for row in report["metrics"]:
                    cells = list(map(display_value, row))
                    if row[7] is not None:
                        cells[7] = f"{row[7]:.2%}"
                    rows.append(dict(zip(METRIC_COLUMNS, cells)))
                st.table(rows)

        st.markdown("**数据来源及计算依据**")
        for ref, details in report["provenance"]:
            st.text(ref)
            st.json(details, expanded=False)
        st.markdown(f"**{EVIDENCE_TITLE}**")
        previous_step = None
        for index, label, status, note, number, sql, params in execution_evidence_rows(report):
            if index != previous_step or index is None:
                st.text(f"{index} · {label} · {status}" if index is not None else label)
                if note:
                    st.caption(note)
                previous_step = index
            if sql is not None:
                st.caption(f"实际 SQL {number}")
                st.code(sql, language="sql")
                st.text(f"绑定参数（按顺序） · {params}")
        for label, extension, mime, exporter in (
            ("下载 Word 报告", "docx",
             "application/vnd.openxmlformats-officedocument.wordprocessingml.document", export_word),
            ("下载 Excel 报告", "xlsx",
             "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", export_excel),
        ):
            st.download_button(label, data=partial(exporter, report),
                               file_name=f"business-analysis-{run['run_id'][:8]}.{extension}",
                               mime=mime, key=f"{key}.{extension}", on_click="ignore")

"""Render saved reports as native Office files in memory."""
from io import BytesIO
from itertools import zip_longest
import json
import re
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from src.analysis_report import METRIC_COLUMNS
from src.result_status import REASON_LABELS


_INVALID_XML = re.compile(r"[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
EVIDENCE_TITLE = "实际执行证据"
_STEP_STATUS = {
    "COMPLETED": "已完成", "NEEDS_CONFIRMATION": "等待确认", "FAILED": "执行失败",
    "SKIPPED": "已跳过", "LIMIT_REACHED": "达到执行上限",
}


def display_value(value):
    if value is None:
        return "—"
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def report_metadata(report):
    return [
        ("分析问题", report["question"]), ("运行编号", report["run_id"]),
        ("生成时间（UTC）", report["created_at"]), ("确认范围编号", report["selected_audit_id"]),
        ("来源版本", report["source_revision"]),
    ]


def execution_evidence_rows(report):
    """Present exact SQL and ordered bindings from the immutable report payload."""
    steps = report.get("execution_evidence")
    if not steps:
        yield (None, "历史报告" if steps is None else "本次运行", None,
               "未保存步骤级 SQL 和绑定参数。", None, None, None)
        return
    for index, step in enumerate(steps, 1):
        label = f"{step['step_id']} · {step['tool']}"
        status = _STEP_STATUS.get(step["status"], step["status"])
        detail = step.get("detail")
        notes = [REASON_LABELS.get(detail, detail)] if detail else []
        if blockers := step.get("blocked_by"):
            notes.extend(f"{item['step_id']} · {REASON_LABELS.get(item['reason'], item['reason'])}" for item in blockers)
        queries = step.get("sql_queries")
        if queries is None:
            notes.append("该步骤未保存 SQL 和绑定参数。")
        elif not queries:
            notes.append("该步骤没有记录到已执行 SQL。")
        note = "。".join(notes)
        if not queries:
            yield (index, label, status, note, None, None, None)
        for number, query in enumerate(queries or (), 1):
            params = query.get("parameters")
            yield (index, label, status, note, number, query["sql"],
                   "绑定参数未保存。" if params is None else display_value(params))


def _cell_chunks(value):
    if value is None:
        return ()
    # Keep every character even when one SQL statement exceeds Excel's cell length.
    return (value[start:start + 16000] for start in range(0, len(value), 16000))


def _append(sheet, values):
    values = [_INVALID_XML.sub("", display_value(v)) if isinstance(v, (str, dict, list, tuple)) else v
              for v in values]
    sheet.append(values)
    for cell in sheet[sheet.max_row]:
        if isinstance(cell.value, str):
            cell.data_type = "s"  # Imported text must stay literal, including strings starting with '='.
        cell.alignment = Alignment(vertical="top", wrap_text=True)


def export_excel(report):
    book = Workbook()
    overview = book.active
    overview.title = "报告"
    _append(overview, ("章节", "内容"))
    for row in report_metadata(report):
        _append(overview, row)
    for heading, paragraphs in report["sections"].items():
        for paragraph in paragraphs or ["—"]:
            _append(overview, (heading, paragraph))

    metrics = book.create_sheet("核心指标")
    _append(metrics, METRIC_COLUMNS)
    for row in report["metrics"]:
        _append(metrics, row)
        metrics.cell(metrics.max_row, 8).number_format = "0.00%"

    provenance = book.create_sheet("数据来源及计算依据")
    _append(provenance, ("依据", "项目", "内容"))
    for ref, details in report["provenance"]:
        for label, value in details.items():
            _append(provenance, (ref, label, value))

    evidence = book.create_sheet(EVIDENCE_TITLE)
    _append(evidence, ("顺序", "步骤", "状态", "说明", "SQL 序号", "片段", "实际 SQL", "绑定参数（按顺序）"))
    for index, label, status, note, number, sql, params in execution_evidence_rows(report):
        if sql is None:
            _append(evidence, (index, label, status, note, None, None, None, None))
            continue
        parts = zip_longest(_cell_chunks(sql), _cell_chunks(params))
        for part, (sql_text, params_text) in enumerate(parts, 1):
            _append(evidence, (index, label, status, note, number, part, sql_text, params_text))

    for sheet, widths in ((overview, [26, 90]), (metrics, [22, 16, 44, 19, 16, 16, 16, 16, 24]),
                          (provenance, [24, 26, 90]), (evidence, [9, 28, 16, 42, 12, 9, 90, 38])):
        sheet.freeze_panes = "A2"
        for column, width in zip(sheet[1], widths):
            sheet.column_dimensions[column.column_letter].width = width
            column.fill = PatternFill(fill_type="solid", fgColor="173A52")
            column.font = Font(color="FFFFFF", bold=True)
    output = BytesIO()
    book.save(output)
    return output.getvalue()


_WORD = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
_OFFICE_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
_TYPES = "http://schemas.openxmlformats.org/package/2006/content-types"


def _paragraph(body, value, *, size=22, heading=False):
    paragraph = ET.SubElement(body, f"{{{_WORD}}}p")
    marks = ET.SubElement(paragraph, f"{{{_WORD}}}pPr")
    if heading:
        ET.SubElement(marks, f"{{{_WORD}}}keepNext")
    ET.SubElement(marks, f"{{{_WORD}}}spacing", {f"{{{_WORD}}}after": "100"})
    run = ET.SubElement(paragraph, f"{{{_WORD}}}r")
    props = ET.SubElement(run, f"{{{_WORD}}}rPr")
    if heading:
        ET.SubElement(props, f"{{{_WORD}}}b")
        ET.SubElement(props, f"{{{_WORD}}}color", {f"{{{_WORD}}}val": "173A52"})
    for dimension in ("sz", "szCs"):
        ET.SubElement(props, f"{{{_WORD}}}{dimension}", {f"{{{_WORD}}}val": str(size)})
    for index, line in enumerate(_INVALID_XML.sub("", value).splitlines() or [""]):
        if index:
            ET.SubElement(run, f"{{{_WORD}}}br")
        text = ET.SubElement(run, f"{{{_WORD}}}t", {"{http://www.w3.org/XML/1998/namespace}space": "preserve"})
        text.text = line


def export_word(report):
    document = ET.Element(f"{{{_WORD}}}document")
    body = ET.SubElement(document, f"{{{_WORD}}}body")
    _paragraph(body, "业务分析报告", size=38, heading=True)
    for label, value in report_metadata(report):
        _paragraph(body, f"{label} · {display_value(value)}")
    for heading, paragraphs in report["sections"].items():
        _paragraph(body, heading, size=28, heading=True)
        for paragraph in paragraphs or ["—"]:
            _paragraph(body, paragraph)
        if heading == "执行摘要":
            _paragraph(body, "核心指标", size=28, heading=True)
            for ref, metric, *values in report["metrics"]:
                _paragraph(body, f"{metric} · {ref}", size=24, heading=True)
                for label, value in zip(METRIC_COLUMNS[2:], values):
                    formatted = f"{value:.2%}" if label == "相对差" and value is not None else display_value(value)
                    _paragraph(body, f"{label} · {formatted}")
    _paragraph(body, "数据来源及计算依据", size=28, heading=True)
    for ref, details in report["provenance"]:
        _paragraph(body, ref, size=24, heading=True)
        for label, value in details.items():
            _paragraph(body, f"{label} · {display_value(value)}")
    _paragraph(body, EVIDENCE_TITLE, size=28, heading=True)
    previous_step = None
    for index, label, status, note, number, sql, params in execution_evidence_rows(report):
        if index != previous_step or index is None:
            title = f"{index} · {label} · {status}" if index is not None else label
            _paragraph(body, title, size=24, heading=True)
            if note:
                _paragraph(body, note)
            previous_step = index
        if sql is not None:
            _paragraph(body, f"实际 SQL {number} · {sql}")
            _paragraph(body, f"绑定参数（按顺序） · {params}")

    content = ET.Element(f"{{{_TYPES}}}Types")
    ET.SubElement(content, f"{{{_TYPES}}}Default", Extension="rels",
                  ContentType="application/vnd.openxmlformats-package.relationships+xml")
    ET.SubElement(content, f"{{{_TYPES}}}Default", Extension="xml", ContentType="application/xml")
    ET.SubElement(content, f"{{{_TYPES}}}Override", PartName="/word/document.xml",
                  ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml")
    relationships = ET.Element(f"{{{_REL}}}Relationships")
    ET.SubElement(relationships, f"{{{_REL}}}Relationship", Id="rId1",
                  Type=_OFFICE_REL + "officeDocument", Target="word/document.xml")
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        for name, xml in (("[Content_Types].xml", content), ("_rels/.rels", relationships),
                          ("word/document.xml", document)):
            archive.writestr(name, ET.tostring(xml, encoding="utf-8", xml_declaration=True))
    return output.getvalue()

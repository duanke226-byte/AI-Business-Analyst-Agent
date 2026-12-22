"""Local Streamlit workbook selection and confirmation."""
from pathlib import Path

import streamlit as st

from src.data_source_manager import register_workbook, stage_workbook_upload
from src.workbook_importer import SelectedSheet, WorkbookImportPlan, cache_signature, workbook_table_names
from src.workbook_parser import open_workbook


WARNINGS = {
    "poor_first_header": "候选表头较稀疏，请核对表头行。",
    "missing_formula_cache": "预览中有公式缺少已保存的结果。",
    "empty_cells_may_include_missing_formula_cache": "空值中可能包含缺少缓存结果的公式。",
    "mixed_types": "部分列含混合类型。",
    "possible_excel_serial": "日期相关列中含疑似 Excel 日期序列数值。",
}


def discard_draft():
    draft = st.session_state.pop("workbook_draft", None)
    if draft:
        draft["directory"].cleanup()


def _draft(upload, cid):
    token = (cid, upload.file_id)
    draft = st.session_state.get("workbook_draft")
    if draft and draft["token"] == token:
        return draft
    discard_draft()
    directory, path, digest = stage_workbook_upload(upload)
    try:
        with open_workbook(path) as reader:
            sheets = reader.list_sheets()
    except BaseException:
        directory.cleanup()
        raise
    draft = dict(token=token, directory=directory, path=path, digest=digest, sheets=sheets,
                 inspections={}, receipt=None)
    st.session_state.workbook_draft = draft
    return draft


def _inspect(draft, index, header, limit):
    key = (index, header, limit)
    cache = draft["inspections"]
    if key not in cache:
        with open_workbook(draft["path"]) as reader:
            result = reader.inspect_sheet(index, limit, header_row=header)
        # Keep the initial suggestion and the latest adjusted preview for each sheet.
        for old in list(cache):
            if old[0] == index and old != (index, 1, 20):
                del cache[old]
        cache[key] = result
    return cache[key]


def _size(rows, cols):
    return f"{rows if rows is not None else '未知'} × {cols if cols is not None else '未知'}"


def _show_receipt(name, result):
    hit = " · Cache Hit" if result.cache_hit else ""
    st.success(f"「{name}」已发布并关联当前会话{hit}")
    st.caption(f"{len(result.tables)} 张工作表 · {result.total_rows:,} 行 · "
               f"缓存 {result.cache_path.stat().st_size:,} 字节 · 耗时 {result.elapsed_seconds:.2f} 秒")
    st.table([{"工作表": t.original_name, "导入行数": t.rows_written, "列数": t.column_count,
               "提示": " ".join(WARNINGS.get(w, w) for w in t.warnings)} for t in result.tables])


def workbook_upload(upload, cid):
    try:
        draft = _draft(upload, cid)
        _selection(upload, cid, draft)
    except Exception:
        # Parser and SQLite exceptions can carry workbook contents or private paths.
        st.error("工作簿处理失败。请检查文件格式、工作表和表头后重试。")


def _selection(upload, cid, draft):
    sheets = draft["sheets"]
    prefix = f"wb_{cid}_{upload.file_id}"
    catalog = st.empty()
    choice = st.multiselect("选择要导入的工作表", [s.sheet_index for s in sheets if s.preview_available],
                            format_func=lambda i: sheets[i].original_name, key=prefix + "_selected")
    table_names = workbook_table_names([s.original_name for s in sheets])
    chosen = []
    details = {}
    for index in choice:
        sheet = sheets[index]
        with st.container(border=True):
            st.text(sheet.original_name)
            initial = _inspect(draft, index, 1, 20)
            details[index] = initial.metadata
            if initial.metadata.row_count == 0:
                st.warning("此工作表为空，请从选择中移除。")
                continue
            header = st.number_input("表头所在行（Excel 行号）", min_value=1, max_value=1048576,
                                     value=initial.metadata.header_row, step=1, key=f"{prefix}_{index}_header")
            limit = st.number_input("预览行数", min_value=1, max_value=100, value=20,
                                    key=f"{prefix}_{index}_limit")
            inspected = _inspect(draft, index, header or 1, limit)
            details[index] = inspected.metadata
            if inspected.preview:
                st.dataframe([dict(enumerate(row, 1)) for row in inspected.preview],
                             hide_index=True, alt="从候选表头开始的本地工作表预览")
            analysis = inspected.header
            if header is None:
                st.info("请选择表头行，然后确认导入。")
                continue
            if not any(c.original_name.strip() for c in analysis.columns):
                st.warning("该行没有有效列名，请选择其他表头行。")
                continue
            st.caption(f"表头第 {header} 行 · {analysis.column_count} 列 · "
                       f"空列名 {analysis.empty_count} · 重复列名 {analysis.duplicate_count}")
            with st.expander("检查导入列名"):
                st.dataframe([{"列序": c.ordinal + 1, "原列名": c.original_name,
                               "SQL 列名": c.sql_name} for c in analysis.columns], hide_index=True)
            chosen.append(SelectedSheet(index, sheet.original_name, header, table_names[index],
                                        analysis.columns, inspected.metadata.sheet_kind))
    rows = []
    for sheet in sheets:
        m = details.get(sheet.sheet_index, sheet)
        caution = m.visibility != "visible" or m.sheet_kind in ("summary", "pivot")
        rows.append({"顺序": m.sheet_index + 1, "工作表": m.original_name, "可见性": m.visibility,
                     "声明尺寸": _size(m.declared_row_count, m.declared_column_count),
                     "有效尺寸": _size(m.row_count, m.column_count), "类型建议": m.sheet_kind,
                     "可预览": m.preview_available,
                     "导入建议": "不可导入" if not m.preview_available or m.row_count == 0 else
                     "核对后选择" if caution else "可导入" if m.header_row else "请预览确认",
                     "提示": " ".join(WARNINGS.get(w, w) for w in m.warnings)})
    catalog.dataframe(rows, hide_index=True, alt="工作簿目录与选表建议")
    ready = bool(chosen) and len(chosen) == len(choice)
    plan = WorkbookImportPlan(draft["path"], draft["digest"], tuple(chosen))
    signature = cache_signature(plan) if ready else None
    receipt = draft["receipt"]
    done = receipt is not None and receipt[0] == signature
    if st.button("确认表头并导入当前会话", key=prefix + "_import", disabled=not ready or done,
                 type="primary"):
        draft["receipt"] = None
        message = st.empty()
        message.info("正在校验文件和缓存…")
        def progress(*, phase, sheet_name, rows_processed, rows_written, **unused):
            if phase == "publish_cache":
                message.info("正在发布 SQLite 缓存，随后登记数据源并关联会话…")
            else:
                label = {"sheet_start": "正在读取工作表", "batch_start": "正在处理批次",
                         "batch_end": "批次已暂存", "sheet_complete": "工作表已写入临时库"}[phase]
                message.info(f"{label}「{sheet_name}」 · 已处理 {rows_processed:,} 行 · 暂存 {rows_written:,} 行")
        try:
            sid, result = register_workbook(plan, cid, display_name=Path(upload.name).name,
                                            progress_callback=progress)
        except Exception:
            message.error("导入失败，请核对表头及列范围后重试。")
            return
        draft["receipt"] = (signature, sid, result)
        st.rerun()
    if done:
        _show_receipt(upload.name, receipt[2])

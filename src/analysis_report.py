"""Build a deterministic report snapshot from completed Agent evidence."""
from datetime import datetime, timezone

from src.metric_registry import METRICS
from src.result_status import REASON_LABELS

METRIC_COLUMNS = ("依据", "指标", "口径", "单位", "复算值", "对照值", "绝对差", "相对差", "核对状态")
STATUS = {"MATCH": "容差内一致", "MISMATCH": "超出容差", "UNVERIFIABLE": "无法核对"}
REPORT_SECTIONS = ("执行摘要", "异常发现", "原因分析", "待确认事项", "业务建议")
_FIELD_NAMES = {"revenue": "成交金额／收入", "spend": "投放金额", "clicks": "点击量", "impressions": "曝光量"}
_RECOVERY_WARNINGS = {
    "REPLAN_NO_COMPATIBLE_SOURCE": "没有可核验为同口径的授权备选来源。",
    "REPLAN_SCOPE_FIXED": "本次分析保留原来源及已指定的统计口径。",
    "REPLAN_BUDGET_EXHAUSTED": "剩余预算不足以补查。",
    "REPLAN_REJECTED": "补查方案未通过校验或未能确认。",
    "REPLAN_SCOPE_MISMATCH": "备用来源对账未通过，补查值未采用。",
}


def has_report_evidence(run):
    return run["execution_status"] in {"COMPLETED", "FAILED", "LIMIT_REACHED"} and any(
        item.get("metrics") or item.keys() & {"comparison", "audit", "row_count"}
        for item in run["evidence_references"].values())


def _metric_basis(metric):
    return {
        "来源表": metric.get("source_tables"), "字段映射": metric.get("source_columns"),
        "筛选条件": metric.get("filters"), "日期范围": metric.get("date_range"),
        "公式": metric.get("formula"), "聚合方式": metric.get("aggregation"),
        "分子": metric.get("numerator"), "分母": metric.get("denominator"),
        "参与行数": metric.get("rows"), "计算提示": metric.get("warnings"),
    }


def _quantity(value, unit=None):
    if value is None:
        return "不可用"
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return f"{value:,}" + (f" {unit}" if unit else "")


def _original_spend(evidence, scope):
    source = {"source_id": scope["source_id"], "table": scope["table"]}
    for sid, item in evidence.items():
        for metric in item.get("metrics", ()):
            definition = METRICS.get(metric["metric_id"])
            binding = metric["source_columns"].get("spend")
            if (not definition or not binding or "spend" not in definition.required_concepts
                    or metric["source_tables"] != [source] or metric["filters"] != scope.get("filters", {})
                    or any(metric.get("date_range") or ()) or not metric["rows"]):
                continue
            operand = ("numerator", "denominator")[definition.required_concepts.index("spend")]
            if metric[operand] is not None:
                return sid, metric[operand], binding["unit"], binding, metric["rows"]
    return None


def _append_unavailable_steps(run, steps, rows, provenance, sections):
    recovery = run.get("replanning") or {}
    evidence = run["evidence_references"]
    replaced = recovery.get("replaced_dependencies", {})
    if original := recovery.get("original_step"):
        steps = {**steps, original["step_id"]: original}
    documented = set()
    for step in run.get("step_execution_records") or ():
        if step["status"] != "SKIPPED":
            continue
        sid = step["step_id"]
        outcome = step.get("result_status") or {}
        metric = next(iter(outcome.get("metrics", ())), {})
        label = metric.get("metric", step["tool"]).upper()
        reason = outcome.get("reason") or step.get("detail")
        input_name = metric.get("field")
        message = _RECOVERY_WARNINGS.get(reason) or REASON_LABELS.get(reason, "执行证据不足")
        if input_name:
            message += f"「{_FIELD_NAMES.get(input_name, input_name)}」"
        line = f"{sid} · {label} 已跳过。{message.rstrip('。')}。"
        sections["异常发现"].append(f"【已验证事实】{line}")
        if replaced.get(sid) not in evidence:
            sections["待确认事项"].append(line)
        if label == "ROI" and input_name and sid in steps:
            scope = steps[sid]["arguments"]
            if spend := _original_spend(evidence, scope):
                original_id, value, unit, binding, count = spend
                if original_id in documented:
                    continue
                documented.add(original_id)
                ref = f"{original_id}/spend"
                rows.append((ref, "原表投放金额", scope.get("filters", {}), unit, value,
                             None, None, None, "已按确认口径汇总"))
                provenance.append((ref, {"来源表": [{"source_id": scope["source_id"], "table": scope["table"]}],
                                         "筛选条件": scope.get("filters", {}), "字段映射": binding,
                                         "参与行数": count, "投放金额取自": original_id}))
                sections["执行摘要"].append(f"【已验证事实】原表投放金额 {_quantity(value, unit)}（{ref}）。")
    for warning in run.get("warnings", ()):
        if warning in _RECOVERY_WARNINGS:
            sections["待确认事项"].append(_RECOVERY_WARNINGS[warning])


def _append_recovery(run, provenance, sections):
    recovery = run.get("replanning")
    if not recovery:
        return
    original = recovery["original_step"]["arguments"]
    replacement = recovery.get("replacement_step", {}).get("arguments")
    anchor = recovery["anchor"]
    field = _FIELD_NAMES.get(anchor["concept"], anchor["concept"])
    provenance.append(("补查 · 原表结果", {
        "来源表": {"source_id": original["source_id"], "table": original["table"]},
        "筛选条件": original.get("filters", {}), "原步骤": recovery["original_step"]["step_id"],
        "已验证的共有指标": field, "共有指标的合计": _quantity(anchor["value"], anchor["unit"]),
        "参与行数": anchor["rows"], "执行依据": anchor["step_id"],
    }))
    if not replacement:
        provenance.append(("补查 · 备选表结果", {"状态": "补查未执行", "原因代码": recovery.get("reason")}))
        return

    ref = recovery["replacement_step_id"]
    items = run["evidence_references"].get(ref, {}).get("metrics", ())
    reconciliation = recovery.get("reconciliation")
    alternate = reconciliation.get("alternative") if reconciliation else None
    details = {
        "来源表": {"source_id": replacement["source_id"], "table": replacement["table"]},
        "筛选条件": replacement.get("filters", {}), "执行依据": ref,
    }
    if alternate:
        details.update({"共有指标的合计": _quantity(alternate["value"], alternate["unit"]), "参与行数": alternate["rows"]})
        for concept, value in alternate.get("inputs", {}).items():
            details[_FIELD_NAMES.get(concept, concept)] = _quantity(value["value"], value["unit"])
    else:
        # A Stage 3 run can have the saved result but no separate reconciliation capture.
        for metric in items:
            if metric["metric_id"] == "roi":
                units = metric["source_columns"]
                details.update({"成交金额／收入": _quantity(metric["numerator"], units["revenue"]["unit"]),
                                "投放金额": _quantity(metric["denominator"], units["spend"]["unit"]),
                                "参与行数": metric["rows"]})
    provenance.append(("补查 · 备选表结果", details))

    match = reconciliation["matched"] if reconciliation else None
    status = {True: "通过", False: "未通过"}.get(match, "未保存逐项对账结果")
    check_labels = {"rows_match": "行数一致", "unit_match": "单位一致", "value_matches": "共有指标合计一致"}
    checks = {check_labels.get(k, k): value for k, value in (reconciliation or {}).get("checks", {}).items()}
    provenance.append(("补查 · 对账结果", {
        "状态": status, "原表行数": anchor["rows"], "备选表行数": alternate["rows"] if alternate else None,
        "原表合计": _quantity(anchor["value"], anchor["unit"]),
        "备选表合计": _quantity(alternate["value"], alternate["unit"]) if alternate else None,
        **checks, "绝对容差": (reconciliation or {}).get("absolute_tolerance"),
    }))

    if recovery["status"] != "RECOVERED":
        provenance.append(("补查 · 最终派生指标", {
            "指标": replacement["metric"].upper(), "状态": "未采用" if match is False else "证据不足",
            "执行依据": ref,
        }))
    for metric in items:
        if metric["value"] is None or recovery["status"] != "RECOVERED":
            continue
        name = metric["metric_id"].upper()
        derived = {"指标": name, "公式": metric["formula"], "结果": metric["value"], "执行依据": ref}
        if metric["metric_id"] == "roi":
            units = metric["source_columns"]
            calculation = (f"{_quantity(metric['numerator'], units['revenue']['unit'])} ÷ "
                           f"{_quantity(metric['denominator'], units['spend']['unit'])} = {_quantity(metric['value'])}")
            attribution = recovery.get("attribution")
            derived.update({"代入计算": calculation, "归因口径": "已确认收入与花费采用同一归因范围"
                            if attribution and attribution["status"] == "CONFIRMED" else "执行记录未保存归因确认明细",
                            "归因范围": attribution})
            sections["执行摘要"].append(f"【已验证事实】同口径补查得到 ROI {calculation}（{ref}）。")
        else:
            sections["执行摘要"].append(f"【已验证事实】同口径补查得到 {name} {_quantity(metric['value'])}（{ref}）。")
        provenance.append(("补查 · 最终派生指标", derived))


def build_report(run):
    if not has_report_evidence(run):
        raise ValueError("只有已结束且包含业务结果的分析可以生成报告。")
    rows, provenance = [], []
    sections = {name: [] for name in REPORT_SECTIONS}
    steps = {s["step_id"]: s for s in (run.get("validated_plan") or {}).get("steps", [])}
    for step, result in run["evidence_references"].items():
        for index, metric in enumerate(result.get("metrics", []), 1):
            ref = f"{step}/{index}"
            name = metric["metric_id"].upper()
            status = "已复算，未核对填报值" if metric["value"] is not None else "无法计算"
            rows.append((ref, name, metric["filters"], metric["unit"], metric["value"],
                         None, None, None, status))
            provenance.append((ref, _metric_basis(metric)))
            if metric["value"] is None:
                sections["异常发现"].append(f"【已验证事实】{ref} 的指标未能复算，请查看计算提示。")
                sections["待确认事项"].append(f"{ref} · 检查分子、分母及筛选后数据是否完整。")
                sections["业务建议"].append(f"{ref} · 补齐缺项后按原口径重新计算。")

        if "comparison" in result:
            difference = result["comparison"]
            left, right = result["scope"]
            rows.append((step, left["metric_id"].upper(), {"左侧": left["filters"], "右侧": right["filters"]},
                         left["unit"], difference["expected"], difference["reported"],
                         difference["absolute_difference"], difference["relative_difference"],
                         STATUS[difference["status"]]))
            provenance.append((step, {"比较范围": result["scope"], "容差": {
                k: difference[k] for k in ("abs_tolerance", "rel_tolerance")},
                "计算结果引用": (steps.get(step) or {}).get("arguments")}))
            if difference["status"] == "MISMATCH":
                sections["异常发现"].append(f"【已验证事实】{step} 的两项计算结果超出比较容差。")
                sections["待确认事项"].append(f"{step} · 核实两个分析范围之间是否存在业务口径变化。")
                sections["业务建议"].append(f"{step} · 复核筛选条件及指标定义后再解释差异。")
            elif difference["status"] == "UNVERIFIABLE":
                sections["待确认事项"].append(f"{step} · 至少一侧缺少可比较的结果。")
                sections["业务建议"].append(f"{step} · 检查两侧计算证据，补齐缺项后重试。")

        if "audit" in result:
            audit = result["audit"]
            outcome = audit["audit_result"]
            scope = audit["analysis_scope"]
            name = outcome["metric_id"].upper()
            status = outcome["status"]
            unit = scope.get("reported_unit")
            if unit and outcome["metric_id"] == "cpm":
                unit += " / 千次曝光"
            elif unit and outcome["metric_id"] == "cpc":
                unit += " / 次点击"
            rows.append((step, name, {"明细": scope["dimension_filters"], "对照": scope["comparison_filters"]},
                         unit, outcome["calculated_value"], outcome["reported_value"],
                         outcome["absolute_difference"], outcome["relative_difference"], STATUS[status]))
            provenance.append((step, {**_metric_basis(audit["metric_result"]),
                "审计编号": outcome["audit_id"], "范围与日期": scope, "明细来源": outcome["source_provenance"],
                "对照来源": outcome["comparison_provenance"], "字段确认": audit["semantic_confirmations"],
                "容差": outcome["tolerance"], "核对结果": status, "解释代码": outcome["explanation_code"],
                "审计提示": outcome["warnings"]}))
            if status == "MISMATCH":
                sections["执行摘要"].append(f"【已验证事实】{name} 与填报值存在差异，详见 {step}。")
                sections["异常发现"].append(f"【已验证事实】{step} 的 {name} 复算值与填报值差异超出容差。")
                if outcome["explanation_code"] == "WEIGHTED_VS_SIMPLE_AVERAGE":
                    sections["原因分析"].append(
                        f"【已验证事实】{step} 的填报值在容差内与渠道指标的算术平均一致。")
                    sections["原因分析"].append(
                        f"【推断】{step} 的差异可能来自汇总方式不同。")
                    sections["待确认事项"].append(f"{step} · 向报表负责人核实实际使用的汇总公式。")
                    sections["业务建议"].append(f"{step} · 约定整体指标的汇总口径，并在报表中记录公式。")
                else:
                    sections["待确认事项"].append(f"{step} · 目前的证据不足以确定差异原因。")
                    sections["业务建议"].append(f"{step} · 核对明细和对照的筛选范围、单位和计算公式。")
            elif status == "UNVERIFIABLE":
                sections["待确认事项"].append(f"{step} · 审计目前无法核对，请查看计算依据中的解释代码。")
                sections["业务建议"].append(f"{step} · 解决审计阻塞项后重新核对。")
            else:
                sections["执行摘要"].append(f"【已验证事实】{name} 与填报值在容差内一致，详见 {step}。")

        if "row_count" in result:
            query_scope = (steps.get(step) or {}).get("arguments", {})
            rows.append((step, "匹配行数", query_scope.get("filters", {}), "行", result["row_count"],
                         None, None, None, "已执行查询"))
            provenance.append((step, {"查询范围": query_scope}))

    _append_unavailable_steps(run, steps, rows, provenance, sections)
    _append_recovery(run, provenance, sections)
    if not sections["执行摘要"]:
        values = [(ref, name, unit, value) for ref, name, _, unit, value, *_ in rows if value is not None]
        for ref, name, unit, value in values[:3]:
            sections["执行摘要"].append(f"【已验证事实】{name} {_quantity(value, unit)}（{ref}）。")
        if not values:
            sections["执行摘要"].append("【已验证事实】本次未取得可用指标，请查看核对状态和待确认事项。")
    if run["execution_status"] != "COMPLETED":
        sections["执行摘要"].insert(0, "【已验证事实】本次分析提前结束，报告保留已取得的证据。")
    return {
        "run_id": run["run_id"], "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "question": run["user_question"], "selected_audit_id": run.get("selected_audit_id"),
        "source_revision": run.get("source_revision"), "sections": sections,
        "metrics": rows, "provenance": provenance,
        "execution_evidence": run.get("step_execution_records") or [],
    }

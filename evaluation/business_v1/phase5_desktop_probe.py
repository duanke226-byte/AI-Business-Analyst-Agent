"""Run the authorized synthetic UI cases against app.py with a separate ledger."""
import argparse
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

from dotenv import get_key

from .deepseek_benchmark_transport import DeepSeekBroker, Ledger
from .phase5_holdout import CANDIDATE, write
from .runner import OutboundBlocked, REPO

OUTPUT = REPO / "outputs" / "v16-phase5-desktop"
QUESTION = "四月的报销金额按部门代码分组，整理成表格并画柱状图。"
PLANNER_QUESTION = "报销记录是多少？"


def submit(app, question):
    app.chat_input[0].set_value(question).run()
    if app.exception:
        raise RuntimeError("Unexpected Streamlit application exception")


def make_source(directory):
    database = directory / "synthetic.sqlite"
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.executescript("""
            CREATE TABLE voucher(posted_on TEXT, dept_code TEXT, reimbursement INTEGER, ceiling INTEGER);
            INSERT INTO voucher VALUES ('2024-04-02','Z9',19,71), ('2025/4/2','Z9',31,81),
              ('2025年4月3日','Z8',0,NULL);
        """)
    return database


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", required=True)
    parser.parse_args()
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    os.environ["DEEPSEEK_MODEL"] = "deepseek-flash"
    os.environ["DEEPSEEK_THINKING"] = "disabled"
    key = os.environ.pop("DEEPSEEK_API_KEY", None) or get_key(REPO / ".env", "DEEPSEEK_API_KEY")
    if not key:
        raise ValueError("DeepSeek credentials unavailable")
    from streamlit.testing.v1 import AppTest
    from src import agent, business_agent_ui, chat_db, data_source_manager, init_chat_db
    from src.exceptions import APIError

    OUTPUT.mkdir(parents=True, exist_ok=False)
    history = OUTPUT / "ui-history.sqlite"
    database = make_source(OUTPUT)
    write(OUTPUT / "plan.json", {"candidate": CANDIDATE, "surface": "Streamlit AppTest",
          "questions": {"D01": [QUESTION, "2025年"], "D02": [PLANNER_QUESTION]},
          "logical_requests": 6, "http_attempts": 6, "cost_microyuan": 5_000_000})
    chat_db.DEFAULT_DB_PATH = init_chat_db.DEFAULT_DB_PATH = history
    data_source_manager.CACHE_DIR = OUTPUT / "cache"
    data_source_manager.UPLOADS_DIR = OUTPUT / "uploads"
    data_source_manager.SALES_DB_PATH = OUTPUT / "absent.sqlite"
    init_chat_db.init_db(history)
    sid = chat_db.add_data_source("Phase 5 Synthetic Voucher", str(database), source_type="sqlite")
    outputs = {}
    with closing(DeepSeekBroker(key, Ledger(OUTPUT / "ledger.json", request_limit=6,
                                           cost_limit=5_000_000))) as broker:
        for label in ("D01", "D02"):
            run_id = label + "-" + uuid4().hex
            request_events = []
            def request(path, messages, cap=None):
                ordinal = len(request_events) + 1
                if ordinal > 3:
                    raise APIError("桌面验收单臂请求预算已用完")
                request_events.append({"path": path, "ordinal": ordinal, "messages": messages})
                write(OUTPUT / f"{label}-requests.json", request_events)
                try:
                    result = broker(SimpleNamespace(run_id=run_id), ordinal,
                                    {"path": path, "messages": messages, "max_tokens": cap},
                                    monotonic() + 45)
                except OutboundBlocked as exc:
                    raise APIError(str(exc)) from exc
                request_events[-1]["response"] = result
                write(OUTPUT / f"{label}-requests.json", request_events)
                return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=result["content"]))],
                                       usage=SimpleNamespace(**result["usage"]))

            # Only these module-level entry points can request a model. The
            # production client is unset and the disposable DB authorizes one synthetic source.
            agent._call_llm = lambda messages: request("nl2sql", messages)
            business_agent_ui.deepseek_request = lambda system, payload, tokens: request(
                "planner", [{"role": "system", "content": system}, {"role": "user", "content": payload}], tokens)
            app = AppTest.from_file(str(REPO / "app.py"), default_timeout=95).run()
            app.button[0].click().run()
            cid = app.session_state["active_conversation_id"]
            chat_db.update_conversation_title(cid, "V1.6 最终验收 " + label)
            chat_db.link_conversation_data_source(cid, sid)
            app.run()
            if label == "D01":
                submit(app, QUESTION)
                pending = chat_db.get_messages(cid)[-1]["chart_payload"] or {}
                if "year" in pending.get("task_pending", {}).get("missing", []) and not request_events:
                    submit(app, "2025年")
            else:
                app.toggle(key=f"planner.enabled.{cid}").set_value(True).run()
                submit(app, PLANNER_QUESTION)
            messages = chat_db.get_messages(cid)
            planner = chat_db.list_agent_runs(cid)
            observed_calls = [row for row in broker.ledger.calls if row["run_id"] == run_id]
            if len(observed_calls) != len(request_events) or any("total_tokens" not in row for row in observed_calls):
                raise RuntimeError("Desktop usage and ledger did not reconcile")
            llm_count = len(broker.ledger.calls)
            app.run()
            assert chat_db.get_messages(cid) == messages and len(broker.ledger.calls) == llm_count
            outputs[label] = {"run_id": run_id, "conversation_id": cid, "messages": messages,
                              "planner_runs": planner, "history_rerender_same": True,
                              "rendered_tables": len(app.dataframe) + len(app.table),
                              "rendered_vega_charts": len(app.get("arrow_vega_lite_chart")),
                              "logical_requests": len(observed_calls)}
            write(OUTPUT / "results.json", outputs)
            print(label, "requests", len(observed_calls), "planner records", len(planner),
                  "tables", outputs[label]["rendered_tables"], "charts", outputs[label]["rendered_vega_charts"],
                  flush=True)


if __name__ == "__main__":
    main()

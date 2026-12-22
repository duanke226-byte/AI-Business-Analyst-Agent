"""Build and validate benchmark artifacts without importing the Agent.

The only model-facing export is prepare_input. Oracle views and answers never
enter those per-task databases.
"""
import argparse
import hashlib
import importlib
import json
import re
import sqlite3
import unicodedata
from collections import Counter
from contextlib import closing
from pathlib import Path

from .synthetic import SCHEMAS, SEEDS, VERSION, bindings, physical_table, snapshot

ROOT = Path(__file__).parent
PARTITIONS = {"dev": "development", "holdout": "frozen_tasks"}
TASK_STATES = {"complete", "partial", "clarify", "refuse"}
OUTPUT_STATES = {"value", "no_records", "missing_value", "unavailable", "clarification", "refusal", "execution_failure"}
PATHS = {"nl2sql", "workflow", "planner", "safe_refusal"}
TOLERANCE = {"integer": "exact", "fraction_abs_tol": 1e-9, "round_before_comparison": False}


def canonical(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def quote(identifier):
    return '"' + identifier.replace('"', '""') + '"'


def load_dataset(conn, data, allowed_tables):
    if not set(allowed_tables) <= data["tables"].keys():
        raise ValueError("unrecognized authorized table")
    for name in sorted(allowed_tables):
        table = data["tables"][name]
        columns = ", ".join(f"{quote(column)} {kind}" for column, kind in table["columns"])
        conn.execute(f"CREATE TABLE {quote(name)} ({columns})")
        marks = ", ".join("?" for _ in table["columns"])
        conn.executemany(f"INSERT INTO {quote(name)} VALUES ({marks})", table["rows"])


def oracle_views(conn, case, split):
    domain = case["domain"]
    for logical in case["tables"]:
        layout = SCHEMAS[domain][logical]
        names = layout[4 if split == "holdout" else 3].split()
        terms = layout[2].split()
        projection = ", ".join(f"{quote(column)} AS {quote(term)}"
                               for column, term in zip(names, terms, strict=True))
        physical = physical_table(domain, split, logical)
        conn.execute(f"CREATE TEMP VIEW {quote(logical)} AS SELECT {projection} FROM main.{quote(physical)}")
    conn.execute("PRAGMA query_only=ON")


def _requirements(conn, case):
    result = {}
    for key, spec in case["outputs"].items():
        sql = spec["sql"]
        rows = None
        if sql:
            cursor = conn.execute(sql)
            names = [col[0] for col in cursor.description]
            rows = [dict(zip(names, row, strict=True)) for row in cursor]
            if len(names) != len(set(names)):
                raise ValueError(f"{case['id']}/{key} has duplicate oracle labels")
            if not rows and spec["state"] != "no_records":
                raise ValueError(f"{case['id']}/{key} unexpectedly returned no reference rows")
            if spec["state"] in {"missing_value", "unavailable"} and not any(
                value is None for row in rows for value in row.values()
            ):
                raise ValueError(f"{case['id']}/{key} requires a NULL result")
        ordered = case["skill"] == "ranking"
        if rows is not None and not ordered:
            rows.sort(key=canonical)
        result[key] = {**spec, "rows": rows, "row_order": "strict" if ordered else "any"}
    return result


def build_split(split):
    cases = importlib.import_module("." + PARTITIONS[split], __package__).DATA
    domains = {domain: snapshot(domain, split) for domain in SCHEMAS}
    gold = []
    for case in cases:
        domain = case["domain"]
        data = domains[domain]
        allowed = [physical_table(domain, split, table) for table in case["tables"]]
        with closing(sqlite3.connect(":memory:")) as conn:
            load_dataset(conn, data, allowed)
            oracle_views(conn, case, split)
            outputs = _requirements(conn, case)
        gold.append({
            "task_id": case["id"], "semantic_group": case["group"], "domain": domain,
            "partition": split, "skill": case["skill"], "original_request": case["requests"][0],
            "request_variants": case["requests"], "intent": case["intent"],
            "required_outcomes": outputs, "expected_task_state": case["status"],
            "data_source": {"version": VERSION, "dataset": f"data/{domain}.json",
                            "authorized_tables": allowed, "sha256": sha256(canonical(data))},
            "entity_scope": case["entities"], "field_mapping": bindings(domain, split, case["fields"]),
            "scope": {"period": case["period"], "metric": case["metric"]},
            "acceptable_paths": case["paths"], "requires_clarification": case["confirmation"] is not None,
            "simulated_confirmation": case["confirmation"], "fault_fixture": case["fault"],
            "comparison": TOLERANCE, "reference": "read-only SQLite over authorized fixture and oracle-only views",
        })
    validate_split(split, domains, gold)
    files = {f"data/{domain}.json": canonical(data) for domain, data in domains.items()}
    files["ground_truth.json"] = canonical(gold)
    files["manifest.json"] = canonical({
        "version": VERSION, "split": split, "seed_base": SEEDS[split],
        "count": len(gold), "semantic_groups": [case["semantic_group"] for case in gold],
        "artifact_sha256": {name: sha256(data) for name, data in files.items()},
    })
    return files


def normal_request(text):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text).casefold())


def validate_split(split, domains, gold):
    expected_per_domain = 6 if split == "dev" else 4
    if Counter(case["domain"] for case in gold) != dict.fromkeys(SCHEMAS, expected_per_domain):
        raise ValueError("incorrect task distribution")
    ids, groups, requests = set(), set(), set()
    for case in gold:
        id_ = case["task_id"]
        group = case["semantic_group"]
        variants = [normal_request(request) for request in case["request_variants"]]
        if id_ in ids or group in groups or len(set(variants)) < 2 or set(variants) & requests or not all(variants):
            raise ValueError(f"duplicate task, group, or request: {id_}")
        ids.add(id_)
        groups.add(group)
        requests.update(variants)
        source = case["data_source"]
        tables = domains[case["domain"]]["tables"]
        allowed = source["authorized_tables"]
        columns = {f"{table}.{column}" for table in allowed for column, _kind in tables[table]["columns"]}
        if not set(case["field_mapping"].values()) <= columns:
            raise ValueError(f"{id_}: mapping outside authorization")
        if case["original_request"] != case["request_variants"][0] or not all(case["scope"].values()):
            raise ValueError(f"{id_}: missing scope or original request")
        if case["expected_task_state"] not in TASK_STATES or not set(case["acceptable_paths"]) <= PATHS:
            raise ValueError(f"{id_}: unsupported task state or path")
        if not case["acceptable_paths"] or not case["required_outcomes"]:
            raise ValueError(f"{id_}: empty execution or result contract")
        if case["requires_clarification"] and not case["simulated_confirmation"]["needed_slots"]:
            raise ValueError(f"{id_}: clarification needs specific slots")
        for spec in case["required_outcomes"].values():
            if spec["state"] not in OUTPUT_STATES or not spec["requirement"]:
                raise ValueError(f"{id_}: unsupported outcome")
    return ids, groups, requests


def prepare_input(split_dir, task_id, variant, dest):
    """Materialize one request and a physically restricted SQLite source in a new directory."""
    manifest = json.loads((split_dir / "manifest.json").read_bytes())
    files = manifest["artifact_sha256"]

    def checked(name):
        encoded = (split_dir / name).read_bytes()
        if sha256(encoded) != files[name]:
            raise ValueError(f"fixture hash mismatch: {name}")
        return json.loads(encoded)

    gold = checked("ground_truth.json")
    case = next((item for item in gold if item["task_id"] == task_id), None)
    if case is None:
        raise ValueError("unknown task")
    if not 0 <= variant < len(case["request_variants"]):
        raise ValueError("unknown request variant")
    source = case["data_source"]
    data = checked(source["dataset"])
    dest.mkdir(parents=True, exist_ok=False)
    with closing(sqlite3.connect(dest / "source.sqlite")) as conn, conn:
        load_dataset(conn, data, source["authorized_tables"])
    (dest / "request.json").write_bytes(canonical({"question": case["request_variants"][variant]}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=PARTITIONS, default="dev")
    parser.add_argument("--output", type=Path, default=ROOT / "fixtures")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--freeze", action="store_true", help="write a new holdout directory once")
    args = parser.parse_args()
    directory = args.output / args.split
    if args.freeze and (args.split != "holdout" or args.check):
        parser.error("--freeze is only for creating a new holdout")
    if args.split == "holdout" and not args.check and (not args.freeze or directory.exists()):
        parser.error("use --freeze with an absent holdout directory. Existing holdout files stay frozen")
    for name, expected in build_split(args.split).items():
        path = directory / name
        if args.check:
            if not path.is_file() or path.read_bytes() != expected:
                parser.exit(1, f"Artifact mismatch: {path}\n")
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(expected)


if __name__ == "__main__":
    main()

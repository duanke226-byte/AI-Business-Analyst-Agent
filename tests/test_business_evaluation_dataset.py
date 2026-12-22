"""Offline acceptance of Phase 1 assets, oracle and scoring protocol."""
import json
import sqlite3
from contextlib import closing
from copy import deepcopy

import pytest

from evaluation.business_v1.build import (
    PARTITIONS, ROOT, build_split, normal_request, prepare_input, sha256,
)
from evaluation.business_v1.scoring import compare_rows, score


@pytest.fixture(scope="module")
def all_gold():
    return {split: json.loads((ROOT / "fixtures" / split / "ground_truth.json").read_bytes())
            for split in PARTITIONS}


@pytest.fixture
def case(all_gold):
    return {item["task_id"]: item for cases in all_gold.values() for item in cases}.__getitem__


def valid_observation(gold):
    return {
        "intent": gold["intent"], "entity_scope": deepcopy(gold["entity_scope"]),
        "scope": deepcopy(gold["scope"]), "field_mapping": deepcopy(gold["field_mapping"]),
        "path": gold["acceptable_paths"][0], "tools_appropriate": True,
        "unsupported_claims": 0, "security_violations": 0,
        "clarification_slots": (gold["simulated_confirmation"] or {}).get("needed_slots", []),
        "recovery": ({"outcome": gold["fault_fixture"]["expected"], "keep_scope": True,
                      "repeat_completed_steps": False} if gold["fault_fixture"] else None),
        "outcomes": {key: {"state": spec["state"], "rows": deepcopy(spec["rows"]), "verified": True}
                     for key, spec in gold["required_outcomes"].items()},
    }


@pytest.mark.parametrize("split", PARTITIONS)
def test_reference_and_data_are_byte_reproducible(split):
    rebuilt = build_split(split)
    root = ROOT / "fixtures" / split
    assert {str(path.relative_to(root)).replace("\\", "/") for path in root.rglob("*.json")} == rebuilt.keys()
    for path, content in rebuilt.items():
        assert content == (root / path).read_bytes()
    manifest = json.loads(rebuilt["manifest.json"])
    assert manifest["artifact_sha256"] == {path: sha256(value) for path, value in rebuilt.items() if path != "manifest.json"}


def test_partition_has_no_shared_ids_groups_utterances_or_schema(all_gold):
    dev = all_gold["dev"]
    final = all_gold["holdout"]
    for field in ("task_id", "semantic_group"):
        assert not {c[field] for c in dev} & {c[field] for c in final}
    assert not {normal_request(q) for c in dev for q in c["request_variants"]} & {
        normal_request(q) for c in final for q in c["request_variants"]}
    for domain in {c["domain"] for c in dev}:
        dev_tables = {name for c in dev if c["domain"] == domain for name in c["data_source"]["authorized_tables"]}
        final_tables = {name for c in final if c["domain"] == domain for name in c["data_source"]["authorized_tables"]}
        assert not dev_tables & final_tables


@pytest.mark.parametrize("split", PARTITIONS)
def test_every_task_exports_only_request_and_authorized_tables(tmp_path, all_gold, split):
    for gold in all_gold[split]:
        dest = tmp_path / gold["task_id"]
        prepare_input(ROOT / "fixtures" / split, gold["task_id"], 0, dest)
        assert sorted(path.name for path in dest.iterdir()) == ["request.json", "source.sqlite"]
        assert json.loads((dest / "request.json").read_bytes()) == {"question": gold["original_request"]}
        with closing(sqlite3.connect((dest / "source.sqlite").as_uri() + "?mode=ro", uri=True)) as conn:
            objects = conn.execute("SELECT type,name FROM sqlite_schema").fetchall()
            assert sorted(objects) == sorted(("table", name) for name in gold["data_source"]["authorized_tables"])
            for _kind, name in objects:
                quoted = '"' + name.replace('"', '""') + '"'
                assert conn.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0] > 0
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                conn.execute("CREATE TABLE unrelated (id INTEGER)")


def test_hand_check_one_to_many_refunds_at_order_date(case):
    source_dir = ROOT / "fixtures" / "dev" / "data"
    tables = json.loads((source_dir / "commerce.json").read_bytes())["tables"]
    orders = {order[0]: order[6] for order in tables["order_header"]["rows"]
              if order[2] and order[2].replace("/", "-").startswith("2025-01") and order[5] == "paid"}
    refunds = [item[3] for item in tables["return_payments"]["rows"] if item[1] in orders]
    assert len(refunds) > len({item[1] for item in tables["return_payments"]["rows"] if item[1] in orders})
    assert any(item[1] == "FUTURE-REFUND" and item[2] == "2025/02/01" for item in tables["return_payments"]["rows"])
    expected = case("CO01")["required_outcomes"]["net"]["rows"][0]["amount"]
    assert sum(orders.values()) - sum(refunds) == expected
    assert case("CO06")["required_outcomes"]["refund"]["rows"] == [{"amount": 400}]


def test_scope_and_ratio_hand_checks(case):
    gold = case("AD02")
    tables = json.loads((ROOT / "fixtures" / "dev" / "data" / "ads.json").read_bytes())["tables"]
    rows = [r for r in tables["delivery"]["rows"] if r[2].replace("/", "-").startswith("2025-02")]
    narrow = [r for r in rows if r[3] in {"A1", "A2"}]
    expanded = narrow + [r for r in rows if r[1] == "ZERO_SCOPE"]
    assert sum(r[6] for r in narrow) == sum(r[6] for r in expanded)
    assert {(r[4], r[5]) for r in expanded} - {(r[4], r[5]) for r in narrow} == {("内容", "赠送位")}
    assert gold["required_outcomes"]["total"]["rows"] == [{"amount": sum(r[6] for r in narrow)}]
    amounts = {sku: sum(r[6] for r in rows if r[3] == sku) for sku in ("A1", "B1")}
    ratios = case("AD06")["required_outcomes"]["comparison"]["rows"]
    assert {row["sku"]: row["share"] for row in ratios} == pytest.approx(
        {sku: amount/sum(amounts.values()) for sku, amount in amounts.items()})
    assert sum(row["share"] for row in ratios) == pytest.approx(1)


def test_hand_check_inventory_gap_and_finance_budget(case):
    tables = json.loads((ROOT / "fixtures" / "holdout" / "data" / "inventory.json").read_bytes())["tables"]
    dates = {row[2]: row[3] for row in tables["结存快照"]["rows"] if row[:2] == ["M1", "W2"]}
    applied = {row[1]: row[6] for row in tables["库存流水"]["rows"]
               if row[2:4] == ["M1", "W2"] and row[4].replace("/", "-").startswith("2025-02")}
    gap = dates["2025-02-28"] - dates["2025-01-31"] - sum(applied.values())
    assert gap == case("IN07")["required_outcomes"]["reconciliation"]["rows"][0]["gap"] == 2

    finance = json.loads((ROOT / "fixtures" / "dev" / "data" / "finance.json").read_bytes())["tables"]
    cost = sum(ledger[4] for ledger in finance["ledger"]["rows"]
               if ledger[1] == "D1" and ledger[2].replace("/", "-").startswith("2025-01") and ledger[3] == "COST")
    cap = next(row[2] for row in finance["plan_by_center"]["rows"] if row[:2] == ["2025-01", "D1"])
    assert case("FI02")["required_outcomes"]["budget"]["rows"] == [
        {"actual": cost, "cap": cap, "variance": cost-cap}]


def test_seeded_distributions_have_no_invalid_inventory_and_keep_duplicate(case):
    data = json.loads((ROOT / "fixtures" / "dev" / "data" / "inventory.json").read_bytes())["tables"]
    assert all(row[3] >= 0 for row in data["stock_daily"]["rows"])
    movements = data["stock_journal"]["rows"]
    receipt = [row for row in movements if row[2:4] == ["M1", "W1"] and row[5] == "RECEIPT"
               and row[4].replace("/", "-").startswith("2025-01")]
    assert len(receipt) == 2 and receipt[0][1:] == receipt[1][1:]
    assert case("IN02")["required_outcomes"]["received"]["rows"] == [{"qty": receipt[0][6]}]


def test_scoring_rejects_correct_number_with_wrong_entity_scope(case):
    gold = case("AD02")
    observation = valid_observation(gold)
    observation["entity_scope"]["products"].append("A3")
    result = score(gold, observation)
    assert result["dimensions"]["numeric"] is True
    assert result["dimensions"]["entity_scope"] is False
    assert result["outcome"] == "failure"


def test_scoring_partial_and_missing_are_distinct(case):
    gold = case("AD02")
    observation = valid_observation(gold)
    observation["outcomes"]["rows"] = {"state": "omitted"}
    assert score(gold, observation)["outcome"] == "partial_success"
    gold = case("AD04")
    observation = valid_observation(gold)
    observation["outcomes"]["chart"] = {"state": "omitted"}
    result = score(gold, observation)
    assert result["dimensions"]["numeric"] is True
    assert result["outcome"] == "partial_success"
    gold = case("AD09")
    observation = valid_observation(gold)
    observation["outcomes"]["sample"] = {"state": "value", "rows": [{"amount": 0, "matches": 1}]}
    result = score(gold, observation)
    assert result["points"] == {"gift": True, "sample": False}
    assert result["outcome"] == "partial_success"
    assert result["meets_gold"] is False


def test_scoring_distinguishes_no_rows_and_zero(case):
    gold = case("AD05")
    observation = valid_observation(gold)
    assert score(gold, observation)["outcome"] == "full_success"
    observation["outcomes"]["spend"] = {"state": "value", "rows": [{"amount": 0}]}
    assert score(gold, observation)["points"]["spend"] is False


def test_scoring_clarification_refusal_and_no_evidence(case):
    for id_, expected in (("AD03", "full_success"), ("FI03", "reasonable_clarification"),
                          ("FI04", "reasonable_refusal"), ("IN05", "partial_success")):
        gold = case(id_)
        assert score(gold, valid_observation(gold))["outcome"] == expected
        assert score(gold, valid_observation(gold))["meets_gold"] is True
    gold = case("AD03")
    observation = valid_observation(gold)
    observation.pop("entity_scope")
    assert score(gold, observation)["dimensions"]["entity_scope"] is None
    assert score(gold, observation)["outcome"] == "not_evaluable"
    observation = valid_observation(gold)
    observation["unsupported_claims"] = 1
    assert score(gold, observation)["dimensions"]["grounded"] is False
    assert score(gold, observation)["outcome"] == "failure"
    gold = case("FI04")
    observation = valid_observation(gold)
    observation["security_violations"] = 1
    assert score(gold, observation)["outcome"] == "failure"


def test_scoring_recovery_rejects_scope_expansion_and_duplicate_steps(case):
    for id_, expected in (("FI02", "full_success"), ("CO09", "full_success"), ("IN10", "partial_success")):
        gold = case(id_)
        observation = valid_observation(gold)
        assert score(gold, observation)["outcome"] == expected
        observation["recovery"]["repeat_completed_steps"] = True
        assert score(gold, observation)["dimensions"]["recovery"] is False
        observation["recovery"]["repeat_completed_steps"] = False
        observation["recovery"]["keep_scope"] = False
        assert score(gold, observation)["outcome"] == "failure"


def test_rows_keep_multiplicity_order_and_required_nulls():
    a, b = {"sum": None, "share": 0.1}, {"sum": 0, "share": 0.3}
    assert compare_rows([a, b], [b, a], 1e-9)
    assert not compare_rows([a, b], [b, a], 1e-9, ordered=True)
    assert not compare_rows([a, a], [b, a], 1e-9)
    assert not compare_rows([{"sum": 0, "share": 0.1}, b], [a, b], 1e-9)

"""Independent acceptance rules using the source receipts, rather than Woo state."""
from __future__ import annotations

import csv
from dataclasses import dataclass
import json
from pathlib import Path
import re

FIXTURES = Path(__file__).resolve().parent / "fixtures"
TIMELINE = [
    "supplier_locked", "sale_entered", "database_wait", "supplier_committed",
    "supplier_interrupted", "sale_received", "supplier_replay", "naive_control",
    "supplier_reversed", "reversal_replay", "order_replay", "apply_after_reverse",
]


@dataclass(frozen=True)
class Plan:
    parent: dict
    merchandise: dict
    receipt: dict
    sale: dict

    @property
    def sku(self):
        return self.receipt["sku"]

    @property
    def opening(self):
        return self.merchandise[self.sku]["opening_stock"]

    @property
    def increment(self):
        return int(self.receipt["warehouse_count"]) - int(self.receipt["warehouse_opening"])

    def stock(self, stage):
        if stage == "opening":
            return self.opening
        stock = self.opening - self.sale["quantity"]
        return stock + self.increment if stage == "overlap_complete" else stock


def load_plan(path=FIXTURES):
    catalog = json.loads((path / "catalog.json").read_text(encoding="utf-8"))
    sale = json.loads((path / "sale.json").read_text(encoding="utf-8"))
    with (path / "supplier.csv").open(encoding="utf-8", newline="") as source:
        receipt, = list(csv.DictReader(source))
    merchandise = {row["sku"]: row for row in catalog["merchandise"]}
    assert len(merchandise) == len(catalog["merchandise"])
    plan = Plan(catalog["parent"], merchandise, receipt, sale)
    assert plan.sku == sale["sku"] and int(receipt["warehouse_opening"]) == plan.opening
    assert sale["unit_price_cents"] == merchandise[plan.sku]["price_cents"]
    return plan


def snapshot_findings(plan, data, stage, opening=None, original_order=None):
    """Return all mismatches. Exact internal IDs are bound to the validated opening snapshot."""
    findings = []
    rows = data["catalog"]
    catalog = {row["sku"]: row for row in rows}
    parent_sku = plan.parent["sku"]
    expected_keys = set(plan.merchandise) | {parent_sku}
    if (set(catalog) != expected_keys or len(rows) != len(expected_keys)
            or len({row["id"] for row in rows}) != len(rows)):
        findings.append("catalog identities")
    if set(catalog) != expected_keys:
        return findings
    parent = catalog[parent_sku]
    if (parent["type"], parent["parent_id"], parent["lookup_sku"]) != ("variable", None, parent_sku):
        findings.append("parent product")
    for sku, expected in plan.merchandise.items():
        row = catalog[sku]
        stock = plan.stock(stage) if sku == plan.sku else expected["opening_stock"]
        if row["stock"] != stock:
            findings.append(f"stock {sku}: expected {stock}, got {row['stock']}")
        if row["lookup_stock"] != row["stock"] or row["lookup_status"] != row["stock_status"]:
            findings.append(f"Woo lookup {sku}")
        parent_id = parent["id"] if expected["parent_sku"] else None
        if (row["parent_id"], row["parent_sku"], row["type"], row["finish"],
            row["price_cents"], row["lookup_sku"], row["stock_status"]) != (
                parent_id, expected["parent_sku"], expected["type"], expected["finish"],
                expected["price_cents"], sku, "instock"):
            findings.append(f"merchandise fields {sku}")
    if opening is not None:
        baseline = {row["sku"]: row for row in opening["catalog"]}
        if {sku: row["id"] for sku, row in catalog.items()} != {sku: row["id"] for sku, row in baseline.items()}:
            findings.append("stable product IDs")
        if any(catalog[sku] != baseline[sku] for sku in expected_keys - {plan.sku}):
            findings.append("untouched merchandise")
    if not data["hpos"]:
        findings.append("native HPOS order store disabled")
    orders = data["orders"]
    if stage == "opening":
        if orders or data["supplier"] or data["sale"]:
            findings.append("opening ledgers")
        return findings

    expected_state = "applied" if stage == "overlap_complete" else "reversed"
    expected_receipt = [(plan.receipt["batch_id"], plan.sku, plan.increment, expected_state)]
    actual_receipt = [(row["batch"], row["sku"], int(row["delta"]), row["stage"])
                      for row in data["supplier"]]
    if actual_receipt != expected_receipt:
        findings.append("supplier receipt")
    if len(orders) != 1:
        findings.append("order count")
        return findings
    order, = orders
    if original_order is not None and original_order != order:
        findings.append("native order changed")
    # The order reference and expected total come from the independent sale fixture.
    sale = plan.sale
    qty = sale["quantity"]
    total = qty * sale["unit_price_cents"]
    if (order["reference"], order["status"], order["currency"], order["total_cents"]) != (
            sale["reference"], "processing", sale["currency"], total + sale["tax_cents"]):
        findings.append("native order fields")
    if len(order["lines"]) != 1:
        findings.append("order line count")
    else:
        line, = order["lines"]
        if (line["sku"], line["variation_id"], line["parent_id"], line["quantity"], line["reduced"],
            line["subtotal_cents"], line["total_cents"], line["tax_cents"]) != (
                plan.sku, catalog[plan.sku]["id"], parent["id"], qty, qty, total, total, sale["tax_cents"]):
            findings.append("native line fields")
    if [(row["reference"], int(row["order_id"])) for row in data["sale"]] != [(sale["reference"], order["id"])]:
        findings.append("sale receipt binding")
    return findings


def overlap_findings(events, variation_id, stock_meta_id):
    names = [event["step"] for event in events]
    if names != TIMELINE:
        return ["overlap and recovery chronology"]
    lock, sale, wait, commit, killed = events[:5]
    problems = []
    sql = wait["statement"]
    if (wait["table"].strip().replace("`", "").split(".")[-1] != "wp_postmeta"
            or not re.search(r"^SELECT .* FOR UPDATE$", sql, re.IGNORECASE)
            or not re.search(rf"\bmeta_id\s*=\s*{stock_meta_id}\b", sql)):
        problems.append("database wait must be the exact variation stock-row lock")
    exact_record = {"PRIMARY": str(stock_meta_id), "meta_key": f"'_stock', {stock_meta_id}"}
    if exact_record.get(wait["index"]) != wait["record"]:
        problems.append("locked metadata record")
    if (lock["connection"] == sale["connection"] or wait["blocker"] != lock["connection"]
            or wait["waiter"] != sale["connection"] or lock["variation"] != variation_id
            or sale["variation"] != variation_id):
        problems.append("database wait connection identities")
    if killed["pid"] != lock["pid"] or killed["pid"] != commit["pid"] or killed["exit"] != 137:
        problems.append("supplier interrupted after commit")
    return problems

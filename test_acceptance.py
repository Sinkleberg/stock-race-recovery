import copy
import json
from pathlib import Path
import unittest

from oracle import load_plan, overlap_findings, snapshot_findings

ROOT = Path(__file__).resolve().parent


class AcceptanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plan = load_plan()
        cls.result = json.loads((ROOT / "evidence/verified.json").read_text(encoding="utf-8"))

    def setUp(self):
        self.opening = copy.deepcopy(self.result["opening"])
        self.final = copy.deepcopy(self.result["final"])
        self.order = self.result["overlap"]["orders"][0]
        self.events = copy.deepcopy(self.result["observed_events"])

    def findings(self, snapshot=None):
        return snapshot_findings(self.plan, snapshot or self.final, "reversed", self.opening, self.order)

    def lock_findings(self):
        source = self.events[0]
        return overlap_findings(self.events, source["variation"], source["meta_id"])

    def find_product(self, sku):
        return next(row for row in self.final["catalog"] if row["sku"] == sku)

    def test_ledger_comes_from_the_source_receipts(self):
        self.assertEqual(self.plan.opening, 40)
        self.assertEqual(self.plan.increment, 6)
        self.assertEqual(self.plan.sale["quantity"], 3)
        self.assertEqual(self.plan.stock("overlap_complete"), 43)
        self.assertEqual(self.plan.stock("reversed"), 37)

    def test_native_snapshots_match_the_independent_expectations(self):
        self.assertEqual(snapshot_findings(self.plan, self.opening, "opening"), [])
        self.assertEqual(snapshot_findings(self.plan, self.result["overlap"], "overlap_complete", self.opening), [])
        self.assertEqual(self.findings(), [])

    def test_actual_stale_set_is_wrong_by_the_sale_quantity(self):
        self.assertEqual(snapshot_findings(
            self.plan, self.result["naive_probe"], "overlap_complete", self.opening, self.order,
        ), ["stock KTL-0042-SAND: expected 43, got 46"])

    def test_different_items_with_the_same_total_still_fail(self):
        sibling = self.find_product("KTL-0042-SAGE")
        unrelated = self.find_product("FTR-0007")
        sibling["stock"], unrelated["stock"] = unrelated["stock"], sibling["stock"]
        sibling["lookup_stock"], unrelated["lookup_stock"] = sibling["stock"], unrelated["stock"]
        self.assertCountEqual(self.findings(), [
            "stock KTL-0042-SAGE: expected 17, got 19",
            "stock FTR-0007: expected 19, got 17",
            "untouched merchandise",
        ])

    def test_duplicate_variation_is_detected(self):
        self.final["catalog"].append(self.find_product("KTL-0042-SAND") | {"id": 9017})
        self.assertIn("catalog identities", self.findings())

    def test_replacement_variation_id_is_detected(self):
        self.find_product("KTL-0042-SAND")["id"] = 619
        self.assertIn("stable product IDs", self.findings())
        self.assertIn("native line fields", self.findings())

    def test_unchanged_stock_with_wrong_price_is_detected(self):
        self.find_product("KTL-0042-SAGE")["price_cents"] += 1
        self.assertIn("merchandise fields KTL-0042-SAGE", self.findings())

    def test_lookup_drift_is_detected(self):
        self.find_product("KTL-0042-SAND")["lookup_stock"] += 1
        self.assertIn("Woo lookup KTL-0042-SAND", self.findings())

    def test_same_price_and_quantity_on_wrong_variation_are_detected(self):
        line = self.final["orders"][0]["lines"][0]
        other = self.find_product("KTL-0042-SAGE")
        line.update(sku=other["sku"], variation_id=other["id"])
        self.assertIn("native line fields", self.findings())

    def test_duplicate_order_or_missing_reduction_metadata_is_detected(self):
        repeated = copy.deepcopy(self.final["orders"][0])
        self.final["orders"].append(repeated)
        self.assertIn("order count", self.findings())
        self.final["orders"].pop()
        self.final["orders"][0]["lines"][0]["reduced"] = 0
        self.assertIn("native line fields", self.findings())

    def test_missing_supplier_reversal_is_detected(self):
        self.final["supplier"][0]["stage"] = "applied"
        self.assertIn("supplier receipt", self.findings())

    def test_sale_receipt_swapped_to_another_order_is_detected(self):
        row = self.final["sale"][0]
        row["order_id"] = str(int(row["order_id"]) + 1)
        self.assertIn("sale receipt binding", self.findings())

    def test_database_receipt_proves_one_primary_record_with_two_connections(self):
        self.assertEqual(self.lock_findings(), [])
        wait = self.events[2]
        wait["waiter"] = wait["blocker"]
        self.assertIn("database wait connection identities", self.lock_findings())

    def test_wait_on_other_stock_record_is_detected(self):
        self.events[2]["record"] = "9999"
        self.assertIn("locked metadata record", self.lock_findings())

    def test_interruption_must_follow_commit_on_the_same_worker(self):
        self.events[4]["pid"] += 1
        self.assertIn("supplier interrupted after commit", self.lock_findings())
        self.events[3], self.events[4] = self.events[4], self.events[3]
        self.assertEqual(self.lock_findings(), ["overlap and recovery chronology"])

    def test_observed_isolation_and_cleanup(self):
        self.assertTrue(self.result["cleanup_verified"])
        self.assertTrue(self.result["isolation"]["internal_docker_network"])
        self.assertEqual(self.result["isolation"]["published_ports"], 0)
        self.assertEqual(self.result["isolation"]["writable_host_mounts"], 0)
        self.assertLess(sum(row["memory_mib"] for row in self.result["isolation"]["caps"]), 16 * 1024)


if __name__ == "__main__":
    unittest.main()

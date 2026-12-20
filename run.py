"""Execute and verify the isolated B13 same-variation stock race."""
from __future__ import annotations

import argparse
from copy import deepcopy
from hashlib import file_digest
import json
from pathlib import Path
import time

from oracle import load_plan, overlap_findings, snapshot_findings
from runtime import Runtime, WOO_SHA256, require


def write_json(path, obj):
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8", newline="\n")


def run(plugin, scratch, check_host=lambda: None):
    plugin = plugin.resolve(strict=True)
    with plugin.open("rb") as opened:
        require(file_digest(opened, "sha256").hexdigest() == WOO_SHA256,
                "Only the pinned WooCommerce 10.4.3 archive is supported")
    scratch.mkdir()
    plan = load_plan()
    lab = Runtime(scratch, check_host)
    report = {"status": "running"}
    events = []
    start = time.monotonic()

    def step(name, details=None):
        events.append({"step": name, **(details or {})})
        write_json(scratch / "event-trace.json", events)

    try:
        print("Booting the owned WooCommerce and MariaDB fixture", flush=True)
        lab.start(plugin)
        opening = lab.php("snapshot")
        write_json(scratch / "opening.json", opening)
        require(snapshot_findings(plan, opening, "opening") == [], "Opening catalog differs")
        sku = next(row for row in opening["catalog"] if row["sku"] == plan.sku)
        print("Holding the target stock row while the native sale starts", flush=True)
        supplier = lab.launch("apply")
        lock = supplier.event("supplier_locked")
        step("supplier_locked", lock)
        require(lock["stock"] == plan.opening and lock["variation"] == sku["id"],
                "Supplier opened on the wrong initial stock")
        sale = lab.launch("sale")
        entered = sale.event("sale_entered")
        step("sale_entered", entered)
        wait = lab.wait_for_stock_lock(entered["connection"], lock["connection"])
        step("database_wait", wait | {"waiter": entered["connection"], "blocker": lock["connection"]})
        lab.release()
        committed = supplier.event("supplier_committed")
        step("supplier_committed", committed)
        require(committed["stock_at_commit"] == plan.opening + plan.increment, "Wrong supplier delta")
        lab.interrupt(lock["pid"])
        supplier.finish(137)
        step("supplier_interrupted", {"pid": lock["pid"], "exit": 137})
        receipt = sale.event("result")["data"]
        require(receipt == {"status": "received", "id": entered["order_id"]}, "Native sale failed")
        sale.finish(0)
        step("sale_received", receipt)
        overlap = lab.php("snapshot")
        write_json(scratch / "overlap.json", overlap)
        problems = snapshot_findings(plan, overlap, "overlap_complete", opening)
        require(not problems, "Overlap snapshot: " + "; ".join(problems))
        original, = overlap["orders"]

        print("Checking replay, stale overwrite and supplier-only rollback", flush=True)
        replay = lab.php("apply")
        require(replay == {"status": "already_applied"} and lab.php("snapshot") == overlap,
                "Restart replay changed the committed sale or stock")
        step("supplier_replay", replay)
        require(lab.php("apply", "conflict", expected=2) == "conflicting_supplier_batch"
                and lab.php("snapshot") == overlap, "Conflicting replay did not leave state intact")
        naive = lab.php("naive")
        naive_problems = snapshot_findings(plan, naive, "overlap_complete", opening, original)
        expect_naive = f"stock {plan.sku}: expected {plan.stock('overlap_complete')}, got {plan.receipt['warehouse_count']}"
        require(naive_problems == [expect_naive] and lab.php("snapshot") == overlap,
                "Naive stale-write control was not isolated and rejected correctly")
        step("naive_control", {"findings": naive_problems, "transaction_rolled_back": True})

        reverse = lab.php("reverse")
        require(reverse == {"status": "reversed", "stock_at_commit": plan.stock("reversed")},
                "Supplier-only reversal returned the wrong stock")
        step("supplier_reversed", reverse)
        final = lab.php("snapshot")
        findings = snapshot_findings(plan, final, "reversed", opening, original)
        require(not findings, "Reversed snapshot: " + "; ".join(findings))
        reverse_repeat = lab.php("reverse")
        require(reverse_repeat == {"status": "already_reversed"}, "Repeated reversal changed the stock")
        step("reversal_replay", reverse_repeat)
        order_again = lab.php("sale")
        require(order_again == {"status": "already_received", "id": original["id"]},
                "Repeated sale created a different order")
        step("order_replay", order_again)
        apply_again = lab.php("apply")
        require(apply_again == {"status": "already_reversed"} and lab.php("snapshot") == final,
                "Applying after reversal or replaying the sale changed the final snapshot")
        step("apply_after_reverse", apply_again)
        problems = overlap_findings(events, sku["id"], lock["meta_id"])
        require(not problems, "Overlap timeline: " + "; ".join(problems))

        # Independent, same-total negative to exercise the per-SKU oracle.
        swapped = deepcopy(final)
        controls = [row for row in swapped["catalog"] if row["sku"] in {"KTL-0042-SAGE", "FTR-0007"}]
        first, second = controls
        first["stock"], second["stock"] = second["stock"], first["stock"]
        for row in controls:
            row["lookup_stock"] = row["stock"]
        swapped_problems = snapshot_findings(plan, swapped, "reversed", opening, original)
        require({reason.split(":")[0] for reason in swapped_problems}
                == {"stock KTL-0042-SAGE", "stock FTR-0007", "untouched merchandise"},
                "Equal-total stock swap passed")
        write_json(scratch / "final.json", final)

        report = {
            "status": "pass",
            "fixture": {"sku": plan.sku, "supplier_batch": plan.receipt["batch_id"],
                        "native_order_reference": plan.sale["reference"]},
            "independent_stock_ledger": [
                {"event": "Opening inventory", "movement": plan.opening, "expected": plan.opening},
                {"event": "Supplier receipt", "movement": plan.increment, "expected": plan.opening + plan.increment},
                {"event": "Native sale", "movement": -plan.sale["quantity"], "expected": plan.stock("overlap_complete")},
                {"event": "Supplier-only reversal", "movement": -plan.increment, "expected": plan.stock("reversed")},
            ],
            "opening": opening, "overlap": overlap, "final": final, "naive_probe": naive,
            "observed_events": events,
            "controls": {
                "naive_absolute_write": naive_problems,
                "same_total_swapped_control_skus": swapped_problems,
                "wrong_payload_same_batch": "rejected, full snapshot unchanged",
                "interrupted_import_restart": "existing receipt, no duplicate movement",
                "repeat_reversal": "no second reversal",
                "repeat_order": "same native order and single line",
                "apply_after_reversal": "already reversed, full snapshot unchanged",
            },
            "isolation": lab.isolation | {"peak_memory_bytes": lab.peak_memory_bytes()},
        }
    except (Exception, KeyboardInterrupt) as error:
        report = {"status": "failed", "reason": str(error), "observed_events": events}
        raise
    finally:
        try:
            report["cleanup_verified"] = lab.close()
        except RuntimeError as error:
            report["cleanup_verified"] = False
            report["cleanup_failure"] = str(error)
            raise
        finally:
            report["run_seconds"] = round(time.monotonic() - start, 2)
            write_json(scratch / "result.json", report)
    return report


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plugin", type=Path, required=True)
    parser.add_argument("--scratch", type=Path, required=True, help="Fresh directory in private scratch")
    return parser.parse_args()


if __name__ == "__main__":
    args = arguments()
    verdict = run(args.plugin, args.scratch)
    print(json.dumps({"result": verdict["status"], "seconds": verdict["run_seconds"],
                      "cleanup": verdict["cleanup_verified"]}))

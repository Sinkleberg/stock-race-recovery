# WooCommerce stock recovery under overlap

![WooCommerce stock check. Forty units plus six received minus three sold leaves 43. Reversing the receipt leaves 37.](evidence/cover.png)

A supplier import and a native WooCommerce order reached the same variation in a fictional store. The import added six units, then lost its acknowledgment when the worker was killed after committing. Retrying found the existing receipt. A supplier-only reversal removed those six units while the three-unit order remained intact.

![Verified stock moved from 40 to 46 to 43 to 37. An absolute overwrite incorrectly reported 46 after the sale. The native order remained processing.](evidence/stock-race-recovery.png)

## Five-minute review

1. Follow **KTL-0042-SAND** from 40 opening units to 46 at supplier commit and 43 after the three-unit sale. Reversing the supplier receipt leaves 37. Compare the arithmetic to [the supplier CSV](fixtures/supplier.csv) and [the independent sale fixture](fixtures/sale.json).
2. In [the captured result](evidence/verified.json), find the database wait and compare its primary record with the importer's locked metadata ID. The sale and import have different database connections. The sale's WooCommerce order preserves its ID, one line, three units of native stock reduction, processing status, and $56.25 total.
3. Compare the naive overwrite with the verified overlap snapshot. The order still exists in both, but the naive write sets stock to 46, adding the three sold units back. The fixture unwinds that bad write. A same-total swap between the Sage variation and a separate merchandise item also fails the independent per-SKU checks.
4. Compare the other products and the repeated commands. The Sage variation stays at 17 and the filter at 19. Product IDs, prices, parent relationships and stock lookup rows agree. The conflicted supplier replay adds nothing and the rollback and order replays do not duplicate work.

## Run it locally

Use Python 3.11+ on Windows with Docker Desktop's local Linux engine, the pinned cached WordPress and MariaDB images in [runtime.py](runtime.py), and a local copy of the official WooCommerce 10.4.3 zip. Confirm the archive SHA-256 matches the pinned constant. The runner never pulls a Docker image or fetches a plugin. It uses an internal Docker network with no host ports or host mounts. Run it with a fresh scratch directory outside this checkout.

```powershell
python -B -m unittest -v
python -B run.py --plugin 'E:\local-inputs\woocommerce.10.4.3.zip' --scratch 'E:\scratch\stock-race-001'
```

The run saves the event trace, opening and final snapshots, and result JSON. Both containers and their temporary files are scoped to a unique run label and cleaned up when the CLI finishes or handles an exception. It caps MariaDB at 1 GiB and 0.75 CPU, and WordPress at 1.5 GiB and 1.5 CPUs. To regenerate the visual from a verified result, use Pillow and the bundled renderer with standard Windows fonts.

```powershell
python -B render.py 'E:\scratch\stock-race-001\result.json' 'E:\scratch\stock-race-001\stock-race-recovery.png'
```

## What the test covers

The two fixture writers take the same primary-row lock before calling WooCommerce APIs. MariaDB independently records the waiter, blocker and exact record. The sale then uses WooCommerce's native order-state and stock-reduction APIs with HPOS enabled. The supplier receipt and stock delta commit atomically in InnoDB. Restart checks the receipt by batch and payload hash, and reversal applies the inverse delta under the same row lock.

An earlier fixture attempt let the two writers lock indexes in different orders and MariaDB reported a deadlock. The verified implementation requires both writers to follow the same lock order. This is a narrow positive-stock exercise for one variant, one supplier batch and one native order. It does not claim compatibility with unaffiliated checkout or import writers, third-party inventory plugins, cached production reads, paid checkout, refunds, zero-stock transitions, supplier feed time alignment, or production recovery. All products, amounts and order details are fictional.

## Upwork portfolio copy

My portfolio includes a fictional WooCommerce drill where a supplier import and a three-unit order overlap on the same variation. The drill catches a stale overwrite that adds sold units back and verifies that restarting and reversing the supplier batch preserves the original order. For a staging validation job, I can reconcile stock and order lines by SKU and provide a replay test before a catalog update.

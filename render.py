"""Render the 2400 × 1500 portfolio graphic from a verified fixture run."""
from __future__ import annotations

import argparse
from functools import lru_cache
import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

W, H = 2400, 1500
DARK = "#142923"
GREEN = "#087146"
INK = "#192D27"
MUTED = "#405D52"
PAPER = "#F5F3EA"
WHITE = "#FFFFFF"
MINT = "#DDF3DB"
MOSS = "#C8F36E"
BORDER = "#D8DED4"
RED = "#A92D30"
ROSE = "#FBEAE4"
FONTS = Path("C:/Windows/Fonts")


@lru_cache
def face(size, bold=False, serif=False):
    return ImageFont.truetype(FONTS / ("georgia.ttf" if serif else "segoeuib.ttf" if bold else "segoeui.ttf"), size)


def visual(data, destination):
    if data["status"] != "pass" or not data["cleanup_verified"]:
        raise ValueError("Render only a verified run with confirmed cleanup")
    step = {row["step"]: row for row in data["observed_events"]}
    sku = data["fixture"]["sku"]
    ledger = data["independent_stock_ledger"]
    order, = data["final"]["orders"]
    qty = order["lines"][0]["quantity"]
    increase = ledger[1]["movement"]
    total = "${:.2f}".format(order["total_cents"] / 100)
    naive = next(row["stock"] for row in data["naive_probe"]["catalog"] if row["sku"] == sku)
    controls = {row["sku"]: row["stock"] for row in data["final"]["catalog"]}
    frame = Image.new("RGB", (W, H), PAPER)
    d = ImageDraw.Draw(frame)

    def rounded(box, radius, fill, outline=None):
        d.rounded_rectangle(box, radius=radius, fill=fill, outline=outline, width=3 if outline else 1)

    def text(at, value, size, fill=INK, bold=False, serif=False):
        d.text(at, value, fill=fill, font=face(size, bold, serif), anchor="lt")

    def fit_body(at, value, width, size=34, color=MUTED):
        x, y = at
        words = value.split()
        lines = []
        while words:
            line = words.pop(0)
            while words and d.textlength(line + " " + words[0], font=face(size)) <= width:
                line += " " + words.pop(0)
            lines.append(line)
        for offset, line in enumerate(lines):
            text((x, y + offset * (size + 9)), line, size, color)

    def arrow(x, y):
        d.line((x - 13, y, x + 11, y), fill=GREEN, width=5)
        d.line((x + 2, y - 9, x + 11, y, x + 2, y + 9), fill=GREEN, width=5, joint="curve")

    d.rectangle((0, 0, W, 419), fill=DARK)
    d.rectangle((96, 93, 104, 133), fill=MOSS)
    text((124, 92), "INVENTORY RECOVERY  /  FICTIONAL STORE", 32, MOSS, True)
    text((96, 160), "WooCommerce stock recovery", 105, WHITE, serif=True)
    text((102, 293), "A supplier import and a native sale hit the same variation.", 48, "#DCEAE0")
    rounded((1770, 92, 2304, 153), 30, "#27453A")
    text((1800, 105), sku, 36, WHITE, True)

    cards = [
        ("OPENING STOCK", "Baseline before either write", WHITE),
        ("SUPPLIER RECEIPT", f"Added {increase} units. The importer stopped after commit.", WHITE),
        ("NATIVE SALE", f"The {qty}-unit order reduced the same stock record.", WHITE),
        ("SUPPLIER-ONLY ROLLBACK", f"Reversed {increase} units. The sale stayed in the order ledger.", MINT),
    ]
    for idx, (caption, detail, fill) in enumerate(cards):
        x = 96 + 560 * idx
        y = 470
        rounded((x, y, x + 528, 782), 25, fill, "#ACCEAE" if idx == 3 else BORDER)
        text((x + 30, y + 31), caption, 33, GREEN if idx == 3 else MUTED, True)
        text((x + 25, y + 86), str(ledger[idx]["expected"]), 111, GREEN if idx == 3 else INK, True)
        fit_body((x + 32, y + 211), detail, 464, size=33)
        if idx < 3:
            arrow(x + 544, y + 147)

    left = (96, 832, 1394, 1318)
    right = (1422, 832, 2304, 1318)
    rounded(left, 26, WHITE, BORDER)
    rounded(right, 26, ROSE, "#F0CABE")
    text((133, 870), "Proof the writes overlapped", 55, serif=True)
    text((133, 945), "MariaDB recorded two connections on the same stock row.", 38, MUTED)
    items = [
        ("1", "Import held the variation’s stock record."),
        ("2", "The order worker waited before WooCommerce reduced stock."),
        ("3", "The restarted import found its receipt and added nothing."),
    ]
    for idx, (number, description) in enumerate(items):
        y = 1015 + idx * 61
        rounded((134, y, 179, y + 43), 12, MINT)
        text((147, y + 3), number, 28, GREEN, True)
        text((198, y), description, 34, INK)
    d.line((134, 1210, 1353, 1210), fill=BORDER, width=3)
    text((133, 1240), f"{order['reference']}  ·  {qty} units  ·  {total} USD  ·  processing", 36, GREEN, True)

    text((1460, 870), "Stale overwrite caught", 54, serif=True)
    text((1460, 945), "Same point in the workflow, after both writes", 35, MUTED)
    text((1460, 1015), str(naive), 99, RED, True)
    text((1845, 1015), str(ledger[2]["expected"]), 99, GREEN, True)
    text((1462, 1122), "Naive write", 37, RED, True)
    text((1846, 1122), "Expected", 37, GREEN, True)
    d.line((1460, 1190, 2267, 1190), fill="#E8BEB5", width=3)
    text((1461, 1231), f"The bad write silently adds back {qty} sold units.", 37, INK)

    d.line((96, 1372, 2304, 1372), fill="#BFCFC3", width=3)
    text((96, 1405), f"UNCHANGED  /  Sage variation {controls['KTL-0042-SAGE']} units  ·  Filter {controls['FTR-0007']} units", 34, INK, True)
    text((1820, 1405), "1 order  ·  0 duplicates", 36, GREEN, True)
    assert step["database_wait"]["index"] in {"PRIMARY", "meta_key"}
    frame.save(destination, optimize=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("result", type=Path)
    parser.add_argument("png", type=Path)
    args = parser.parse_args()
    visual(json.loads(args.result.read_text(encoding="utf-8")), args.png)

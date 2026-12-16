"""
Scrape Kalimati Fruits and Vegetable Market wholesale prices.
Source: https://kalimatimarket.gov.np/price

Output: data/vegetables.json
"""
from __future__ import annotations
import re
import sys

from bs4 import BeautifulSoup

from datetime import datetime, timedelta, timezone

from common import fetch, read_json_if_exists, run_with_fallback, write_json
from vegetable_names import english_name, key_of, tidy_unit

# Every known item has its own English name in vegetable_names.py. This shorter list is for a
# new one the market adds: it finds the word for the vegetable, without the variety. Unknown
# items fall through with their Nepali name only — that's fine.
NEPALI_TO_ENGLISH = {
    "गोलभेडा": "Tomato",
    "आलु": "Potato",
    "प्याज": "Onion",
    "गाजर": "Carrot",
    "काउली": "Cauliflower",
    "बन्दा": "Cabbage",
    "मूला": "Radish",
    "भन्टा": "Eggplant",
    "बैगन": "Eggplant",
    "भिण्डी": "Okra",
    "करेला": "Bitter gourd",
    "लौका": "Bottle gourd",
    "फर्सी": "Pumpkin",
    "खुर्सानी": "Chili",
    "अदुवा": "Ginger",
    "लसुन": "Garlic",
    "धनिया": "Coriander",
    "पालुङ्गो": "Spinach",
    "साग": "Greens",
    "मटर": "Peas",
    "कुरिलो": "Asparagus",
    "मशरुम": "Mushroom",
    "च्याउ": "Mushroom",
    "स्याउ": "Apple",
    "केरा": "Banana",
    "सुन्तला": "Orange",
    "अंगुर": "Grapes",
    "अनार": "Pomegranate",
    "आँप": "Mango",
    "नासपाती": "Pear",
    "मेवा": "Papaya",
    "अनानास": "Pineapple",
    "खरबुजा": "Melon",
    "तरबुजा": "Watermelon",
    "नरिवल": "Coconut",
    "निम्बु": "Lemon",
    "कागती": "Lemon",
    "रायो": "Mustard greens",
    "तोफु": "Tofu",
    "गुन्द्रुक": "Gundruk",
}


def _num(s):
    digits = re.sub(r"[^\d.]", "", str(s))
    if not digits:
        return None
    try:
        return float(digits)
    except ValueError:
        return None


def _translate(name_ne: str) -> str | None:
    """The item's own English name, or the word for the vegetable in it."""
    exact = english_name(name_ne)
    if exact:
        return exact
    for key, english in NEPALI_TO_ENGLISH.items():
        if key in name_ne:
            return english
    return None


def from_kalimati():
    html = fetch("https://kalimatimarket.gov.np/price").text
    soup = BeautifulSoup(html, "lxml")

    # Kalimati's page has one main price table. Find the one with the most rows.
    candidate = None
    candidate_rows = 0
    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        if len(rows) > candidate_rows:
            candidate = table
            candidate_rows = len(rows)
    if candidate is None or candidate_rows < 5:
        raise ValueError("could not find price table on Kalimati page")

    items = []
    for row in candidate.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in row.find_all("td")]
        # Expected: [commodity, unit, min, max, avg]
        if len(cells) < 5:
            continue
        name_ne, unit, raw_min, raw_max, raw_avg = cells[0], cells[1], cells[2], cells[3], cells[4]
        if not name_ne:
            continue
        mn, mx, avg = _num(raw_min), _num(raw_max), _num(raw_avg)
        if avg is None:
            continue
        items.append({
            "name_ne": name_ne,
            "name_en": _translate(name_ne),
            "unit": tidy_unit(unit),
            "min": mn,
            "max": mx,
            "avg": avg,
        })

    if not items:
        raise ValueError("price table parsed 0 items")

    return {
        "currency": "NPR",
        "unit_default": "per kg",
        "count": len(items),
        "items": items,
    }


def nepal_date(iso=None):
    """The date in Nepal, of now or of a UTC time like 2026-12-16T13:04:14Z."""
    t = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ") if iso else datetime.now(timezone.utc)
    return (t + timedelta(hours=5, minutes=45)).strftime("%Y-%m-%d")


def add_changes(payload, old, today):
    """Give each item the average of the day before (`prev`), so the app can show what went
    up or down.

    The page is read several times a day and the market changes its list once a day, so the
    same list keeps its earlier prices, and a list corrected during the day is still compared
    with the day before.
    """
    now = {key_of(i["name_ne"]): i["avg"] for i in payload["items"]}
    old_items = {key_of(i["name_ne"]): i for i in (old or {}).get("items") or []}
    was = {k: i["avg"] for k, i in old_items.items()}
    old_date = (old or {}).get("price_date") or (
        nepal_date(old["updated_at"]) if (old or {}).get("updated_at") else None)

    if not was or not old_date:
        payload["price_date"], payload["prev_date"], prev = today, None, {}
    elif now == was or old_date == today:
        payload["price_date"], payload["prev_date"] = old_date, old.get("prev_date")
        prev = {k: i["prev"] for k, i in old_items.items() if i.get("prev") is not None}
    else:
        payload["price_date"], payload["prev_date"], prev = today, old_date, was

    for i in payload["items"]:
        before = prev.get(key_of(i["name_ne"]))
        if before is not None:
            i["prev"] = before
    return payload


def main():
    old = read_json_if_exists("vegetables.json")
    payload = run_with_fallback("vegetables", [
        ("Kalimati Market", from_kalimati),
    ])
    add_changes(payload, old, nepal_date())
    write_json("vegetables.json", payload)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"[error] {exc}", file=sys.stderr)
        sys.exit(1)

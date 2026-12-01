import csv
import re
import json
import unicodedata
from pathlib import Path
from collections import defaultdict, Counter
from difflib import SequenceMatcher

ROOT = Path(__file__).resolve().parent.parent
PROCESSED = ROOT / "data" / "processed"
REPORTS = ROOT / "data" / "reports"

INPUT = PROCESSED / "deduplicated_leads.csv"
OUTPUT = PROCESSED / "resolved_leads.csv"

def normalize(value):
    value = unicodedata.normalize("NFKD", value or "")
    value = value.encode("ascii", "ignore").decode().lower()
    return " ".join(re.findall(r"[a-z0-9]+", value))

def normalize_name(value):
    value = normalize(value)
    return " ".join(
        word for word in value.split()
        if word not in {"llc", "pllc", "pc", "pa", "inc", "corp", "ltd"}
    )

def normalize_address(value):
    replacements = {
        "street": "st",
        "avenue": "ave",
        "boulevard": "blvd",
        "road": "rd",
        "drive": "dr",
        "lane": "ln",
        "suite": "ste",
        "north": "n",
        "south": "s",
        "east": "e",
        "west": "w"
    }

    return " ".join(
        replacements.get(word, word)
        for word in normalize(value).split()
    )

def similarity(a, b):
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()

def has_google(row):
    return "Google Maps" in row["source"]

with INPUT.open(encoding="utf-8-sig", newline="") as f:
    reader = csv.DictReader(f)
    fields = reader.fieldnames
    rows = list(reader)

phone_index = defaultdict(list)
address_index = defaultdict(list)

for i, row in enumerate(rows):
    phone = re.sub(r"\D", "", row["phone"])
    address = normalize_address(row["address"])
    zipcode = row["zip"]
    state = row["state"]

    if phone and zipcode and state:
        phone_index[(phone, zipcode, state)].append(i)

    if address and zipcode and state:
        address_index[(address, zipcode, state)].append(i)

candidates = set()

for index in (phone_index, address_index):
    for group in index.values():
        if len(group) < 2:
            continue

        for position, a in enumerate(group):
            for b in group[position + 1:]:
                candidates.add((min(a, b), max(a, b)))

removed = set()
matches = []
manual_review = []
stats = Counter()

stats["input_records"] = len(rows)

strong_pairs = []
degrees = Counter()

for i, j in sorted(candidates):
    a, b = rows[i], rows[j]

    name_score = similarity(
        normalize_name(a["company_name"]),
        normalize_name(b["company_name"])
    )

    same_phone = bool(
        a["phone"] and a["phone"] == b["phone"]
    )

    same_address = bool(
        a["address"]
        and normalize_address(a["address"])
        == normalize_address(b["address"])
    )

    cross_source = has_google(a) != has_google(b)

    # Require supporting name similarity to avoid
    # merging different practices in shared offices.
    strong = (
        same_phone
        and same_address
        and name_score >= 0.85
        and not (has_google(a) and has_google(b))
    )

    details = {
        "name_a": a["company_name"],
        "name_b": b["company_name"],
        "source_a": a["source"],
        "source_b": b["source"],
        "address_a": a["address"],
        "address_b": b["address"],
        "phone_a": a["phone"],
        "phone_b": b["phone"],
        "npi_a": a["npi"],
        "npi_b": b["npi"],
        "place_id_a": a["place_id"],
        "place_id_b": b["place_id"],
        "name_similarity": round(name_score, 3),
        "cross_source": cross_source
    }

    if strong:
        strong_pairs.append((i, j, details))
        degrees[i] += 1
        degrees[j] += 1
    elif same_address or cross_source:
        details["reason"] = "requires_verification"
        manual_review.append(details)

for i, j, details in strong_pairs:
    # Avoid ambiguous multi-record merges.
    if degrees[i] != 1 or degrees[j] != 1:
        details["reason"] = "multiple_matching_records"
        manual_review.append(details)
        continue

    if i in removed or j in removed:
        continue

    a, b = rows[i], rows[j]

    if has_google(b) and not has_google(a):
        keep, drop = j, i
    else:
        keep, drop = i, j

    primary = rows[keep]
    secondary = rows[drop]

    if details["cross_source"]:
        primary["source"] = "Google Maps + NPPES"
        stats["additional_cross_source_matches"] += 1
    else:
        stats["additional_within_source_matches"] += 1

    for field in fields:
        if not primary[field]:
            primary[field] = secondary[field]

    removed.add(drop)
    details["reason"] = "phone_address_name_match"
    matches.append(details)

result = [
    row for i, row in enumerate(rows)
    if i not in removed
]

with OUTPUT.open("w", encoding="utf-8", newline="") as f:
    writer = csv.DictWriter(f, fieldnames=fields)
    writer.writeheader()
    writer.writerows(result)

audit_fields = [
    "name_a", "name_b", "source_a", "source_b",
    "address_a", "address_b", "phone_a", "phone_b",
    "npi_a", "npi_b", "place_id_a", "place_id_b",
    "name_similarity", "cross_source", "reason"
]

for filename, records in [
    ("additional_confirmed_matches.csv", matches),
    ("advanced_manual_review.csv", manual_review),
    ("cross_source_manual_review.csv", [
        r for r in manual_review if r["cross_source"]
    ])
]:
    with (REPORTS / filename).open(
        "w", encoding="utf-8", newline=""
    ) as f:
        writer = csv.DictWriter(f, fieldnames=audit_fields)
        writer.writeheader()
        writer.writerows(records)

stats["additional_duplicates_removed"] = len(removed)
stats["remaining_records"] = len(result)
stats["manual_review_pairs"] = len(manual_review)
stats["cross_source_manual_review_pairs"] = sum(
    1 for row in manual_review if row["cross_source"]
)

report = {
    "statistics": dict(stats),
    "source_distribution": dict(
        Counter(row["source"] for row in result)
    )
}

with (REPORTS / "advanced_deduplication_report.json").open(
    "w", encoding="utf-8"
) as f:
    json.dump(report, f, indent=2)

print("\n========== ADVANCED DEDUPLICATION COMPLETE ==========")
print(json.dumps(report, indent=2))

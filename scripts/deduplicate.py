import csv
import re
import json
import unicodedata
from pathlib import Path
from collections import defaultdict, Counter

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "data" / "raw"
PROCESSED = ROOT / "data" / "processed"
REPORTS = ROOT / "data" / "reports"

PROCESSED.mkdir(parents=True, exist_ok=True)
REPORTS.mkdir(parents=True, exist_ok=True)

STATE_MAP = {
    "CALIFORNIA": "CA",
    "TEXAS": "TX",
    "FLORIDA": "FL",
    "NEW YORK": "NY",
    "ILLINOIS": "IL",
    "PENNSYLVANIA": "PA"
}

def normalize(value):
    value = unicodedata.normalize("NFKD", str(value or ""))
    value = value.encode("ascii", "ignore").decode().lower()
    return " ".join(re.findall(r"[a-z0-9]+", value))

def norm_name(value):
    value = normalize(value)
    return re.sub(
        r"\b(llc|pllc|inc|corp|pc|pa|ltd)\b",
        "", value
    ).strip()

def norm_address(value):
    value = normalize(value)
    replacements = {
        "street": "st", "avenue": "ave",
        "road": "rd", "boulevard": "blvd",
        "drive": "dr", "lane": "ln",
        "suite": "ste", "highway": "hwy",
        "north": "n", "south": "s",
        "east": "e", "west": "w"
    }
    return " ".join(
        replacements.get(word, word)
        for word in value.split()
    )

def norm_phone(value):
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits if len(digits) == 10 else ""

def norm_zip(value):
    match = re.match(r"\d{5}", str(value or "").strip())
    return match.group() if match else ""

def norm_state(value):
    value = str(value or "").strip().upper()
    return STATE_MAP.get(value, value)

def load_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))

google = load_csv(RAW / "google_maps.csv")
nppes = load_csv(RAW / "nppes_dental_practices.csv")

stats = Counter()
stats["google_input"] = len(google)
stats["nppes_input"] = len(nppes)

records = []
matches = []
review_queue = []

seen_ids = {}
indexes = defaultdict(set)

def keys(row):
    name = norm_name(row["company_name"])
    address = norm_address(row["address"])
    phone = norm_phone(row["phone"])
    zip_code = norm_zip(row["zip"])
    state = norm_state(row["state"])

    result = []

    if name and address and zip_code and state:
        result.append(("name_address", name, address, zip_code, state))

    if phone and zip_code and state:
        result.append(("phone_zip", phone, zip_code, state))

    if name and zip_code and state:
        result.append(("name_zip", name, zip_code, state))

    return result

def add_record(row):
    index = len(records)
    records.append(row)

    for key in keys(row):
        indexes[key].add(index)

    return index

def process(row, source, identifier):
    id_key = (source, identifier)

    if identifier and id_key in seen_ids:
        stats["duplicate_source_ids"] += 1
        return

    strong = set()
    possible = set()

    for key in keys(row):
        candidates = indexes.get(key, set())

        if key[0] == "name_address":
            strong.update(candidates)
        else:
            possible.update(candidates)

    # Only exact normalized name + address matches
    # are merged automatically.
    if len(strong) == 1:
        index = next(iter(strong))
        existing = records[index]

        matches.append({
            "existing_name": existing["company_name"],
            "incoming_name": row["company_name"],
            "existing_source": existing["source"],
            "incoming_source": source,
            "match_rule": "normalized_name_address_zip_state",
            "npi": row["npi"],
            "place_id": existing["place_id"] or row["place_id"]
        })

        if source not in existing["source"].split(" + "):
            existing["source"] = "Google Maps + NPPES"
            stats["cross_source_matches"] += 1
        else:
            stats["within_source_matches"] += 1

        for field in ["npi", "place_id", "phone", "website",
                      "domain", "rating", "reviews_count"]:
            if not existing[field]:
                existing[field] = row[field]

        if identifier:
            seen_ids[id_key] = index

        return

    # Ambiguous matches are retained for manual review.
    candidates = strong | possible

    for index in sorted(candidates):
        existing = records[index]
        review_queue.append({
            "existing_name": existing["company_name"],
            "incoming_name": row["company_name"],
            "existing_address": existing["address"],
            "incoming_address": row["address"],
            "existing_source": existing["source"],
            "incoming_source": source,
            "existing_place_id": existing["place_id"],
            "incoming_npi": row["npi"],
            "reason": "possible_duplicate"
        })

    index = add_record(row)

    if identifier:
        seen_ids[id_key] = index

for g in google:
    row = {
        "company_name": g.get("title", ""),
        "address": g.get("street", ""),
        "city": g.get("city", ""),
        "state": norm_state(g.get("state")),
        "zip": norm_zip(g.get("postalCode")),
        "phone": norm_phone(
            g.get("phoneUnformatted") or g.get("phone")
        ),
        "website": g.get("website", ""),
        "domain": g.get("domain", ""),
        "rating": g.get("totalScore") or g.get("rating", ""),
        "reviews_count": g.get("reviewsCount", ""),
        "place_id": g.get("placeId", ""),
        "npi": "",
        "category": g.get("categoryName", ""),
        "permanently_closed": g.get("permanentlyClosed", ""),
        "temporarily_closed": g.get("temporarilyClosed", ""),
        "source": "Google Maps"
    }

    process(row, "Google Maps", row["place_id"])

for n in nppes:
    row = {
        "company_name": n.get("company_name", ""),
        "address": " ".join(
            filter(None, [n.get("address"), n.get("address_2")])
        ),
        "city": n.get("city", ""),
        "state": norm_state(n.get("state")),
        "zip": norm_zip(n.get("zip")),
        "phone": norm_phone(n.get("phone")),
        "website": "",
        "domain": "",
        "rating": "",
        "reviews_count": "",
        "place_id": "",
        "npi": n.get("npi", ""),
        "category": "",
        "permanently_closed": "",
        "temporarily_closed": "",
        "source": "NPPES"
    }

    process(row, "NPPES", row["npi"])

def save_csv(path, rows, fields):
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)

save_csv(
    PROCESSED / "deduplicated_leads.csv",
    records,
    list(records[0].keys())
)

save_csv(
    REPORTS / "confirmed_matches.csv",
    matches,
    ["existing_name", "incoming_name", "existing_source",
     "incoming_source", "match_rule", "npi", "place_id"]
)

save_csv(
    REPORTS / "possible_duplicates.csv",
    review_queue,
    ["existing_name", "incoming_name", "existing_address",
     "incoming_address", "existing_source", "incoming_source",
     "existing_place_id", "incoming_npi", "reason"]
)

stats["total_input"] = len(google) + len(nppes)
stats["total_output"] = len(records)
stats["total_removed"] = stats["total_input"] - len(records)
stats["possible_duplicate_pairs"] = len(review_queue)

report = {
    "statistics": dict(stats),
    "source_distribution": dict(
        Counter(row["source"] for row in records)
    )
}

with (REPORTS / "deduplication_report.json").open("w") as f:
    json.dump(report, f, indent=2)

print("\n========== DEDUPLICATION COMPLETE ==========")
print(json.dumps(report, indent=2))

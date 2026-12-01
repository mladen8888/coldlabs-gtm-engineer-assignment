import csv
import re
import json
from pathlib import Path
from collections import Counter, defaultdict
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
PROCESSED = ROOT / "data" / "processed"
REPORTS = ROOT / "data" / "reports"

INPUT = PROCESSED / "resolved_leads.csv"

TARGET_STATES = {"CA", "TX", "FL", "NY", "IL", "PA"}

# Brand indicators for ownership verification.
# A name match alone is not proof of DSO affiliation.
CHAIN_BRANDS = [
    "aspen dental",
    "heartland dental",
    "western dental",
    "brident dental",
    "gentle dental",
    "west coast dental",
    "ideal dental",
    "great expressions",
    "dental dreams",
    "affordable dentures",
    "clear choice",
    "clearchoice",
    "smile brands",
    "pacific dental services",
    "pds health",
    "dental care alliance",
    "sagemax",
    "sage dental",
    "sonrava health",
    "benevis",
    "dental365",
    "mint dentistry",
    "dentalworks",
    "tend dental"
]

NON_CLINICAL_KEYWORDS = [
    "dental laboratory",
    "dental lab",
    "dental supply",
    "dental equipment",
    "dental insurance",
    "dental school",
    "dental training",
    "dental marketing",
    "dental staffing",
    "dental association"
]

CLINICAL_KEYWORDS = [
    "dentist",
    "dentistry",
    "dental clinic",
    "dental practice",
    "dental center",
    "dental care",
    "dental office",
    "orthodont",
    "endodont",
    "periodont",
    "prosthodont",
    "oral surgeon",
    "oral surgery",
    "dental implant"
]

SHARED_HOSTS = {
    "facebook.com",
    "instagram.com",
    "yelp.com",
    "healthgrades.com",
    "zocdoc.com",
    "google.com",
    "maps.google.com",
    "linktr.ee"
}

def normalize(value):
    return " ".join(
        re.findall(r"[a-z0-9]+", str(value or "").lower())
    )

def is_true(value):
    return str(value).strip().lower() in {
        "true", "1", "yes"
    }

def get_domain(value):
    value = str(value or "").strip().lower()

    if not value:
        return ""

    if "://" not in value:
        value = "https://" + value

    try:
        host = urlsplit(value).hostname or ""
    except ValueError:
        return ""

    return host.removeprefix("www.").rstrip(".")

def parse_rating(value):
    try:
        return float(value)
    except (ValueError, TypeError):
        return None

def write_csv(path, rows, fields):
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)

with INPUT.open(encoding="utf-8-sig", newline="") as f:
    reader = csv.DictReader(f)
    rows = list(reader)
    original_fields = reader.fieldnames

# Observed locations are a lower bound,
# not a verified nationwide location count.
domain_locations = defaultdict(set)

for row in rows:
    domain = get_domain(
        row.get("website") or row.get("domain")
    )

    address = normalize(row.get("address"))
    state = row.get("state", "").strip().upper()
    zipcode = row.get("zip", "").strip()

    if (
        domain
        and domain not in SHARED_HOSTS
        and address
        and state
        and zipcode
    ):
        domain_locations[domain].add(
            (address, state, zipcode)
        )

results = []
stats = Counter()
rejection_reasons = Counter()
verification_reasons = Counter()
enrichment_reasons = Counter()

for row in rows:
    reject = []
    verify = []
    enrich = []

    name = normalize(row.get("company_name"))
    category = normalize(row.get("category"))
    combined = f"{name} {category}"

    source = row.get("source", "")
    state = row.get("state", "").strip().upper()

    domain = get_domain(
        row.get("website") or row.get("domain")
    )

    rating = parse_rating(row.get("rating"))

    observed_locations = len(
        domain_locations.get(domain, set())
    )

    # Geography
    if not state:
        enrich.append("missing_state")
    elif state not in TARGET_STATES:
        reject.append("outside_target_geography")

    # Business identity
    if not name:
        enrich.append("missing_company_name")

    # Business status
    if is_true(row.get("permanently_closed")):
        reject.append("permanently_closed")
    elif is_true(row.get("temporarily_closed")):
        reject.append("temporarily_closed")

    # Website
    if not domain:
        enrich.append("website_not_found")
    elif any(
        domain == host or domain.endswith("." + host)
        for host in SHARED_HOSTS
    ):
        enrich.append("no_confirmed_company_website")

    # Potential chain / DSO affiliation
    # Word-boundary match (substring matching flagged e.g.
    # "attend dental" as "tend dental").
    brand_matches = [
        brand for brand in CHAIN_BRANDS
        if f" {normalize(brand)} " in f" {combined} "
    ]

    if brand_matches:
        verify.append("potential_chain_or_dso")

    # Multiple locations
    if observed_locations > 3:
        verify.append("more_than_3_observed_locations")

    # Industry relevance
    if any(
        keyword in combined
        for keyword in NON_CLINICAL_KEYWORDS
    ):
        verify.append("potential_non_clinical_business")

    if "Google Maps" in source:
        if not any(
            keyword in combined
            for keyword in CLINICAL_KEYWORDS
        ):
            verify.append("uncertain_dental_category")

    # NPPES records need Google Maps verification.
    if source == "NPPES":
        enrich.append("google_listing_not_verified")

    # Keep rating eligibility separate from qualification.
    if rating is None:
        rating_status = "unknown"
    elif rating < 4.0:
        rating_status = "below_4"
    else:
        rating_status = "4_or_above"

    # Assign a single screening status.
    if reject:
        status = "rejected"
    elif enrich:
        status = "needs_enrichment"
    elif verify:
        status = "needs_verification"
    else:
        status = "screened"

    stats[status] += 1
    rejection_reasons.update(reject)
    verification_reasons.update(verify)
    enrichment_reasons.update(enrich)

    result = dict(row)

    result.update({
        "normalized_domain": domain,
        "observed_locations": observed_locations,
        "chain_brand_matches": "; ".join(brand_matches),
        "qualification_status": status,
        "rejection_reasons": "; ".join(reject),
        "verification_reasons": "; ".join(verify),
        "enrichment_reasons": "; ".join(enrich),
        "rating_status": rating_status,
        "ownership_verified": "no",
        "website_verified": "no",
        "location_count_verified": "no",
        "duplicate_status_verified": "no"
    })

    results.append(result)

extra_fields = [
    "normalized_domain",
    "observed_locations",
    "chain_brand_matches",
    "qualification_status",
    "rejection_reasons",
    "verification_reasons",
    "enrichment_reasons",
    "rating_status",
    "ownership_verified",
    "website_verified",
    "location_count_verified",
    "duplicate_status_verified"
]

fields = list(original_fields) + extra_fields

write_csv(
    PROCESSED / "qualification_results.csv",
    results,
    fields
)

outputs = {
    "screened_candidates.csv": "screened",
    "rejected_leads.csv": "rejected",
    "verification_queue.csv": "needs_verification",
    "enrichment_queue.csv": "needs_enrichment"
}

for filename, status in outputs.items():
    selected = [
        row for row in results
        if row["qualification_status"] == status
    ]

    write_csv(
        PROCESSED / filename,
        selected,
        fields
    )

priority_candidates = [
    row for row in results
    if row["qualification_status"] == "screened"
    and row["rating_status"] == "below_4"
]

priority_candidates.sort(
    key=lambda row: (
        row["source"] != "Google Maps + NPPES",
        parse_rating(row["rating"]) or 4.0
    )
)

write_csv(
    PROCESSED / "priority_candidates.csv",
    priority_candidates,
    fields
)

report = {
    "input_records": len(rows),
    "screening_status": dict(stats),
    "rejection_reasons": dict(rejection_reasons),
    "verification_flags": dict(verification_reasons),
    "missing_data_reasons": dict(enrichment_reasons),
    "priority_candidates": len(priority_candidates),
    "fully_verified_practices": 0,
    "rating_distribution": dict(
        Counter(row["rating_status"] for row in results)
    ),
    "source_distribution": dict(
        Counter(row["source"] for row in results)
    )
}

with (REPORTS / "qualification_report.json").open(
    "w", encoding="utf-8"
) as f:
    json.dump(report, f, indent=2)

print("\n========== QUALIFICATION SCREENING COMPLETE ==========")
print(json.dumps(report, indent=2))

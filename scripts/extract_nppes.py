import csv
from pathlib import Path
from collections import Counter
from datetime import datetime

TARGET_STATES = {"CA", "TX", "FL", "NY", "IL", "PA"}

US_STATES = set("""
AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY
LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND
OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC
""".split())

downloads = Path.home() / "Downloads"
output_dir = Path.home() / "Desktop" / "ColdLabs_GTM"

files = [
    p for p in downloads.rglob("npidata_pfile_*.csv")
    if "fileheader" not in p.name
]

if not files:
    raise SystemExit("ERROR: NPPES CSV not found in Downloads.")

source = max(files, key=lambda p: p.stat().st_size)
output = output_dir / "nppes_dental_practices.csv"

print(f"Input: {source}")
print("Processing NPPES database...", flush=True)

stats = Counter()
states = Counter()

def active_npi(row):
    deactivated = row.get("NPI Deactivation Date", "").strip()
    reactivated = row.get("NPI Reactivation Date", "").strip()

    if not deactivated:
        return True
    if not reactivated:
        return False

    try:
        return (
            datetime.strptime(reactivated, "%m/%d/%Y")
            > datetime.strptime(deactivated, "%m/%d/%Y")
        )
    except ValueError:
        return False

fields = [
    "npi", "company_name", "address", "address_2",
    "city", "state", "zip", "phone",
    "taxonomy_codes", "source"
]

with source.open("r", encoding="utf-8-sig", newline="") as f, \
     output.open("w", encoding="utf-8", newline="") as out:

    reader = csv.DictReader(f)
    writer = csv.DictWriter(out, fieldnames=fields)
    writer.writeheader()

    required = {
        "NPI",
        "Entity Type Code",
        "Provider Organization Name (Legal Business Name)",
        "Provider Business Practice Location Address State Name",
        "NPI Deactivation Date",
        "NPI Reactivation Date",
        "Healthcare Provider Taxonomy Code_1"
    }

    missing = required - set(reader.fieldnames or [])
    if missing:
        raise SystemExit(f"Missing columns: {missing}")

    for row in reader:
        stats["total_records"] += 1

        if stats["total_records"] % 500000 == 0:
            print(
                f"Processed: {stats['total_records']:,} | "
                f"US dental organizations: {stats['national']:,}",
                flush=True
            )

        if row.get("Entity Type Code") != "2":
            continue

        if not active_npi(row):
            continue

        taxonomies = [
            row.get(f"Healthcare Provider Taxonomy Code_{i}", "")
            .strip().upper()
            for i in range(1, 16)
        ]

        dental_codes = [
            code for code in taxonomies
            if code.startswith("1223") or code == "261QD0000X"
        ]

        if not dental_codes:
            continue

        country = row.get(
            "Provider Business Practice Location Address Country Code (If outside U.S.)",
            ""
        ).strip().upper()

        state = row.get(
            "Provider Business Practice Location Address State Name", ""
        ).strip().upper()

        if country not in {"", "US"} or state not in US_STATES:
            continue

        stats["national"] += 1
        states[state] += 1

        if state not in TARGET_STATES:
            continue

        stats["target_states"] += 1

        writer.writerow({
            "npi": row.get("NPI", ""),
            "company_name": row.get(
                "Provider Organization Name (Legal Business Name)", ""
            ),
            "address": row.get(
                "Provider First Line Business Practice Location Address", ""
            ),
            "address_2": row.get(
                "Provider Second Line Business Practice Location Address", ""
            ),
            "city": row.get(
                "Provider Business Practice Location Address City Name", ""
            ),
            "state": state,
            "zip": row.get(
                "Provider Business Practice Location Address Postal Code", ""
            )[:5],
            "phone": row.get(
                "Provider Business Practice Location Address Telephone Number", ""
            ),
            "taxonomy_codes": "; ".join(sorted(set(dental_codes))),
            "source": "NPPES"
        })

print("\n========== EXTRACTION COMPLETE ==========")
print(f"Total NPPES records: {stats['total_records']:,}")
print(f"US dental organizations: {stats['national']:,}")
print(f"Target states records: {stats['target_states']:,}")

print("\nTarget state breakdown:")
for state in sorted(TARGET_STATES):
    print(f"{state}: {states[state]:,}")

print(f"\nOutput: {output}")

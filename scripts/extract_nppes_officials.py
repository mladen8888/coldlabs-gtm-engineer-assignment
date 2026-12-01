"""Selective NPPES enrichment: authorized official + DBA name per org NPI.

Streams the local NPPES bulk file once (no network) and keeps only the NPIs
already present in data/raw/nppes_dental_practices.csv. The authorized
official (name, title, credential) of a dental organization NPI is public
ownership/management evidence: e.g. "Hyeong Kim, DDS — Owner".

Usage: python scripts/extract_nppes_officials.py [path/to/npidata_pfile_*.csv]
"""

import csv
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NPPES_SUBSET = ROOT / "data" / "raw" / "nppes_dental_practices.csv"
OUTPUT = ROOT / "data" / "processed" / "nppes_authorized_officials.csv"

FIELDS = {
    "NPI": "npi",
    "Provider Organization Name (Legal Business Name)": "legal_name",
    "Provider Other Organization Name": "other_org_name",
    "Provider Other Organization Name Type Code": "other_org_name_type",
    "Authorized Official Name Prefix Text": "official_prefix",
    "Authorized Official First Name": "official_first",
    "Authorized Official Middle Name": "official_middle",
    "Authorized Official Last Name": "official_last",
    "Authorized Official Credential Text": "official_credential",
    "Authorized Official Title or Position": "official_title",
    "Provider Enumeration Date": "enumeration_date",
    "Last Update Date": "last_update",
}


def main():
    if len(sys.argv) > 1:
        source = Path(sys.argv[1])
    else:
        files = [p for p in (Path.home() / "Downloads").rglob("npidata_pfile_*.csv")
                 if "fileheader" not in p.name]
        if not files:
            raise SystemExit("NPPES bulk file not found; pass its path as an argument.")
        source = max(files, key=lambda p: p.stat().st_size)

    with NPPES_SUBSET.open(encoding="utf-8-sig", newline="") as f:
        wanted = {r["npi"] for r in csv.DictReader(f)}
    print(f"Source: {source}\nTarget NPIs: {len(wanted):,}", flush=True)

    found = 0
    with source.open(encoding="utf-8-sig", newline="") as f, \
            OUTPUT.open("w", encoding="utf-8", newline="") as out:
        reader = csv.DictReader(f)
        writer = csv.DictWriter(out, fieldnames=list(FIELDS.values()))
        writer.writeheader()
        for i, row in enumerate(reader, 1):
            if row["NPI"] in wanted:
                writer.writerow({v: row.get(k, "") for k, v in FIELDS.items()})
                found += 1
            if i % 1_000_000 == 0:
                print(f"  scanned {i:,} | matched {found:,}", flush=True)
    print(f"Wrote {found:,} rows -> {OUTPUT}")


if __name__ == "__main__":
    main()

"""Part 3 tests: name/domain cleaning rules + invariants on the enrichment outputs.

Run:  python tests/test_enrichment.py   (or pytest; after scripts/enrich_leads.py)
"""

import csv
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from common import registered_domain  # noqa: E402
from enrich_leads import (  # noqa: E402
    CLEAN_COLUMNS, LEGAL_SUFFIX_RE, clean_zip, linkedin_candidates, rule_clean,
)

PROCESSED = ROOT / "data" / "processed"
REPORTS = ROOT / "data" / "reports"


def read(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


# ------------------------------------------------------------ unit tests
def test_rule_clean_assignment_examples():
    assert rule_clean("Bright Smiles Family Dentistry, LLC | Best Dentist in Austin TX",
                      "Austin")[0] == "Bright Smiles Family Dentistry"
    assert rule_clean("DDS DENTAL CENTER", "Jacksonville")[0] == "DDS Dental Center"
    assert rule_clean("Flagler Dental Care LLC", "Miami")[0] == "Flagler Dental Care"
    assert rule_clean("Blue Bay Dental, PC", "Flushing")[0] == "Blue Bay Dental"


def test_rule_clean_tails_and_punctuation():
    assert rule_clean("Sandy Dental P.C..", "San Jose")[0] == "Sandy Dental"
    assert rule_clean("Zolotar Dental care.", "Brooklyn")[0] == "Zolotar Dental Care"
    assert rule_clean("Yurovsky Dental In Philadelphia", "Philadelphia")[0] == "Yurovsky Dental"
    assert rule_clean("City Dental Care PLLC - Polski Dentysta Ridgewood NY",
                      "Ridgewood")[0] == "City Dental Care"
    assert rule_clean("Park South Dental: Lam Phillip H DMD", "Bronx")[0] == "Park South Dental"
    assert rule_clean("At Home Dental (Elmhurst) | Dr. Kai D. Mai, DDS",
                      "Flushing")[0] == "At Home Dental"


def test_rule_clean_preserves_identity():
    # city that is part of the brand must stay
    assert rule_clean("Family Dental Care of Honeoye", "Honeoye")[0] == \
        "Family Dental Care of Honeoye"
    # dotted degree abbreviations are not trailing junk
    assert rule_clean("James A. Donnel, D.D.S.", "San Antonio")[0] == "James A. Donnel, D.D.S."
    assert rule_clean("Colleen M. Gordon, DDS.", "Rochester")[0] == "Colleen M. Gordon, DDS"


def test_domain_normalization_is_psl_aware():
    assert registered_domain("https://www.coronadodentalgroup.com/?utm_source=google") == \
        "coronadodentalgroup.com"
    assert registered_domain("https://familysmiledentalcenters.com/doctor/dr-x/#a") == \
        "familysmiledentalcenters.com"
    assert registered_domain("http://shop.example.co.uk/path") == "example.co.uk"
    assert registered_domain("http://gpdental.nyc/") == "gpdental.nyc"


def test_zip_preserves_leading_zeros():
    assert clean_zip("2134") == "02134"
    assert clean_zip("02134-1234") == "02134"
    assert clean_zip("") == ""


def test_linkedin_only_matching_company_pages():
    ev = {"linkedin": [
        ["https://www.linkedin.com/company/webdevops-pvt-ltd/", "https://x.com/"],
        ["https://www.linkedin.com/in/thai-k-la-b77b3868", "https://x.com/"],
        ["https://www.linkedin.com/company/colonial-dental-care/", "https://x.com/"],
    ]}
    verified, rejected = linkedin_candidates(ev, "Colonial Dental Care",
                                             "colonialdentalcare.com")
    assert list(verified) == ["https://www.linkedin.com/company/colonial-dental-care"]
    assert any(r.startswith("personal_profile") for r in rejected)
    assert any(r.startswith("unrelated_company_page") for r in rejected)


# ------------------------------------------------------- deliverable checks
def test_clean_output_contract():
    rows = read(PROCESSED / "cleaned_enriched_leads.csv")
    assert rows and list(rows[0].keys()) == CLEAN_COLUMNS
    qualified = read(PROCESSED / "qualified_leads.csv")
    assert len(rows) == len(qualified)                      # nobody dropped
    assert len({r["domain"] for r in rows}) == len(rows)
    for r in rows:
        assert r["company_name"] and not LEGAL_SUFFIX_RE.search(r["company_name"])
        assert "|" not in r["company_name"]
        assert re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", r["domain"])
        assert not r["domain"].startswith("www.")
        assert r["linkedin_url"] == "" or re.fullmatch(
            r"https://www\.linkedin\.com/company/[a-z0-9\-_%]+", r["linkedin_url"])
        assert re.fullmatch(r"\d{5}", r["zip"])
        assert r["state"] in {"CA", "TX", "FL", "NY", "IL", "PA"}
        assert float(r["google_rating"]) < 4.0
        assert r["source"] in {"Google Maps", "NPPES", "Google Maps + NPPES"}


def test_audit_traceability_and_source_preserved():
    audit = read(PROCESSED / "enrichment_audit.csv")
    qualified = {r["place_id"]: r for r in read(PROCESSED / "qualified_leads.csv")}
    assert {a["place_id"] for a in audit} == set(qualified)
    for a in audit:
        q = qualified[a["place_id"]]
        assert a["original_company_name"] == q["company_name"]
        assert a["original_website"] == q["website"]
        assert a["source"] == q["source"]
        assert a["qualification_status"] == "qualified"
        if a["linkedin_url"]:
            assert a["linkedin_status"] == "verified_official_website_link"
            assert a["linkedin_evidence_url"]
        if a["name_method"] == "website_brand_resolution":
            assert a["name_evidence_url"]                   # no invented names


def test_report_reconciles():
    rep = json.loads((REPORTS / "enrichment_report.json").read_text())
    n = rep["output_record_count"]
    assert rep["input_record_count"] == n
    assert rep["company_names"]["modified"] + rep["company_names"]["unchanged"] == n
    assert rep["linkedin"]["verified_company_pages"] + rep["linkedin"]["left_blank"] == n
    assert sum(rep["source_distribution"].values()) == n
    assert sum(rep["rating_distribution"]["buckets"].values()) == n
    assert rep["validation"]["all_passed"]
    assert rep["api_calls_and_costs"]["paid_api_calls"] == 0


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)

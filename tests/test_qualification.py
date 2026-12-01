"""Unit tests for qualification helpers and invariant checks on deliverables.

Run:  python -m pytest -q tests/   (or: python tests/test_qualification.py)
"""

import csv
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from common import (  # noqa: E402
    address_key, is_shared_host, match_brands, norm_phone, registered_domain,
)

PROCESSED = ROOT / "data" / "processed"
REPORTS = ROOT / "data" / "reports"


def read(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


# ------------------------------------------------------------ unit tests
def test_address_key_is_format_robust():
    assert address_key("131-11 Rockaway Blvd", "11420") == address_key("13111 ROCKAWAY BLVD", "11420")
    assert address_key("150 4th Ave", "11217") == address_key("150 FOUTH AVE", "11217")
    assert address_key("7029 N Ingram Ave Ste 105", "93711") == address_key("7029 N INGRAM AVE #105", "93711")
    assert address_key("", "11217") == ""


def test_phone_normalization():
    assert norm_phone("+1 (718) 555-0100") == "7185550100"
    assert norm_phone("555-0100") == ""


def test_brand_matching_uses_word_boundaries_and_generic_flags():
    assert match_brands("Western Dental & Orthodontics") == ["western dental"]
    # "tend dental" must not match "attend dental"
    assert match_brands("Attend Dental Studio") == []
    # generic phrase is flagged but excluded from strong matches
    assert match_brands("Cohen's Gentle Dental", include_generic=False) == []
    assert "gentle dental" in match_brands("Cohen's Gentle Dental")


def test_shared_hosts_and_domains():
    assert is_shared_host("https://m.facebook.com/pages/x")
    assert is_shared_host("https://sites.google.com/foo.com/x")
    assert is_shared_host("https://www.1800dentist.com/x")
    assert not is_shared_host("https://www.drjkim.com/")
    assert registered_domain("https://smile.example.co.uk/a") == "example.co.uk"


def test_robots_rfc9309_interpretation():
    """403 on robots.txt must mean allow-all (the pilot's bug)."""
    import verify_practices as vp

    class FakeSession:
        pass

    original = vp.fetch
    try:
        vp.fetch = lambda s, u: {"status": 403, "html": "", "error": ""}
        parser, status, _ = vp.load_robots(FakeSession(), "https://x.com")
        assert parser is not None and parser.can_fetch(vp.UA_TOKEN, "https://x.com/about")
        assert status == "robots_403_allow_all"
        vp.fetch = lambda s, u: {"status": 503, "html": "", "error": ""}
        parser, status, _ = vp.load_robots(FakeSession(), "https://x.com")
        assert parser is None
        vp.fetch = lambda s, u: {"status": 200, "error": "",
                                 "html": "User-agent: *\nDisallow: /private\n"}
        parser, status, _ = vp.load_robots(FakeSession(), "https://x.com")
        assert parser.can_fetch(vp.UA_TOKEN, "https://x.com/about")
        assert not parser.can_fetch(vp.UA_TOKEN, "https://x.com/private/a")
    finally:
        vp.fetch = original


# ------------------------------------------------- deliverable invariants
def test_deliverables_invariants():
    allq = read(PROCESSED / "verified_qualification.csv")
    qual = read(PROCESSED / "qualified_leads.csv")
    unv = read(PROCESSED / "unverified_leads.csv")
    rej = read(PROCESSED / "final_rejected_leads.csv")
    report = json.loads((REPORTS / "final_qualification_report.json").read_text())

    statuses = Counter(r["qualification_status"] for r in allq)
    assert set(statuses) <= {"qualified", "rejected", "unverified"}
    assert statuses["qualified"] == len(qual)
    assert statuses["unverified"] == len(unv)
    assert statuses["rejected"] == len(rej)
    assert len(allq) == len(qual) + len(unv) + len(rej)
    assert all(report["reconciliation"].values())

    # unique listings
    assert len({r["listing_id"] for r in allq}) == len(allq)

    for r in qual:
        # <= 3 locations, numeric
        assert r["location_count"].isdigit() and 1 <= int(r["location_count"]) <= 3, r
        assert r["dso_affiliation"] in ("none_found",), r
        assert not r["ownership_status"].startswith(("unknown", "dso", "institutional")), r
        assert r["business_status"].startswith("operating"), r
        assert r["website_status"].startswith("active_verified") or r["website_status"].startswith("verified"), r
        assert r["domain"] and r["evidence_urls"], r
        assert r["rejection_reason"] == "", r
        assert r["ownership_evidence"] or "research" in r["qualification_notes"], r
        assert r["state"] in {"CA", "TX", "FL", "NY", "IL", "PA"}

    # no duplicate company in qualified output
    toll_free = ("800", "833", "844", "855", "866", "877", "888")
    for key in ("company_id", "domain", "phone"):
        # Shared toll-free call-tracking numbers are not company identifiers.
        vals = [r[key] for r in qual if r[key] and not (key == "phone" and r[key].startswith(toll_free))]
        assert len(vals) == len(set(vals)), f"duplicate {key} in qualified leads"
    place_ids = [p for r in qual for p in [r["place_id"]] if p]
    assert len(place_ids) == len(set(place_ids))
    npis = [n for r in qual for n in r["npi"].split("; ") if n]
    assert len(npis) == len(set(npis)), "an NPI is attached to two qualified companies"

    # qualified company never also appears as unverified
    assert not ({r["company_id"] for r in qual} & {r["company_id"] for r in unv})

    for r in rej:
        assert r["rejection_reason"].strip(), r
    for r in unv:
        assert r["rejection_reason"].strip(), r


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)

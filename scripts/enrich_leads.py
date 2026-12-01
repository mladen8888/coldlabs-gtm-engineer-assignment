"""Part 3 — clean and enrich the qualified leads.

Input : data/processed/qualified_leads.csv (one row per qualified company)
Output: data/processed/cleaned_enriched_leads.csv   (user-facing, 8 columns)
        data/processed/enrichment_audit.csv         (all Part 2 evidence + cleaning trail)
        data/reports/enrichment_report.json         (reconciled counts + validation)

No network access. Everything comes from:
  * data/cache/pages/      HTML cached by verify_practices.py (Part 2)
  * data/cache/sites/      per-site crawl summaries (Part 2)
  * data/raw/google_maps.csv  (review counts, raw geo for comparison)
  * data/manual/name_resolutions.csv   documented brand-name decisions
  * data/manual/linkedin_research.csv  logged manual web searches
  * data/manual/quality_flags.csv      documented review flags

Extracted website evidence is cached in data/cache/enrichment_evidence.json.gz
(--refresh-evidence rebuilds it from the page cache).

Every brand substitution must appear verbatim (ignoring case/punctuation) in
that practice's cached website content, otherwise the run fails: names are
never invented. LinkedIn URLs are only returned when the practice's own website
links to a /company/ page whose slug matches the practice.
"""

import argparse
import csv
import gzip
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    TARGET_STATES, ascii_lower, is_shared_host, norm_phone, registered_domain,
)

ROOT = Path(__file__).resolve().parent.parent
PROCESSED = ROOT / "data" / "processed"
REPORTS = ROOT / "data" / "reports"
MANUAL = ROOT / "data" / "manual"
CACHE = ROOT / "data" / "cache"
RAW_GOOGLE = ROOT / "data" / "raw" / "google_maps.csv"

INPUT = PROCESSED / "qualified_leads.csv"
OUT_CLEAN = PROCESSED / "cleaned_enriched_leads.csv"
OUT_AUDIT = PROCESSED / "enrichment_audit.csv"
OUT_REPORT = REPORTS / "enrichment_report.json"
EVIDENCE_CACHE = CACHE / "enrichment_evidence.json.gz"

CLEAN_COLUMNS = ["company_name", "domain", "linkedin_url", "city", "state",
                 "zip", "source", "google_rating"]
VALID_SOURCES = {"Google Maps", "NPPES", "Google Maps + NPPES"}

# ----------------------------------------------------------------- names
LEGAL_SUFFIX_RE = re.compile(
    r"(?:,\s*|\s+)(?:P\.?\s?L\.?\s?L\.?\s?C|L\.?\s?L\.?\s?C|P\.?\s?C|P\.?\s?A|"
    r"Inc|Ltd|Corp|LLP|A Dental Corporation)\.*\s*$",
    re.IGNORECASE,
)
DENTAL_WORD_RE = re.compile(
    r"\b(dental|dentist|dentistry|dentists|orthodont\w*|periodont\w*|smiles?|"
    r"oral|endodont\w*|clinic)\b", re.IGNORECASE)
SEO_RE = re.compile(
    r"\b(best|top|#1|near me|cheap|affordable dentist|dentist in|5 star)\b|\|",
    re.IGNORECASE)
ACRONYMS = {"DDS", "DMD", "NYC", "NY", "GP", "ED", "ONE", "PC", "MS", "LA",
            "SF", "USA"}
SMALL_WORDS = {"of", "and", "for", "the", "in", "at", "de", "la", "los"}


def smart_case(name):
    """Fix ALL-CAPS / all-lower / stray lower-case words; keep acronyms."""
    letters = [c for c in name if c.isalpha()]
    all_upper = letters and all(c.isupper() for c in letters)
    out = []
    for i, word in enumerate(name.split(" ")):
        core = re.sub(r"[^A-Za-z]", "", word)
        if not core:
            out.append(word)
        elif core.upper() in ACRONYMS and (all_upper or core.isupper()):
            out.append(word.upper())
        elif all_upper or core.islower():
            low = word.lower()
            out.append(low if (i and low in SMALL_WORDS) else
                       low[:1].upper() + low[1:])
        else:
            out.append(word)
    return " ".join(out)


def rule_clean(name, city):
    """Deterministic cleaning of a Google listing name. Returns (name, notes)."""
    notes = []
    s = re.sub(r"\s+", " ", str(name or "")).strip()
    if " | " in s or "|" in s:
        s = s.split("|")[0].strip()
        notes.append("removed '|' SEO/doctor tail")
    if ":" in s:
        left = s.split(":")[0].strip()
        if DENTAL_WORD_RE.search(left):
            s = left
            notes.append("removed ': doctor name' tail")
    if re.search(r"\s-\s?|\s?-\s", s):
        left = re.split(r"\s-\s?|\s?-\s", s)[0].strip()
        if DENTAL_WORD_RE.search(left):
            s = left
            notes.append("removed ' - ' city/SEO tail")
    new = re.sub(r"\s*\([^)]*\)", "", s).strip()
    if new != s:
        s = new
        notes.append("removed parenthetical location")
    if city:
        new = re.sub(rf"\s+(?:in\s+)?{re.escape(city)}$", "", s,
                     flags=re.IGNORECASE).strip()
        # "Family Dental Care of Honeoye": the city is part of the brand
        if (new != s and DENTAL_WORD_RE.search(new)
                and not re.search(r"\b(of|at|the|and)$", new, re.IGNORECASE)):
            s = new
            notes.append("removed city suffix")
    while True:
        new = LEGAL_SUFFIX_RE.sub("", s).strip()
        if new == s:
            break
        s = new
        notes.append("removed legal suffix")
    new = re.sub(r"\.{2,}", ".", s)
    new = re.sub(r"[\s,;:\-]+$", "", new)
    # drop a trailing period unless it closes a dotted abbreviation (D.D.S., Jr.)
    if new.endswith(".") and not re.search(r"(?:\b[A-Za-z]{1,2}\.)+$", new):
        new = new[:-1]
    if re.search(r"\b[A-Z]{2,4}\.$", new):          # "DDS." -> "DDS"
        new = new[:-1]
    if new != s:
        s = new
        notes.append("removed trailing punctuation")
    new = smart_case(s)
    if new != s:
        s = new
        notes.append("fixed capitalization")
    return s, notes


def compact(text):
    return re.sub(r"[^a-z0-9+&]", "", ascii_lower(text))


# --------------------------------------------------------------- evidence
def cached_pages():
    for path in (CACHE / "pages").rglob("*.json.gz"):
        try:
            with gzip.open(path, "rt", encoding="utf-8") as f:
                yield json.load(f)
        except Exception:  # noqa: BLE001
            continue


LINKEDIN_RE = re.compile(
    r"https?://(?:[a-z]{2,3}\.)?linkedin\.com/[^\s\"'<>]+", re.IGNORECASE)


def build_evidence(domains):
    """One pass over the page cache -> per-domain name + LinkedIn evidence."""
    ev = {d: {"pages": [], "linkedin": []} for d in domains}
    for page in cached_pages():
        dom = ""
        for u in (page.get("final_url"), page.get("url")):
            rd = registered_domain(u or "")
            if rd in ev:
                dom = rd
                break
        if not dom or not page.get("html"):
            continue
        url = page.get("final_url") or page.get("url")
        soup = BeautifulSoup(page["html"], "html.parser")
        og = [m.get("content", "").strip() for m in
              soup.find_all("meta", attrs={"property": "og:site_name"})]
        names = []
        for tag in soup.find_all("script", attrs={"type": "application/ld+json"}):
            try:
                stack = [json.loads(tag.string or "")]
            except Exception:  # noqa: BLE001
                continue
            while stack:
                node = stack.pop()
                if isinstance(node, list):
                    stack.extend(node)
                elif isinstance(node, dict):
                    if node.get("name") and isinstance(node.get("name"), str):
                        names.append(f"{node.get('@type')}:{node['name'][:100]}")
                    stack.extend(v for v in node.values()
                                 if isinstance(v, (dict, list)))
        for m in LINKEDIN_RE.finditer(page["html"]):
            ev[dom]["linkedin"].append([m.group(0), url])
        title = soup.title.get_text(" ", strip=True) if soup.title else ""
        for t in soup(["script", "style", "noscript", "svg", "template"]):
            t.decompose()
        text = soup.get_text(" ", strip=True)
        ev[dom]["pages"].append({
            "url": url, "title": title, "og_site_name": og,
            "jsonld_names": sorted(set(names)),
            "text_compact": compact(title + " " + " ".join(og) + " " +
                                    " ".join(names) + " " + text),
        })
    for d in ev:
        ev[d]["pages"].sort(key=lambda p: (len(p["url"]), p["url"]))
    return ev


def load_evidence(domains, refresh):
    if EVIDENCE_CACHE.exists() and not refresh:
        with gzip.open(EVIDENCE_CACHE, "rt", encoding="utf-8") as f:
            ev = json.load(f)
        if set(domains) <= set(ev):
            return ev, "cache"
    ev = build_evidence(domains)
    EVIDENCE_CACHE.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(EVIDENCE_CACHE, "wt", encoding="utf-8") as f:
        json.dump(ev, f)
    return ev, "rebuilt_from_page_cache"


def find_on_site(ev, name):
    """URL of the first cached page that contains `name`, else ''."""
    key = compact(name)
    if not key:
        return ""
    for page in ev["pages"]:
        if key in page["text_compact"]:
            return page["url"]
    return ""


# --------------------------------------------------------------- linkedin
GENERIC_SLUG_TOKENS = {"dental", "dentistry", "dentist", "dentists", "clinic",
                       "care", "family", "group", "center", "office", "the",
                       "and", "of", "p", "c", "pc", "llc", "inc", "dds", "dmd"}


def linkedin_candidates(ev, brand, domain):
    """Classify LinkedIn links found on the practice's own pages."""
    verified, rejected = {}, []
    hay = compact(brand) + compact(domain)
    for href, page_url in sorted(ev["linkedin"], key=lambda x: (len(x[1]), x[1])):
        h = href.replace("&amp;", "&")
        m = re.match(r"https?://(?:[a-z]{2,3}\.)?linkedin\.com/company/([^/?#\s]+)",
                     h, re.IGNORECASE)
        if not m:
            kind = ("personal_profile" if "/in/" in h else
                    "share_or_legal_link")
            rejected.append(f"{kind}: {h[:90]}")
            continue
        slug = m.group(1).lower()
        tokens = [t for t in re.split(r"[-_]", slug)
                  if t not in GENERIC_SLUG_TOKENS and len(t) >= 4]
        if any(t in hay for t in tokens) or (slug.replace("-", "") in hay):
            url = f"https://www.linkedin.com/company/{slug}"
            verified.setdefault(url, page_url)
        else:
            rejected.append(f"unrelated_company_page: {h[:90]}")
    return verified, sorted(set(rejected))


# --------------------------------------------------------------- helpers
def read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def clean_city(city):
    c = re.sub(r"\s+", " ", str(city or "")).strip()
    if c and (c.isupper() or c.islower()):
        c = smart_case(c)
    return c


def clean_zip(z):
    digits = re.sub(r"\D", "", str(z or ""))
    if not digits:
        return ""
    if len(digits) in (3, 4):            # leading zeros lost by a spreadsheet
        digits = digits.zfill(5)
    return digits[:5] if len(digits) >= 5 else ""


def fmt_rating(r):
    try:
        return f"{float(r):.1f}"
    except (TypeError, ValueError):
        return ""


def rating_bucket(r):
    r = float(r)
    if r < 2:
        return "1.0-1.9"
    if r < 3:
        return "2.0-2.9"
    if r < 3.5:
        return "3.0-3.4"
    return "3.5-3.9"


# --------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--refresh-evidence", action="store_true",
                    help="re-extract name/LinkedIn evidence from the page cache")
    args = ap.parse_args()

    leads = pd.read_csv(INPUT, dtype=str, keep_default_na=False)
    n_in = len(leads)
    domains = sorted(set(leads["domain"]))
    ev_all, ev_origin = load_evidence(domains, args.refresh_evidence)

    resolutions = {r["domain"]: r for r in read_csv(MANUAL / "name_resolutions.csv")}
    research = defaultdict(list)
    for r in read_csv(MANUAL / "linkedin_research.csv"):
        research[r["domain"]].append(r)
    qflags = defaultdict(list)
    if (MANUAL / "quality_flags.csv").exists():
        for r in read_csv(MANUAL / "quality_flags.csv"):
            qflags[r["domain"]].append(r)

    google = pd.read_csv(RAW_GOOGLE, dtype=str, keep_default_na=False,
                         usecols=["placeId", "reviewsCount", "city", "state",
                                  "postalCode", "rating", "title"])
    google = google.drop_duplicates("placeId").set_index("placeId")

    phone_counts = Counter(norm_phone(p) for p in leads["phone"] if norm_phone(p))
    errors = []
    rows = []
    for _, r in leads.iterrows():
        dom = r["domain"]
        ev = ev_all.get(dom, {"pages": [], "linkedin": []})
        notes, flags = [], []

        # ---- company name
        original = r["company_name"]
        rule_name, rule_notes = rule_clean(original, r["city"])
        res = resolutions.get(dom)
        if res:
            if res["original_company_name"] != original:
                errors.append(f"{dom}: name_resolutions original name mismatch")
            cleaned = res["cleaned_company_name"]
            name_ev_url = find_on_site(ev, cleaned)
            if not name_ev_url:
                errors.append(f"{dom}: resolved name '{cleaned}' not found in "
                              "cached website content")
            name_method = "website_brand_resolution"
            notes.append(f"name: website brand used ({res['evidence_source']})"
                         + (f"; {res['notes']}" if res["notes"] else ""))
            if res["review_flag"]:
                flags.append(res["review_flag"])
        else:
            cleaned = rule_name
            name_ev_url = find_on_site(ev, cleaned)
            name_method = "rule_cleaning" if cleaned != original else "unchanged"
            if rule_notes:
                notes.append("name: " + ", ".join(dict.fromkeys(rule_notes)))
            if not name_ev_url:
                flags.append("name_not_verbatim_on_website")
                notes.append("name: Google listing name retained (no better "
                             "verified alternative on website)")

        # ---- domain
        original_site = r["website"]
        norm_dom = registered_domain(original_site)
        site_json = CACHE / "sites" / f"{dom}.json"
        site = json.loads(site_json.read_text()) if site_json.exists() else {}
        final_dom = site.get("final_domain") or ""
        if norm_dom != dom:
            errors.append(f"{dom}: PSL-normalized website domain {norm_dom} "
                          "differs from Part 2 domain")
        out_dom = norm_dom
        if final_dom and final_dom != norm_dom:
            on_final = any(registered_domain(p["url"]) == final_dom and
                           compact(cleaned) in p["text_compact"]
                           for p in ev["pages"])
            if on_final and not is_shared_host(final_dom):
                out_dom = final_dom
                notes.append(f"domain: listing website {norm_dom} redirects to "
                             f"the practice's current site {final_dom} (same brand "
                             "verified there); current domain used")
            else:
                flags.append("website_redirects_to_other_domain")
                notes.append(f"domain: website redirects to {final_dom} "
                             "(brand not verified there; listing domain kept)")
        if is_shared_host(original_site):
            errors.append(f"{dom}: domain is a shared/builder/social host")
        domain_changed = original_site.strip().lower() != norm_dom
        if domain_changed:
            stripped = []
            if re.match(r"https?://", original_site, re.I):
                stripped.append("protocol")
            if re.match(r"(https?://)?www\.", original_site, re.I):
                stripped.append("www")
            rest = re.sub(r"^(https?://)?[^/?#]+", "", original_site)
            if "?" in rest:
                stripped.append("query")
            if "#" in rest:
                stripped.append("fragment")
            path = rest.split("?")[0].split("#")[0]
            if path not in ("", "/"):
                stripped.append("path")
            elif path == "/":
                stripped.append("trailing slash")
            notes.append("domain: stripped " + ", ".join(stripped))

        # ---- LinkedIn
        verified, rejected = linkedin_candidates(ev, cleaned, dom)
        searches = research.get(dom, [])
        search_txt = ("; ".join(f"web search '{s['query']}' -> {s['result']}"
                                for s in searches) or
                      "web search not run (search index recall 0/2 on known "
                      "company pages; see report)")
        if len(verified) == 1:
            li_url, li_ev = next(iter(verified.items()))
            li_status = "verified_official_website_link"
        elif len(verified) > 1:
            li_url, li_ev = "", " ".join(verified.values())
            li_status = "ambiguous_multiple_company_links"
            flags.append("linkedin_ambiguous")
        else:
            li_url, li_ev = "", ""
            li_status = "not_found"
        li_search = (f"website checked ({len(ev['pages'])} cached pages); "
                     + search_txt)
        if rejected:
            li_search += "; rejected website links: " + " | ".join(rejected)

        # ---- geography
        city, state, zip5 = clean_city(r["city"]), r["state"].strip().upper(), clean_zip(r["zip"])
        geo_changes = {k: (r[k], v) for k, v in
                       (("city", city), ("state", state), ("zip", zip5)) if r[k] != v}
        if state not in TARGET_STATES:
            errors.append(f"{dom}: state {state!r} outside allowed states")
        g = google.loc[r["place_id"]] if r["place_id"] in google.index else None
        if g is not None and g["city"] and g["city"] != city:
            flags.append("city_differs_from_google_raw")

        # ---- other quality signals
        ph = norm_phone(r["phone"])
        if ph and phone_counts[ph] > 1:
            flags.append("shared_tracking_phone")
            notes.append(f"phone {ph} is shared with other unrelated listings "
                         "(call-tracking number); not used for matching")
        for q in qflags.get(dom, []):
            flags.append(q["flag"])
            notes.append(f"{q['flag']}: {q['notes']} ({q['evidence_url']})")

        out = {
            "original_company_name": original,
            "cleaned_company_name": cleaned,
            "name_method": name_method,
            "name_evidence_url": name_ev_url,
            "original_website": original_site,
            "normalized_domain": out_dom,
            "listing_website_domain": norm_dom,
            "website_final_domain": final_dom,
            "linkedin_url": li_url,
            "linkedin_status": li_status,
            "linkedin_evidence_url": li_ev,
            "linkedin_search_status": li_search,
            "cleaning_notes": " ; ".join(notes),
            "quality_flags": ";".join(dict.fromkeys(flags)),
            "city_clean": city, "state_clean": state, "zip_clean": zip5,
            "geo_changes": json.dumps(geo_changes) if geo_changes else "",
            "google_rating": fmt_rating(r["rating"]),
            "google_review_count": g["reviewsCount"] if g is not None else "",
            "google_listing_title_raw": g["title"] if g is not None else "",
            "_domain_changed": domain_changed,
        }
        out.update({f"orig_{k}" if k in ("city", "state", "zip") else k: v
                    for k, v in r.items()})
        rows.append(out)

    audit = pd.DataFrame(rows)

    # ---- duplicate checks (company level)
    dup_checks = {
        "company_id": audit["company_id"].duplicated(keep=False),
        "place_id": audit["place_id"].duplicated(keep=False),
        "domain": audit["normalized_domain"].duplicated(keep=False),
        "name_city": audit.assign(k=audit["cleaned_company_name"].map(compact)
                                  + "|" + audit["city_clean"].str.lower())["k"]
        .duplicated(keep=False),
        "linkedin_url": audit["linkedin_url"].ne("") &
        audit["linkedin_url"].duplicated(keep=False),
    }
    dup_counts = {k: int(v.sum()) for k, v in dup_checks.items()}
    dup_any = pd.concat(dup_checks.values(), axis=1).any(axis=1)

    # ---- user-facing dataset
    clean = pd.DataFrame({
        "company_name": audit["cleaned_company_name"],
        "domain": audit["normalized_domain"],
        "linkedin_url": audit["linkedin_url"],
        "city": audit["city_clean"],
        "state": audit["state_clean"],
        "zip": audit["zip_clean"],
        "source": audit["source"],
        "google_rating": audit["google_rating"],
    })[CLEAN_COLUMNS]
    order = clean.sort_values(["state", "city", "company_name"]).index
    clean, audit = clean.loc[order], audit.loc[order]

    # ---- validation
    checks = {}

    def check(name, ok, detail=""):
        checks[name] = {"passed": bool(ok), "detail": detail}

    check("one_row_per_company", len(clean) == n_in and not dup_any.any(),
          f"{len(clean)} rows, duplicate hits {dup_counts}")
    req = ["company_name", "domain", "city", "state", "zip", "source", "google_rating"]
    missing = {c: int((clean[c] == "").sum()) for c in req}
    check("required_fields_present", sum(missing.values()) == 0, str(missing))
    bad_names = clean["company_name"][clean["company_name"].map(
        lambda s: bool(LEGAL_SUFFIX_RE.search(s) or SEO_RE.search(s) or
                       re.search(r"[\s,;:\-]$|\.\.", s) or
                       re.search(r"\b(of|and|the|at|in|for)$", s, re.I) or
                       (s.isupper() and len(s) > 5)))]
    check("names_clean", bad_names.empty, ", ".join(bad_names))
    bad_dom = clean["domain"][~clean["domain"].str.fullmatch(
        r"(?!www\.)[a-z0-9-]+(\.[a-z0-9-]+)+")]
    check("domains_root_only", bad_dom.empty, ", ".join(bad_dom))
    bad_li = clean["linkedin_url"][(clean["linkedin_url"] != "") & ~clean[
        "linkedin_url"].str.fullmatch(r"https://www\.linkedin\.com/company/[a-z0-9\-_%]+")]
    li_unverified = audit[(audit["linkedin_url"] != "") &
                          (audit["linkedin_status"] != "verified_official_website_link")]
    check("linkedin_verified_company_or_blank", bad_li.empty and li_unverified.empty,
          ", ".join(bad_li))
    bad_zip = clean["zip"][(clean["zip"] != "") & ~clean["zip"].str.fullmatch(r"\d{5}")]
    check("zip_format", bad_zip.empty, ", ".join(bad_zip))
    check("states_allowed", clean["state"].isin(TARGET_STATES).all())
    check("ratings_below_4", (clean["google_rating"].astype(float) < 4.0).all())
    check("source_preserved",
          (clean["source"].values == audit["source"].values).all()
          and clean["source"].isin(VALID_SOURCES).all())
    check("qualified_status", (audit["qualification_status"] == "qualified").all())
    check("practice_domain_verified",
          audit["website_status"].str.startswith("active_verified").all()
          and not audit["original_website"].map(is_shared_host).any())
    check("no_fabrication", not errors and audit.apply(
        lambda x: x["name_method"] != "website_brand_resolution"
        or bool(x["name_evidence_url"]), axis=1).all(),
          "; ".join(errors))
    all_passed = all(c["passed"] for c in checks.values())

    # ---- audit file
    lead_cols = [c for c in audit.columns
                 if c not in rows[0] or c.startswith("orig_")]
    front = ["original_company_name", "cleaned_company_name", "name_method",
             "name_evidence_url", "original_website", "normalized_domain",
             "website_final_domain", "linkedin_url", "linkedin_status",
             "linkedin_evidence_url", "linkedin_search_status",
             "cleaning_notes", "quality_flags", "place_id", "listing_id",
             "company_id", "npi", "linked_npis", "source", "google_rating",
             "google_review_count", "location_count", "qualification_status",
             "city_clean", "state_clean", "zip_clean", "geo_changes",
             "google_listing_title_raw"]
    rest = [c for c in audit.columns if c not in front and not c.startswith("_")
            and c not in ("company_name", "website", "domain", "rating")]
    audit_out = audit[front + rest].rename(columns={
        "city_clean": "city", "state_clean": "state", "zip_clean": "zip"})
    _ = lead_cols

    clean.to_csv(OUT_CLEAN, index=False)
    audit_out.to_csv(OUT_AUDIT, index=False)

    # ---- report
    flag_counts = Counter(f for fl in audit["quality_flags"] for f in fl.split(";") if f)
    li_ok = int((audit["linkedin_url"] != "").sum())
    geo = Counter(k for g in audit["geo_changes"] if g for k in json.loads(g))
    n_web_searches = sum(len(v) for v in research.values())
    report = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "input_file": str(INPUT.relative_to(ROOT)),
        "input_record_count": n_in,
        "output_record_count": len(clean),
        "records_removed": n_in - len(clean),
        "company_names": {
            "modified": int((audit["cleaned_company_name"] !=
                             audit["original_company_name"]).sum()),
            "unchanged": int((audit["cleaned_company_name"] ==
                              audit["original_company_name"]).sum()),
            "by_method": dict(Counter(audit["name_method"])),
            "website_brand_resolutions_verified_on_site": int(
                (audit["name_method"].eq("website_brand_resolution") &
                 audit["name_evidence_url"].ne("")).sum()),
        },
        "domains": {
            "normalized_from_website_url": int(audit["_domain_changed"].sum()),
            "already_root_domain": int((~audit["_domain_changed"]).sum()),
            "matching_part2_domain": int((audit["normalized_domain"] ==
                                          audit["domain"]).sum()),
            "updated_to_redirect_target": int((audit["normalized_domain"] !=
                                               audit["listing_website_domain"]).sum()),
            "normalization": "tldextract with bundled Public Suffix List (offline)",
        },
        "linkedin": {
            "verified_company_pages": li_ok,
            "left_blank": len(audit) - li_ok,
            "coverage_pct": round(100 * li_ok / len(audit), 1),
            "status_counts": dict(Counter(audit["linkedin_status"])),
            "verification_method": "company page linked from the practice's own "
            "website (cached HTML), slug matched to practice brand/domain",
            "website_links_rejected": {
                "personal_profiles": int(audit["linkedin_search_status"].str.count(
                    "personal_profile:").sum()),
                "unrelated_company_pages": int(audit["linkedin_search_status"]
                                               .str.count("unrelated_company_page:").sum()),
            },
            "web_search": {
                "queries_run": n_web_searches,
                "company_pages_found": sum(1 for v in research.values() for s in v
                                           if s["result"] == "verified"),
                "recall_controls_missed": sum(1 for v in research.values() for s in v
                                              if s["result"] == "recall_control_missed"),
                "conclusion": "search index did not return either of 2 known, "
                "website-linked LinkedIn company pages; further searches stopped "
                "as unreliable. LinkedIn itself was not fetched (robots policy).",
                "log": str((MANUAL / "linkedin_research.csv").relative_to(ROOT)),
            },
        },
        "geographic_fields_corrected": {"city": geo.get("city", 0),
                                        "state": geo.get("state", 0),
                                        "zip": geo.get("zip", 0),
                                        "total": sum(geo.values())},
        "duplicate_records_identified": int(dup_any.sum()),
        "duplicate_checks": dup_counts,
        "remaining_quality_flags": {
            "records_with_flags": int((audit["quality_flags"] != "").sum()),
            "flag_counts": dict(flag_counts),
        },
        "rating_distribution": {
            "buckets": dict(sorted(Counter(audit["google_rating"].map(rating_bucket)).items())),
            "min": float(audit["google_rating"].astype(float).min()),
            "max": float(audit["google_rating"].astype(float).max()),
            "mean": round(float(audit["google_rating"].astype(float).mean()), 2),
        },
        "source_distribution": dict(Counter(audit["source"])),
        "state_distribution": dict(sorted(Counter(audit["state_clean"]).items())),
        "api_calls_and_costs": {
            "paid_api_calls": 0,
            "script_network_requests": 0,
            "evidence_source": f"cached website HTML ({ev_origin})",
            "manual_web_searches": n_web_searches,
            "manual_web_search_cost_usd": 0.0,
            "total_cost_usd": 0.0,
            "note": "web searches ran through the assistant's built-in search tool "
            "(no project API key, no per-call charge to the project)",
        },
        "validation": {"all_passed": all_passed, "checks": checks},
    }
    # reconciliation
    assert report["company_names"]["modified"] + report["company_names"]["unchanged"] == n_in
    assert sum(report["company_names"]["by_method"].values()) == n_in
    assert li_ok + report["linkedin"]["left_blank"] == len(clean)
    assert sum(report["source_distribution"].values()) == len(clean)
    assert sum(report["rating_distribution"]["buckets"].values()) == len(clean)
    with open(OUT_REPORT, "w") as f:
        json.dump(report, f, indent=2)

    print(f"input {n_in} -> output {len(clean)} | names modified "
          f"{report['company_names']['modified']} | LinkedIn {li_ok}/{len(clean)} "
          f"({report['linkedin']['coverage_pct']}%) | flags "
          f"{report['remaining_quality_flags']['records_with_flags']} | validation "
          f"{'PASSED' if all_passed else 'FAILED'}")
    for name, c in checks.items():
        if not c["passed"]:
            print(f"  FAIL {name}: {c['detail']}")
    return 0 if all_passed else 1


if __name__ == "__main__":
    sys.exit(main())

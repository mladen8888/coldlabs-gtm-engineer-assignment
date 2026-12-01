"""Part 5 — bad reviews + local competitors for a list of dental practices.

Usage (normally via the Claude Code command /enrich-dental-leads):

    python scripts/enrich_dental_leads.py INPUT.csv OUTPUT.csv --estimate
    python scripts/enrich_dental_leads.py INPUT.csv OUTPUT.csv --max-cost-usd 5
    # -> exit 3 when complaint summaries are needed: Claude writes
    #    <OUTPUT stem>_work/summaries.jsonl, then the same command is rerun
    #    (cached data, no new paid requests) to finalize.

Input : CSV with columns domain, city, state, zip (any extra columns are ignored).
Output: OUTPUT.csv  domain, city, state, zip, bad_reviews, competitor_1..3
        <OUTPUT stem>_audit.csv (or --audit PATH) full evidence per row
        <OUTPUT stem>_work/     summaries_todo.jsonl, summaries.jsonl, run_summary.json

Provider: Apify (one token, APIFY_TOKEN). compass/crawler-google-places for
listing search and nearby competitor search; serpdata/google-maps-reviews-scraper
for 1–2★ reviews newest-first (compass review fetch as fallback).
"""

import argparse
import csv
import hashlib
import json
import math
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    DENTAL_TERMS, REFERRAL_HOSTS, address_key, get_host, is_shared_host, match_institution,
    normalize, registered_domain,
)
from enrich_leads import clean_zip, rule_clean  # noqa: E402  (Part 3 name rules)

ROOT = Path(__file__).resolve().parent.parent
ACTOR = "compass~crawler-google-places"            # listing search, competitors, review fallback
REVIEW_ACTOR = "serpdata~google-maps-reviews-scraper"  # 1–2★ reviews, newest first
API = "https://api.apify.com/v2"
OUTPUT_COLUMNS = ["domain", "city", "state", "zip", "bad_reviews",
                  "competitor_1", "competitor_2", "competitor_3"]
REQUIRED_COLUMNS = ["domain", "city", "state", "zip"]

# ------------------------------------------------------------ settings
REVIEW_CAP = int(os.getenv("ENRICH_REVIEW_CAP", "250"))      # newest reviews scanned per practice
RESOLVE_PLACES = 5          # places per listing-search string
FALLBACK_PLACES = 20        # "dentist <zip>" fallback search
COMPETITOR_PLACES = int(os.getenv("ENRICH_COMPETITOR_PLACES", "10"))
REUSE_CENTER_MILES = 1.0    # reuse a cached nearby search centred this close to the prospect
REVIEW_PAGES = (10, 30, 60)            # serpdata pages of 1–2★ reviews (continue tokens: no re-billing)
COMPASS_REVIEW_STEPS = (30, 60, 120, 250)   # fallback; each step re-fetches from the newest review
NEGATIVE_TARGET = 6         # 5 to output + 1 spare for a review that states no complaint
RADII_MILES = (3, 5, 10)
MIN_COMPETITOR_RATING = 4.0
PRIOR_RATING, PRIOR_WEIGHT = 4.0, 10   # Bayesian reputation prior
MAX_REVIEWS_OUT, MIN_REVIEWS_OUT = 5, 3
CANDIDATE_POOL = 10       # newest text negatives kept, so non-complaints can be skipped
SKIP_SUMMARY = "SKIP_NOT_A_COMPLAINT"
HTTP_TIMEOUT = 30
RUN_TIMEOUT_S = 600
MAX_RETRIES = 4
MIN_RUN_CHARGE_CAP = 0.50   # Apify's minimum accepted maxTotalChargeUsd

# Prices (USD per event) read from GET /v2/acts/compass~crawler-google-places
# on 2026-12-01 (pricingInfos, PAY_PER_EVENT). Refreshed at runtime when possible.
FALLBACK_PRICES = {
    ACTOR: {"place-scraped": 0.004, "filter-applied": 0.001, "place-details-scraped": 0.002,
            "review-scraped": 0.0005, "apify-actor-start": 0.00005},
    REVIEW_ACTOR: {"review": 0.00001, "apify-actor-start": 0.0},
}

US_STATES = {
    "AL": "alabama", "AK": "alaska", "AZ": "arizona", "AR": "arkansas",
    "CA": "california", "CO": "colorado", "CT": "connecticut", "DE": "delaware",
    "DC": "district of columbia", "FL": "florida", "GA": "georgia", "HI": "hawaii",
    "ID": "idaho", "IL": "illinois", "IN": "indiana", "IA": "iowa", "KS": "kansas",
    "KY": "kentucky", "LA": "louisiana", "ME": "maine", "MD": "maryland",
    "MA": "massachusetts", "MI": "michigan", "MN": "minnesota", "MS": "mississippi",
    "MO": "missouri", "MT": "montana", "NE": "nebraska", "NV": "nevada",
    "NH": "new hampshire", "NJ": "new jersey", "NM": "new mexico", "NY": "new york",
    "NC": "north carolina", "ND": "north dakota", "OH": "ohio", "OK": "oklahoma",
    "OR": "oregon", "PA": "pennsylvania", "RI": "rhode island", "SC": "south carolina",
    "SD": "south dakota", "TN": "tennessee", "TX": "texas", "UT": "utah",
    "VT": "vermont", "VA": "virginia", "WA": "washington", "WV": "west virginia",
    "WI": "wisconsin", "WY": "wyoming", "PR": "puerto rico",
}
_STATE_BY_NAME = {v: k for k, v in US_STATES.items()}

# Google category -> service family. Unlisted categories are not dental practices.
CATEGORY_FAMILY = {
    "dentist": "general", "dental clinic": "general", "cosmetic dentist": "general",
    "emergency dental service": "general", "dental implants provider": "general",
    "family dentist": "general", "general dentist": "general",
    "pediatric dentist": "pediatric", "orthodontist": "orthodontics",
    "endodontist": "endodontics", "periodontist": "periodontics",
    "dental implants periodontist": "periodontics", "oral surgeon": "oral_surgery",
    "oral and maxillofacial surgeon": "oral_surgery", "prosthodontist": "prosthodontics",
    "denture care center": "prosthodontics",
}
# Specialties with meaningful service overlap with a general practice
# (routine/restorative care for the same patients). Ortho, endo, perio and
# oral surgery are referral partners of a general dentist, not competitors.
OVERLAPS_GENERAL = {"pediatric", "prosthodontics"}
EXCLUDED_CATEGORY_RE = re.compile(
    r"dental (laborator|supply|school|insurance|radiolog)|laboratory|supplier|"
    r"wholesaler|association|directory|referral|insurance agency|university|"
    r"community health center|hospital",
    re.IGNORECASE)
# common.INSTITUTION_PATTERNS labels that are never a competing practice
# ("community_health_center" is skipped: its "clinica" pattern would drop
# legitimate "Clinica Dental ..." practices; the Google category covers FQHCs).
NON_PRACTICE_LABELS = {"hospital_owned", "university_or_dental_school",
                       "dental_laboratory_or_supplier", "association_or_directory",
                       "staffing_or_non_patient"}

SEO_NAME_RE = re.compile(
    r"^(?i:(best |top |affordable |your )?(cosmetic |family |general |emergency |pediatric |local )?"
    r"(dentists?|orthodontists?|invisalign|implants?)\b)|,\s*[A-Z]{2}\b|\b(?i:in|near)\s+[A-Z]")
ATTRIBUTION_VERBS = {"reported", "described", "cited", "felt", "alleged",
                     "claimed", "said", "complained", "noted", "experienced"}

_tls = threading.local()


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ============================================================ normalization
def normalize_domain(value):
    """Registrable domain of a user-supplied domain/URL, or '' if invalid."""
    raw = str(value or "").strip().lower()
    if not raw or " " in raw or "@" in raw:
        return ""
    host = get_host(raw)
    if not host or "." not in host or not re.fullmatch(r"[a-z0-9.\-]+", host):
        return ""
    reg = registered_domain(host)
    if not reg or "." not in reg or is_shared_host(reg):
        return ""
    return reg


def norm_state(value):
    s = str(value or "").strip()
    if s.upper() in US_STATES:
        return s.upper()
    return _STATE_BY_NAME.get(s.lower(), "")


def norm_city(value):
    return normalize(re.sub(r"\b(st|ft|mt)\b\.?", lambda m: {"st": "saint", "ft": "fort", "mt": "mount"}[m.group(1).lower()], str(value or ""), flags=re.I))


def haversine_miles(lat1, lng1, lat2, lng2):
    r = 3958.7613
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(max(0.0, min(1.0, a))))


def short_reviewer_name(name):
    """'Sarah Miller' -> 'Sarah M.'; single names are kept as written."""
    parts = [p for p in re.split(r"\s+", str(name or "").strip()) if p]
    if not parts:
        return ""
    if len(parts) == 1:
        return parts[0]
    last = next((c for c in parts[-1] if c.isalpha()), "")
    return f"{parts[0]} {last.upper()}." if last else parts[0]


def place_categories(place):
    cats = [place.get("categoryName")] + list(place.get("categories") or [])
    return [c.strip().lower() for c in cats if c]


NAME_SPECIALTY = [
    (re.compile(r"oral (and |& )?maxillofacial|oral surg", re.I), "oral_surgery"),
    (re.compile(r"orthodont", re.I), "orthodontics"),
    (re.compile(r"endodont", re.I), "endodontics"),
    (re.compile(r"periodont|\bperio\b", re.I), "periodontics"),
]
GENERAL_NAME_RE = re.compile(r"family|general|cosmetic|dentistry|dental (care|group|center|office)|"
                             r"pediatric|kids|children", re.I)


def families(place):
    fams = {CATEGORY_FAMILY[c] for c in place_categories(place) if c in CATEGORY_FAMILY}
    # 'Dentist' is often chosen by specialists; a specialty-only name overrides it
    title = place.get("title") or ""
    named = {fam for rx, fam in NAME_SPECIALTY if rx.search(title)}
    primary = CATEGORY_FAMILY.get(str(place.get("categoryName") or "").strip().lower())
    # Broad/secondary categories such as Dentist or Emergency dental service
    # must not turn a specialist-only practice into a general-dental competitor.
    if primary in {"oral_surgery", "orthodontics", "endodontics", "periodontics"} and not re.search(r"family dentistry|general dentistry|family dental|general dental", title, re.I):
        return {primary}
    if named and not GENERAL_NAME_RE.search(title):
        return named
    return fams


def is_dental_listing(place):
    cats = place_categories(place)
    return bool(families(place)) or any(DENTAL_TERMS.search(c) for c in cats)


def place_domain(place):
    site = place.get("website") or ""
    return "" if not site or is_shared_host(site) else registered_domain(site)


def place_lat_lng(place):
    loc = place.get("location") or {}
    try:
        lat, lng = float(loc["lat"]), float(loc["lng"])
        return (lat, lng) if math.isfinite(lat) and math.isfinite(lng) and -90 <= lat <= 90 and -180 <= lng <= 180 else None
    except (KeyError, TypeError, ValueError):
        return None


def is_closed(place):
    return bool(place.get("permanentlyClosed") or place.get("temporarilyClosed"))


def as_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def name_similarity(a, b):
    a, b = normalize(a), normalize(b)
    return SequenceMatcher(None, a, b).ratio() if a and b else 0.0


# ============================================================ website identity
def site_names(html_title, jsonld_names, og_site_name, domain=""):
    """Candidate practice names from the homepage (best first, max 2). A title
    segment qualifies if it has a dental term or spells the domain's name."""
    out = []
    label = re.sub(r"[^a-z]", "", domain.split(".")[0].lower()) if domain else ""
    for n in list(jsonld_names) + [og_site_name]:
        if n and len(n.split()) <= 8:
            out.append(n)
    for seg in re.split(r"\s[|\-–—:]\s|\||/", html_title or ""):
        seg = seg.strip()
        letters = re.sub(r"[^a-z]", "", seg.lower())
        in_domain = len(letters) >= 6 and letters in label
        if seg and (DENTAL_TERMS.search(seg) or in_domain) and not re.search(r"\b(home|welcome)\b", seg, re.I):
            out.append(seg)
    seen, uniq = set(), []
    for n in out:
        n = re.sub(r"\s+", " ", n).strip(" -|:")[:80]
        if n and normalize(n) not in seen and normalize(n) not in {"home", "welcome"}:
            seen.add(normalize(n))
            uniq.append(n)
    # brand-like names first; SEO phrases ("Dentist in Downey, CA") last
    uniq.sort(key=lambda n: bool(SEO_NAME_RE.search(n)))
    return uniq[:2]


STREET_RE = re.compile(
    r"\b(\d{1,6}(?:-\d{1,5})?)\s+((?:[nsew]\.?\s+)?[a-z0-9.']+(?:\s+[a-z0-9.']+){0,4}?)\s+"
    r"(?:blvd|boulevard|ave|avenue|st|street|rd|road|dr|drive|way|pkwy|parkway|ln|lane|hwy|highway|"
    r"pl|place|ct|court|ter|terrace)\b\.?", re.IGNORECASE)


def street_key(address):
    """'86-16 Whitney Ave #2' -> '8616|whitney' (number + first street word; suites/zip ignored)."""
    k = address_key(str(address or "").split(",")[0], "00000")
    return k.rsplit("|", 1)[0] if k else ""


def site_street_keys(text):
    return sorted({street_key(m.group(0)) for m in STREET_RE.finditer(text or "")} - {""})


def fetch_site_identity(domain):
    """Homepage name hints + redirect target. Polite fetch via the Part 2
    crawler helpers (own UA, robots.txt per RFC 9309, page cache)."""
    import verify_practices as vp
    from bs4 import BeautifulSoup
    session = getattr(_tls, "session", None)
    if session is None:
        session = _tls.session = requests.Session()
        session.headers["User-Agent"] = vp.USER_AGENT
    info = {"names": [], "final_domain": "", "status": "", "url": "", "street_keys": []}
    try:
        page = None
        for scheme in ("https", "http"):      # some practice sites still have broken TLS
            base = f"{scheme}://{domain}"
            parser, robots_status, _ = vp.load_robots(session, base)
            if parser is None and robots_status.startswith("robots_unreachable") and scheme == "https":
                continue
            if not vp.allowed(parser, base + "/"):
                info["status"] = f"not_fetched:{robots_status}"
                return info
            info["url"] = base + "/"
            page = vp.fetch(session, base + "/")
            break
        if page is None:
            info["status"] = f"not_fetched:{robots_status}"
            return info
        info["status"] = page.get("error") or str(page.get("status"))
        if page.get("html"):
            soup = BeautifulSoup(page["html"], "html.parser")
            og = soup.find("meta", attrs={"property": "og:site_name"})
            jsonld = []
            for tag in soup.find_all("script", attrs={"type": "application/ld+json"}):
                try:
                    data = json.loads(tag.string or "")
                except Exception:  # noqa: BLE001
                    continue
                if isinstance(data, dict):
                    data = data.get("@graph", [data])
                for node in data if isinstance(data, list) else []:
                    if isinstance(node, dict) and node.get("name") and re.search(
                            r"Dentist|LocalBusiness|MedicalBusiness|Organization|MedicalClinic",
                            str(node.get("@type"))):
                        jsonld.append(str(node["name"]))
            title = soup.title.get_text(" ", strip=True) if soup.title else ""
            info["street_keys"] = site_street_keys(soup.get_text(" ", strip=True))
            info["names"] = site_names(title, jsonld, og.get("content") if og else "", domain)
        final = registered_domain(page.get("final_url") or "")
        if final and final != domain and not is_shared_host(final):
            info["final_domain"] = final
    except Exception as e:  # noqa: BLE001
        info["status"] = f"error:{type(e).__name__}"
    return info


# ============================================================ listing resolution
def resolve_listing(places, domain, aliases, city, state, zip5, site_name_hints, site_streets=()):
    """Pick the Google listing for the practice. Returns dict(status, place, evidence).

    A candidate must be a dental listing whose website registrable domain equals
    the practice domain (or its redirect target) — or, when the listing shows no
    website, whose name matches the practice's own website name AND whose ZIP
    matches. Geography then narrows multi-location results: ZIP, else city,
    within the supplied state. Never falls back to the first search result.
    """
    domains = {domain} | set(aliases)
    seen, uniq = set(), []
    for p in places:
        pid = p.get("placeId")
        if pid and pid not in seen:
            seen.add(pid)
            uniq.append(p)
    evidence = {"candidates": len(uniq), "rejected": []}
    matched = []
    for p in uniq:
        pd_ = place_domain(p)
        p_state = norm_state(p.get("state"))
        p_zip = clean_zip(p.get("postalCode"))
        p_city = norm_city(p.get("city"))
        why = None
        if not is_dental_listing(p):
            why = "not_dental_category"
        elif pd_ and pd_ not in domains:
            why = f"different_website_domain:{pd_}"
        elif not pd_:
            best = max((name_similarity(p.get("title"), n) for n in site_name_hints), default=0)
            if not (best >= 0.85 and zip5 and p_zip == zip5):
                why = "no_website_and_name_or_zip_mismatch"
        if not why and state and p_state and p_state != state:
            why = f"state_mismatch:{p_state}"
        if why:
            evidence["rejected"].append({"place_id": p.get("placeId"), "title": p.get("title"), "reason": why})
            continue
        geo = []
        if zip5 and p_zip == zip5:
            geo.append("zip")
        if city and p_city == city:
            geo.append("city")
        matched.append((p, "domain" if pd_ else "name_no_website", geo))
    if not matched:
        return {"status": "listing_not_found", "place": None, "evidence": evidence}
    for key in ("zip", "city"):
        narrowed = [m for m in matched if key in m[2]]
        if narrowed:
            matched = narrowed
            break
    else:
        evidence["rejected"] += [{"place_id": m[0].get("placeId"), "title": m[0].get("title"),
                                  "reason": "geography_not_matched"} for m in matched]
        return {"status": "ambiguous_listing" if len(matched) > 1 else "listing_not_found",
                "place": None, "evidence": evidence}
    if len(matched) > 1:
        # Several listings for the same domain in the same ZIP/city: accept only
        # if they share one street address (practice + dentist listings).
        # same building = same street number + street + ZIP (suite numbers ignored; Part 2 rule)
        addrs = {address_key((m[0].get("address") or "").split(",")[0], m[0].get("postalCode"))
                 or normalize(m[0].get("address")) for m in matched}
        if len(addrs) > 1 and site_streets:
            # multi-location practice in one ZIP/city: the practice's own homepage
            # address decides, only if it names exactly one of the candidates
            on_site = [m for m in matched if street_key(m[0].get("address")) in set(site_streets)]
            if len({street_key(m[0].get("address")) for m in on_site}) == 1:
                evidence["website_address_match"] = street_key(on_site[0][0].get("address"))
                matched = on_site
                addrs = {1}
        if len(addrs) > 1:
            evidence["ambiguous"] = [{"place_id": m[0].get("placeId"), "title": m[0].get("title"),
                                      "address": m[0].get("address")} for m in matched]
            return {"status": "ambiguous_listing", "place": None, "evidence": evidence}
        matched.sort(key=lambda m: (-(m[0].get("reviewsCount") or 0), m[0].get("placeId")))
        evidence["same_address_listings"] = [m[0].get("placeId") for m in matched]
    place, how, geo = matched[0]
    evidence["match"] = f"{how}+{'+'.join(geo)}"
    return {"status": "matched", "place": place, "evidence": evidence}


# ============================================================ names
PERSON_RE = re.compile(r"^\s*(dr\.?\s|doctor\s)|\b(d\.?d\.?s|d\.?m\.?d)\.?\s*(,?\s*(p\.?c|pllc|llc|inc)\.?)?\s*$",
                       re.IGNORECASE)
BRAND_WORD_RE = re.compile(r"dent|smile|ortho|oral|teeth|tooth|implant", re.IGNORECASE)


def clean_name(title, city=""):
    """Part 3 rule_clean plus listing patterns seen in Google competitor titles:
    'Dr. X | Brand' -> Brand, 'Dr. X, DDS. Brand' -> Brand, 'Brand - Area, City'
    -> Brand, glued 'CenterInc', emoji. A doctor-only listing keeps the doctor name."""
    t = re.sub(r"[^\w\s&'.,|:()/+\-]", "", str(title or ""), flags=re.UNICODE).strip()
    owner = re.search(r"\b(?:DDS|DMD)\.?\s*[-,:]\s*owner of\s+(.+)$", t, re.I)
    if owner and BRAND_WORD_RE.search(owner.group(1)):
        t = owner.group(1).strip()
    duplicate = re.match(r"^(.+?)\s+(?:Inc|LLC|PLLC|PC)\.?\s+(.+)$", t, re.I)
    if duplicate and normalize(duplicate.group(2)).startswith(normalize(duplicate.group(1))):
        t = duplicate.group(2)
    if city:
        t = re.sub(rf"\s+in\s+{re.escape(city)}(?:,?\s+[A-Z]{{2}})?$", "", t, flags=re.I)
    if "|" in t:
        left, right = [x.strip() for x in t.split("|", 1)]
        if PERSON_RE.search(left) and BRAND_WORD_RE.search(right) and not SEO_NAME_RE.search(right):
            t = right
    m = re.match(r"^\s*(?:dr\.?\s+)?[A-Z][\w.'\- ]{2,40}?,?\s+(?:D\.?D\.?S|D\.?M\.?D)\.?\s+(?P<brand>.+)$", t,
                 re.IGNORECASE)
    if m and BRAND_WORD_RE.search(m.group("brand")) and "|" not in m.group("brand") \
            and not SEO_NAME_RE.search(m.group("brand")):
        t = m.group("brand")
    m = re.match(r"^(?P<brand>.+?)\s+-\s+(?P<tail>[^-]+)$", t)
    if m and BRAND_WORD_RE.search(m.group("brand")) and (
            "," in m.group("tail") or (city and city.lower() in m.group("tail").lower())):
        t = m.group("brand")
    t = re.sub(r"(?<=[a-z])(Inc|LLC|PLLC)\.?$", "", t).strip(" -,:;")
    return rule_clean(t, city)[0] or rule_clean(title, city)[0] or str(title or "").strip()


# ============================================================ reviews
def select_negative_reviews(reviews, max_out=MAX_REVIEWS_OUT):
    """1–2 star Google reviews, newest first, deduplicated; rating-only
    reviews are counted but never summarized."""
    seen, negatives = set(), []
    for r in reviews or []:
        stars = r.get("stars")
        if stars not in (1, 2):
            continue
        origin = (r.get("reviewOrigin") or "Google")
        if origin.lower() != "google":
            continue
        key = r.get("reviewId") or r.get("reviewUrl") or hashlib.sha1(
            f"{r.get('name')}|{r.get('publishedAtDate')}|{r.get('text')}".encode()).hexdigest()
        if key in seen:
            continue
        seen.add(key)
        negatives.append(dict(r, _key=key))
    negatives.sort(key=lambda r: (r.get("publishedAtDate") or ""), reverse=True)
    textual = [r for r in negatives if len(re.findall(r"\w+", r.get("text") or "")) >= 3]
    return {"negatives_found": len(negatives),
            "rating_only": len(negatives) - len(textual),
            "selected": textual[:max_out]}


def text_hash(text):
    return hashlib.sha1((text or "").strip().encode()).hexdigest()[:12]


def validate_summary(summary):
    """4–5 lowercase words, starts with an attribution verb (keeps the
    reviewer's perspective), no digits, names or contact data."""
    s = str(summary or "").strip().rstrip(".")
    words = s.split()
    if not 4 <= len(words) <= 5:
        return False, f"{len(words)} words"
    if not re.fullmatch(r"[a-z][a-z'\- ]*", s):
        return False, "must be lowercase letters only"
    if words[0] not in ATTRIBUTION_VERBS:
        return False, f"must start with one of {sorted(ATTRIBUTION_VERBS)}"
    return True, ""


def format_bad_reviews(items):
    return "\n".join(f"- {i['reviewer']} - {i['summary']}" for i in items)


# ============================================================ competitors
def relevance(prospect_fams, comp_fams):
    if not comp_fams:
        return 0
    if prospect_fams & comp_fams:
        return 2
    p = prospect_fams or {"general"}
    if ("general" in p and comp_fams & OVERLAPS_GENERAL) or \
            ("general" in comp_fams and p & OVERLAPS_GENERAL):
        return 1
    return 0


def reputation(rating, count):
    v = max(int(count or 0), 0)
    return round((rating * v + PRIOR_RATING * PRIOR_WEIGHT) / (v + PRIOR_WEIGHT), 4)


def evaluate_competitors(prospect, places, radius_miles):
    """Return (ranked eligible list, exclusion log) for one radius."""
    p_lat, p_lng = place_lat_lng(prospect)
    p_rating = as_float(prospect.get("totalScore")) or 0.0
    p_fams = families(prospect) or {"general"}
    p_domain = place_domain(prospect)
    p_name = normalize(clean_name(prospect.get("title"), prospect.get("city")))
    log, eligible, seen = [], [], set()
    for c in places:
        pid = c.get("placeId")
        title = c.get("title") or ""
        if not pid or pid in seen:
            continue
        seen.add(pid)
        reason = None
        ll = place_lat_lng(c)
        exact_dist = haversine_miles(p_lat, p_lng, *ll) if ll else None
        dist = round(exact_dist, 2) if exact_dist is not None else None
        rating = as_float(c.get("totalScore"))
        c_dom = place_domain(c)
        c_fams = families(c)
        # primary category only: practices often add "Dental laboratory" /
        # "Dental radiology" as secondary categories (seen in the pilot)
        primary = str(c.get("categoryName") or "")
        site = c.get("website") or ""
        if pid == prospect.get("placeId"):
            reason = "prospect_itself"
        elif (c_dom and c_dom == p_domain) or (p_name and normalize(clean_name(title, c.get("city"))) == p_name):
            reason = "same_organization_as_prospect"
        elif EXCLUDED_CATEGORY_RE.search(primary) or set(match_institution(f"{title} {primary}")) & NON_PRACTICE_LABELS:
            reason = "lab_supplier_directory_or_institution"
        elif site and registered_domain(site) in REFERRAL_HOSTS:
            reason = "directory_or_referral_website"
        elif not is_dental_listing(c):
            reason = "non_dental_business"
        elif is_closed(c):
            reason = "closed"
        elif exact_dist is None or exact_dist > radius_miles:
            reason = "outside_radius"
        elif rating is None or rating < MIN_COMPETITOR_RATING:
            reason = "rating_below_4"
        elif rating <= p_rating:
            reason = "rating_not_above_prospect"
        else:
            rel = relevance(p_fams, c_fams)
            if rel == 0:
                reason = "no_service_overlap"
        if reason:
            log.append({"place_id": pid, "title": title, "reason": reason})
            continue
        cname = clean_name(title, c.get("city"))
        if not cname or normalize(cname) in {"dentist", "dental clinic", "dental office", "dental practice"}:
            log.append({"place_id": pid, "title": title, "reason": "unresolved_competitor_name"})
            continue
        eligible.append({
            "place_id": pid, "raw_name": title, "name": cname,
            "rating": rating, "reviews": int(c.get("reviewsCount") or 0),
            "distance_mi": dist, "relevance": relevance(p_fams, c_fams),
            "reputation": reputation(rating, c.get("reviewsCount")),
            "category": c.get("categoryName"), "domain": c_dom, "url": c.get("url"),
        })
    eligible.sort(key=lambda e: (-e["relevance"], -e["reputation"], e["distance_mi"], e["place_id"]))
    # one entry per organization: same website domain or same cleaned name
    ranked, orgs = [], set()
    for e in eligible:
        keys = {("n", normalize(e["name"]))} | ({("d", e["domain"])} if e["domain"] else set())
        if keys & orgs:
            log.append({"place_id": e["place_id"], "title": e["raw_name"], "reason": "duplicate_organization"})
            continue
        orgs |= keys
        ranked.append(e)
    return ranked, log


# ============================================================ shared market index
# A Place ID is a location, not a company. Keep one latest observation per
# location and let evaluate_competitors resolve organization-level duplicates.
MARKET_FIELDS = ("placeId", "title", "website", "city", "state", "postalCode",
                 "location", "totalScore", "reviewsCount", "categoryName", "categories",
                 "permanentlyClosed", "temporarilyClosed", "address", "url")


class MarketIndex:
    """Shared, reusable observations from listing and competitor searches.

    ZIP is a useful lookup/grouping key, not a distance boundary. Radius
    queries also include neighboring ZIPs. The dataset is a sampled market,
    never a census; all existing competitor eligibility checks still apply.
    """

    def __init__(self):
        self.places = {}
        self.observed = {}
        self.sources = {}
        self.zip_ids = {}
        self.latitude_ids = {}

    def add(self, places, timestamp, source):
        for p in places:
            pid = p.get("placeId")
            if not pid or not place_lat_lng(p):
                continue
            self.sources.setdefault(pid, set()).add(source)
            if pid in self.observed and timestamp < self.observed[pid]:
                continue
            previous = self.places.get(pid)
            if previous:
                key = (norm_state(previous.get("state")), clean_zip(previous.get("postalCode")))
                self.zip_ids.get(key, set()).discard(pid)
                old_lat, _ = place_lat_lng(previous)
                self.latitude_ids.get(math.floor(old_lat * 10), set()).discard(pid)
            self.places[pid] = {key: p[key] for key in MARKET_FIELDS if key in p}
            self.observed[pid] = timestamp
            key = (norm_state(p.get("state")), clean_zip(p.get("postalCode")))
            self.zip_ids.setdefault(key, set()).add(pid)
            self.latitude_ids.setdefault(math.floor(place_lat_lng(p)[0] * 10), set()).add(pid)

    def nearby(self, lat, lng, radius_miles, state="", zip5=""):
        # ZIP-first lookup followed by all adjacent geographies. Latitude
        # prefilter avoids computing distances to the other side of the country.
        same_zip = self.zip_ids.get((norm_state(state), clean_zip(zip5)), set()) if zip5 else set()
        span = radius_miles / 68.0
        candidates = set(same_zip)
        for bucket in range(math.floor((lat - span) * 10), math.floor((lat + span) * 10) + 1):
            candidates.update(self.latitude_ids.get(bucket, set()))
        ids = sorted(same_zip) + sorted(candidates - same_zip)
        result = []
        for pid in ids:
            p = self.places[pid]
            ll = place_lat_lng(p)
            if ll and abs(lat - ll[0]) <= radius_miles / 68.0 and haversine_miles(lat, lng, *ll) <= radius_miles:
                result.append(p)
        return result


# ============================================================ provider
class BudgetExceeded(Exception):
    pass


class ProviderError(Exception):
    pass


class ApifyProvider:
    """Apify REST API (compass/crawler-google-places + serpdata reviews) with a
    disk cache, bounded retries, a per-run charge cap and a global budget."""

    def __init__(self, token, cache_dir, max_cost_usd, refresh=False,
                 max_age_days=7, tier=None, session=None, log=print):
        self.token = token
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.max_cost = max_cost_usd
        self.refresh = refresh
        self.max_age = max_age_days * 86400
        self.tier = (tier or os.getenv("APIFY_PRICING_TIER") or "FREE").upper()
        self.http = session or requests.Session()
        self.log = log
        self.lock = threading.RLock()
        self.budget_condition = threading.Condition(self.lock)
        self._request_locks = {}
        self._fetched_this_run = set()
        self.spent = 0.0
        self.reserved = 0.0
        self.runs = 0
        self.cache_hits = 0
        self.events = {}
        self.prices = {}
        self.sleep = time.sleep
        self._index = None
        self._market = None
        self._market_seen = set()
        self.uncertain_spend = 0.0
        self.payment_blocked = False

    # -- pricing (public actor metadata; FALLBACK_PRICES if unreachable)
    def price_table(self, actor=ACTOR):
        if actor not in self.prices:
            prices = dict(FALLBACK_PRICES[actor])
            try:
                r = self.http.get(f"{API}/acts/{actor}", timeout=HTTP_TIMEOUT)
                events = r.json()["data"]["pricingInfos"][-1]["pricingPerEvent"]["actorChargeEvents"]
                for name, ev in events.items():
                    tiers = ev.get("eventTieredPricingUsd") or {}
                    price = (tiers.get(self.tier) or tiers.get("FREE") or {}).get("tieredEventPriceUsd")
                    prices[name] = price if price is not None else ev.get("eventPriceUsd") or 0
            except Exception:  # noqa: BLE001
                pass
            self.prices[actor] = prices
        return self.prices[actor]

    def estimate(self, places=0, reviews=0, filtered=False, details=0):
        """compass/crawler-google-places charge."""
        p = self.price_table(ACTOR)
        return (p["apify-actor-start"] + places * p["place-scraped"]
                + (2 * places * p["filter-applied"] if filtered else 0)   # 2 events/place observed
                + details * p["place-details-scraped"] + reviews * p["review-scraped"])

    def estimate_reviews(self, reviews):
        """serpdata reviews charge (billed per review returned)."""
        p = self.price_table(REVIEW_ACTOR)
        return p.get("apify-actor-start", 0) + reviews * p["review"]

    # -- cache
    def _cache_file(self, actor_input, actor=ACTOR):
        # compass keys stay input-only so earlier cached runs remain valid
        payload = actor_input if actor == ACTOR else {"actor": actor, "input": actor_input}
        key = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:24]
        return self.cache_dir / f"{key}.json"

    def cache_index(self):
        """Fresh cache metadata. Synchronize initialization across workers."""
        with self.lock:
            if self._index is None:
                idx = []
                if not self.refresh:
                    for f in sorted(self.cache_dir.glob("*.json")):
                        try:
                            d = json.loads(f.read_text())
                        except (OSError, ValueError):
                            continue
                        if time.time() - d.get("retrieved_epoch", 0) <= self.max_age:
                            idx.append({"actor": d.get("actor", ACTOR), "input": d.get("input") or {},
                                        "path": f, "retrieved_at": d.get("retrieved_at"),
                                        "retrieved_epoch": d.get("retrieved_epoch", 0)})
                self._index = idx
            return list(self._index)

    def market_places(self, lat, lng, radius_miles, state="", zip5=""):
        """Build the market pool once, then incrementally index new observations."""
        with self.lock:
            if self._market is None:
                self._market = MarketIndex()
            for e in self.cache_index():
                if e["actor"] != ACTOR:
                    continue
                key = (e["path"], e.get("retrieved_epoch", 0))
                if key in self._market_seen:
                    continue
                try:
                    places = self.load_items(e)
                except (OSError, ValueError, KeyError):
                    continue
                source = "nearby_search" if e["input"].get("customGeolocation") else "listing_search"
                self._market.add(places, e.get("retrieved_epoch", 0), source)
                self._market_seen.add(key)
            return self._market.nearby(lat, lng, radius_miles, state, zip5)

    @staticmethod
    def load_items(entry):
        return json.loads(Path(entry["path"]).read_text())["items"]

    def run(self, actor_input, worst_case_usd, actor=ACTOR):
        path = self._cache_file(actor_input, actor)
        # Coalesce identical simultaneous inputs, including --refresh runs.
        with self.lock:
            request_lock = self._request_locks.setdefault(path, threading.Lock())
        with request_lock:
            return self._run_cached(actor_input, worst_case_usd, actor, path)

    def _run_cached(self, actor_input, worst_case_usd, actor, path):
        if path.exists() and (not self.refresh or path in self._fetched_this_run):
            try:
                data = json.loads(path.read_text())
                if time.time() - data.get("retrieved_epoch", 0) <= self.max_age:
                    with self.lock:
                        self.cache_hits += 1
                    return data["items"], data["retrieved_at"]
            except (OSError, ValueError, KeyError):
                pass
        if not self.token:
            raise ProviderError("APIFY_TOKEN is not set")
        cap = max(round(worst_case_usd * 1.25 + 0.01, 2), MIN_RUN_CHARGE_CAP)
        with self.budget_condition:
            while True:
                if self.payment_blocked or self.spent + self.uncertain_spend + cap > self.max_cost + 1e-9:
                    raise BudgetExceeded("budget or unsettled provider charge: no further paid run authorized")
                if self.spent + self.uncertain_spend + self.reserved + cap <= self.max_cost + 1e-9:
                    self.reserved += cap
                    break
                self.budget_condition.wait()
        try:
            items, cost, events = self._run_remote(actor_input, worst_case_usd, actor)
        except Exception:
            # A timed-out/failed start or run may have incurred charges. Do not
            # assume it was free or risk a second submission. Cached rows still work.
            with self.lock:
                self.reserved -= cap
                self.uncertain_spend += cap
                self.payment_blocked = True
                self.budget_condition.notify_all()
            raise
        with self.budget_condition:
            self.reserved -= cap
            self.spent += cost
            self.runs += 1
            if cost > cap + 1e-9:
                self.payment_blocked = True
            for k, v in events.items():
                self.events[k] = self.events.get(k, 0) + v
            self.budget_condition.notify_all()
        retrieved, epoch = now_iso(), time.time()
        # Atomic write avoids corrupted caches if a process is interrupted.
        tmp = path.with_name(path.name + f".{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps({"retrieved_at": retrieved, "retrieved_epoch": epoch,
                                   "actor": actor, "input": actor_input, "items": items}))
        with self.lock:
            tmp.replace(path)
            self._fetched_this_run.add(path)
            if self._index is None and self.refresh:
                self._index = []
            if self._index is not None:
                self._index.append({"actor": actor, "input": actor_input, "path": path,
                                    "retrieved_at": retrieved, "retrieved_epoch": epoch})
        return items, retrieved

    def _request(self, method, url, **kw):
        headers = {"Authorization": f"Bearer {self.token}"}
        delay = 2.0
        for attempt in range(MAX_RETRIES + 1):
            try:
                r = self.http.request(method, url, headers=headers, timeout=HTTP_TIMEOUT, **kw)
            except (requests.Timeout, requests.ConnectionError,
                    requests.exceptions.ChunkedEncodingError) as e:   # truncated response: retry
                if method == "POST" or attempt == MAX_RETRIES:
                    raise ProviderError(f"network error on {method}: {type(e).__name__}")
                self.sleep(delay)
                delay *= 2
                continue
            if r.status_code == 429 or r.status_code >= 500:
                if (method == "POST" and r.status_code >= 500) or attempt == MAX_RETRIES:
                    raise ProviderError(f"HTTP {r.status_code} on {method}")
                wait = as_float(r.headers.get("Retry-After")) or delay
                self.sleep(min(wait, 60))
                delay *= 2
                continue
            if r.status_code in (401, 403):
                raise ProviderError(f"HTTP {r.status_code}: Apify token rejected or not permitted")
            if r.status_code == 402:
                raise BudgetExceeded("HTTP 402: Apify account has insufficient credit")
            if r.status_code >= 400:
                try:
                    detail = r.json().get("error", {}).get("message", "")
                except Exception:  # noqa: BLE001
                    detail = r.text[:200]
                detail = " ".join(str(detail).split()).replace(self.token, "***") if self.token else detail
                raise ProviderError(f"HTTP {r.status_code}: {detail[:200]}")
            return r.json()
        raise ProviderError("unreachable")

    def _run_remote(self, actor_input, worst_case_usd, actor=ACTOR):
        # Apify rejects maxTotalChargeUsd below $0.50 (HTTP 400
        # max-total-charge-usd-below-minimum). The run's own input caps
        # (maxCrawledPlacesPerSearch, maxReviews) bound the real charge; the
        # budget guard reserves the worst-case estimate before every run.
        cap = max(round(worst_case_usd * 1.25 + 0.01, 2), MIN_RUN_CHARGE_CAP)
        run = self._request("POST", f"{API}/acts/{actor}/runs",
                            params={"timeout": RUN_TIMEOUT_S, "maxTotalChargeUsd": cap},
                            json=actor_input)["data"]
        run_id = run["id"]
        deadline = time.time() + RUN_TIMEOUT_S + 60
        while run.get("status") in ("READY", "RUNNING", "TIMING-OUT", "ABORTING"):
            if time.time() > deadline:
                try:
                    self._request("POST", f"{API}/actor-runs/{run_id}/abort")
                except (ProviderError, BudgetExceeded):
                    pass
                raise ProviderError("actor run exceeded time limit (aborted)")
            run = self._request("GET", f"{API}/actor-runs/{run_id}", params={"waitForFinish": 60})["data"]
        if run.get("status") != "SUCCEEDED":
            raise ProviderError(f"actor run {run.get('status')}")
        items = self._request("GET", f"{API}/datasets/{run['defaultDatasetId']}/items",
                              params={"clean": "true", "format": "json"})
        # Charges are finalized shortly after SUCCEEDED (observed in the pilot:
        # review-scraped events missing from the first read), so re-read the run.
        self.sleep(3)
        try:
            run = self._request("GET", f"{API}/actor-runs/{run_id}")["data"]
        except ProviderError:
            pass
        events = {k: v for k, v in (run.get("chargedEventCounts") or {}).items() if v}
        prices = self.price_table(actor)
        n_rev = sum(len(i.get("reviews") or []) for i in items)
        events_cost = sum(prices.get(k, 0) * v for k, v in events.items())
        if actor == REVIEW_ACTOR:
            data_cost = self.estimate_reviews(n_rev)
        else:
            data_cost = self.estimate(places=len(items), reviews=n_rev,
                                      filtered="placeMinimumStars" in actor_input,
                                      details=1 if "placeIds" in actor_input else 0)
        # actual charge reported by Apify; never account less than the data returned implies
        cost = max(as_float(run.get("usageTotalUsd")) or 0.0, events_cost, data_cost)
        return items, cost, events

    # -- operations
    def search(self, search_strings, max_places, reuse_query=None):
        """Listing search. If an earlier cached search already contains
        reuse_query (the stable "<domain> <location>" string), reuse it instead
        of paying again when only the website-derived name query changed."""
        inp = {"searchStringsArray": search_strings, "maxCrawledPlacesPerSearch": max_places,
               "language": "en", "maxReviews": 0, "maxImages": 0, "skipClosedPlaces": False}
        if reuse_query and not self._cache_file(inp).exists():
            for e in self.cache_index():
                ss = e["input"].get("searchStringsArray") or []
                if e["actor"] == ACTOR and reuse_query in ss and "customGeolocation" not in e["input"] \
                        and e["input"].get("maxCrawledPlacesPerSearch") == max_places:
                    with self.lock:
                        self.cache_hits += 1
                    return self.load_items(e), e["retrieved_at"]
        return self.run(inp, self.estimate(places=max_places * len(search_strings)))

    def place_with_reviews(self, place_id, max_reviews):
        inp = {"placeIds": [place_id], "maxReviews": max_reviews, "reviewsSort": "newest",
               "reviewsOrigin": "google", "scrapeReviewsPersonalData": True,
               "language": "en", "maxImages": 0}
        return self.run(inp, self.estimate(places=1, details=1, reviews=max_reviews))

    def negative_reviews(self, place_id, max_reviews, continue_token=None):
        """serpdata: only 1–2★ reviews, newest first. A continue token resumes
        after the last review of the previous page, so nothing is billed twice."""
        inp = {"places": [place_id], "maxReviewsPerPlace": max_reviews, "sort": "newest",
               "starRatings": ["1", "2"], "language": "en", "includePersonalData": True}
        if continue_token:
            inp["continueTokens"] = [continue_token]
        return self.run(inp, self.estimate_reviews(max_reviews), actor=REVIEW_ACTOR)

    def cached_place_reviews(self, place_id):
        """Largest cached compass review fetch for this place (pilot data), or None."""
        best = None
        for e in self.cache_index():
            inp = e["input"]
            if e["actor"] == ACTOR and inp.get("placeIds") == [place_id] and inp.get("maxReviews"):
                if best is None or inp["maxReviews"] > best["input"]["maxReviews"]:
                    best = e
        return best

    def cached_nearby(self, lat, lng, max_offset_miles):
        """Cached competitor searches centred within max_offset_miles of (lat, lng)."""
        out = []
        for e in list(self.cache_index()):
            geo = e["input"].get("customGeolocation") or {}
            if e["actor"] != ACTOR or geo.get("type") != "Point":
                continue
            c_lng, c_lat = (float(x) for x in geo["coordinates"])
            off = haversine_miles(lat, lng, c_lat, c_lng)
            if off <= max_offset_miles:
                out.append((round(off, 2), geo.get("radiusKm", 0) / 1.609344, e))
        return sorted(out, key=lambda t: (t[0], -t[1]))

    def nearby_dentists(self, lat, lng, radius_miles, max_places):
        inp = {"searchStringsArray": ["dentist"], "maxCrawledPlacesPerSearch": max_places,
               "customGeolocation": {"type": "Point", "coordinates": [lng, lat],
                                     "radiusKm": round(radius_miles * 1.609344, 2)},
               "placeMinimumStars": "four", "skipClosedPlaces": True,
               "language": "en", "maxReviews": 0, "maxImages": 0}
        return self.run(inp, self.estimate(places=max_places, filtered=True))

    def credit_status(self):
        """Remaining monthly usage (USD) from GET /v2/users/me/limits, or None."""
        if not self.token:
            return None
        try:
            d = self._request("GET", f"{API}/users/me/limits")["data"]
            limit = d["limits"]["maxMonthlyUsageUsd"]
            used = d["current"]["monthlyUsageUsd"]
            return {"max_monthly_usage_usd": limit, "monthly_usage_usd": round(used, 4),
                    "remaining_usd": round(limit - used, 4)}
        except Exception as e:  # noqa: BLE001
            return {"error": str(e)[:120]}


# ============================================================ per-row pipeline
def fetch_negative_reviews(provider, place, a):
    """Newest 1–2★ reviews for the matched listing. Returns (reviews, complete).

    complete=True means the selection is established: either all negative
    reviews were seen or at least NEGATIVE_TARGET text reviews were collected
    from a newest-first stream (so they are the most recent ones)."""
    pid = place["placeId"]
    total = int(place.get("reviewsCount") or 0)
    dist = place.get("reviewsDistribution") or {}
    neg_total = (int(dist.get("oneStar") or 0) + int(dist.get("twoStar") or 0)) if dist else None
    a["negatives_on_listing"] = "" if neg_total is None else neg_total
    if total == 0 or neg_total == 0:
        a["reviews_source"] = "none_on_listing"
        return [], True

    def enough(revs):
        return sum(1 for r in revs if r.get("stars") in (1, 2)
                   and len(re.findall(r"\w+", r.get("text") or "")) >= 3) >= NEGATIVE_TARGET

    cached = provider.cached_place_reviews(pid)        # never pay twice for the pilot rows
    if cached:
        items = provider.load_items(cached)
        revs = next((i.get("reviews") or [] for i in items if i.get("placeId") == pid), [])
        asked = cached["input"]["maxReviews"]
        if len(revs) >= total or len(revs) < asked or enough(revs):
            a["reviews_source"] = f"compass_cache({len(revs)} newest)"
            a["reviews_scanned"] = len(revs)
            return revs, True

    revs, token, seen = [], None, set()
    try:
        if os.getenv("ENRICH_REVIEW_SOURCE", "serpdata").lower() == "compass":
            raise ProviderError("disabled by ENRICH_REVIEW_SOURCE=compass")
        for size in REVIEW_PAGES:
            items, ts = provider.negative_reviews(pid, size, token)
            a["retrieved_at"] = ts
            rows = [i for i in items if i.get("placeId") == pid]
            if not rows:
                raise ProviderError("review response did not identify requested Place ID")
            got = 0
            for row in rows:
                for r in row.get("reviews") or []:
                    if r.get("reviewId") in seen:
                        continue
                    seen.add(r.get("reviewId"))
                    got += 1
                    revs.append({"reviewId": r.get("reviewId"), "stars": r.get("rating"),
                                 "publishedAtDate": r.get("publishedAt"), "name": r.get("authorName"),
                                 "text": r.get("text") or "", "reviewUrl": r.get("reviewUrl") or "",
                                 "reviewOrigin": "Google"})
            token = rows[-1].get("continueToken") if rows else None
            exhausted = not token
            if token and got == 0:
                raise ProviderError("review pagination made no progress")
            if exhausted or enough(revs):
                a["reviews_source"] = f"serpdata({len(revs)} negatives)"
                a["reviews_scanned"] = len(revs)
                return revs, True
        a["reviews_source"] = f"serpdata({len(revs)} negatives, page limit)"
        a["reviews_scanned"] = len(revs)
        return revs, False
    except ProviderError as e:
        a["flags"].append(f"serpdata_failed:{str(e)[:60]}")
        forced = os.getenv("ENRICH_REVIEW_SOURCE", "serpdata").lower() == "compass"
        if not forced and os.getenv("ENRICH_COMPASS_REVIEW_FALLBACK", "off").lower() in ("off", "0", "false"):
            raise   # row kept as provider_error; no silent switch to the costlier path

    # fallback: compass newest-first, sized from the listing's negative share
    cap = min(total, REVIEW_CAP)
    need = cap if not neg_total else min(cap, math.ceil(NEGATIVE_TARGET * total / neg_total * 1.3))
    first = next((n for n in COMPASS_REVIEW_STEPS if n >= need), cap)
    steps = sorted({min(cap, n) for n in COMPASS_REVIEW_STEPS if n >= first} | {min(cap, first)})
    revs = []
    for n in steps:
        items, ts = provider.place_with_reviews(pid, n)
        a["retrieved_at"] = ts
        revs = next((i.get("reviews") or [] for i in items if i.get("placeId") == pid), [])
        if len(revs) >= total or len(revs) < n or enough(revs):
            a["reviews_source"] = f"compass({n} newest)"
            a["reviews_scanned"] = len(revs)
            return revs, True
    a["reviews_source"] = f"compass({steps[-1]} newest, cap)"
    a["reviews_scanned"] = len(revs)
    return revs, False


def rank_local_pool(prospect, pool):
    """Choose the smallest allowed radius with three distinct eligible practices."""
    ranked, excl = [], []
    for radius in RADII_MILES:
        ranked, excl = evaluate_competitors(prospect, pool, radius)
        if len(ranked) >= 3:
            break
    return ranked, excl, radius


def shared_competitor_pool(provider, prospect):
    ll = place_lat_lng(prospect)
    if not ll:
        return []
    pool = provider.market_places(*ll, RADII_MILES[-1], prospect.get("state", ""), prospect.get("postalCode", ""))
    aliases = set(prospect.get("_domain_aliases", [])) - {""}
    return [p for p in pool if p.get("placeId") == prospect.get("placeId") or place_domain(p) not in aliases]


def find_competitors(provider, prospect, ll, a):
    """Rank the shared market first; pay only for remaining coverage gaps."""
    shared = getattr(provider, "market_places", None)
    pool = []
    if shared:
        pool = shared_competitor_pool(provider, prospect)
        source = "shared_market_index"
    else:
        # Existing fixture/provider interface, used in offline tests.
        for _, _, entry in provider.cached_nearby(*ll, REUSE_CENTER_MILES):
            pool.extend(provider.load_items(entry))
        source = "reused_cache"
    ranked, excl, radius = rank_local_pool(prospect, pool)
    if pool:
        a["competitor_search"].append({"radius_mi": radius, "source": source,
                                       "pool_size": len(pool), "eligible": len(ranked)})
    if len(ranked) < 3:
        for search_radius in RADII_MILES:
            try:
                found, _ = provider.nearby_dentists(*ll, search_radius, COMPETITOR_PLACES)
            except (BudgetExceeded, ProviderError) as error:
                a["flags"].append("competitor_search_incomplete")
                a["competitor_search"].append({"radius_mi": search_radius, "source": "search_error",
                                               "error": str(error)[:120]})
                break
            if shared:
                pool = shared_competitor_pool(provider, prospect)
            else:
                pool.extend(found)
            ranked, excl, radius = rank_local_pool(prospect, pool)
            a["competitor_search"].append({"radius_mi": search_radius, "source": "search",
                                           "returned": len(found), "eligible": len(ranked)})
            if len(ranked) >= 3:
                break
    a["competitor_exclusions"] = dict(Counter(e["reason"] for e in excl))
    return ranked[:3]


def process_row(idx, row, provider, site_lookup=None, skip_competitors_at=None, defer_competitors=False):
    a = {"row_id": idx, "input_domain": row.get("domain", ""), "domain": "", "status": "",
         "flags": [], "error": "", "retrieved_at": "", "matched_company_name": "",
         "place_id": "", "google_url": "", "listing_match_evidence": "", "current_rating": "",
         "review_count": "", "business_status": "", "category": "", "lat": "", "lng": "",
         "reviews_scanned": 0, "reviews_window_complete": "", "negative_reviews_found": 0,
         "rating_only_negatives": 0, "selected_reviews": [], "competitors": [],
         "competitor_search": [], "competitor_exclusions": {}}
    domain = normalize_domain(row.get("domain"))
    city, state, zip5 = norm_city(row.get("city")), norm_state(row.get("state")), clean_zip(row.get("zip"))
    a["domain"] = domain
    if not domain:
        a["status"], a["error"] = "invalid_domain", "domain missing, malformed or a shared/directory host"
        return a
    if not zip5:
        a["flags"].append("zip_missing")
    if not state:
        a["flags"].append("state_missing_or_invalid")
    try:
        # 1. identity + listing
        site = (site_lookup or fetch_site_identity)(domain)
        a["website_check"] = site.get("status")
        aliases = [site["final_domain"]] if site.get("final_domain") else []
        loc = " ".join(x for x in [row.get("city", "").strip(), state or row.get("state", ""), zip5] if x)
        queries = [f"{n} {loc}" for n in site.get("names", [])[:1]] + [f"{domain} {loc}"]
        places, ts = provider.search(queries, RESOLVE_PLACES, reuse_query=queries[-1])
        res = resolve_listing(places, domain, aliases, city, state, zip5, site.get("names", []),
                              site.get("street_keys", []))
        if res["status"] != "matched":
            fb_places, ts = provider.search([f"dentist {loc}"], FALLBACK_PLACES)
            res2 = resolve_listing(places + fb_places, domain, aliases, city, state, zip5, site.get("names", []),
                                   site.get("street_keys", []))
            res2["evidence"]["fallback_search"] = True
            res = res2
        ev = dict(res["evidence"])
        if len(ev.get("rejected", [])) > 15:          # keep the audit cell valid JSON and readable
            ev["rejected_total"] = len(ev["rejected"])
            ev["rejected"] = ev["rejected"][:15]
        a["listing_match_evidence"] = json.dumps(ev, ensure_ascii=False)
        a["retrieved_at"] = ts
        if res["status"] != "matched":
            a["status"] = res["status"]
            return a
        place = res["place"]
        a["place_id"] = place["placeId"]

        # 2. current rating / status from the fresh search result (no extra call)
        detail = place
        total = int(detail.get("reviewsCount") or 0)
        a.update(matched_company_name=clean_name(detail.get("title"), detail.get("city")),
                 google_url=detail.get("url") or "", current_rating=detail.get("totalScore"),
                 review_count=total, category=detail.get("categoryName") or "",
                 business_status=("permanently_closed" if detail.get("permanentlyClosed") else
                                  "temporarily_closed" if detail.get("temporarilyClosed") else "operational"))
        ll = place_lat_lng(detail)
        a["lat"], a["lng"] = ll if ll else ("", "")
        if is_closed(detail):
            a["status"] = "listing_closed"
            return a
        rating = as_float(detail.get("totalScore"))
        if rating is None or rating >= 4.0:
            a["flags"].append("rating_not_below_4")

        # 3. newest 1–2★ reviews
        reviews, complete = fetch_negative_reviews(provider, place, a)
        sel = select_negative_reviews(reviews, max_out=CANDIDATE_POOL)
        a["reviews_window_complete"] = complete
        a["negative_reviews_found"] = sel["negatives_found"]
        a["rating_only_negatives"] = sel["rating_only"]
        a["review_candidates"] = [{
            "review_id": r["_key"], "reviewer": short_reviewer_name(r.get("name")),
            "stars": r.get("stars"), "published_at": r.get("publishedAtDate"),
            "review_url": r.get("reviewUrl") or "", "text": (r.get("text") or "").strip(),
            "text_hash": text_hash(r.get("text")),
        } for r in sel["selected"]]
        # final selection (up to 5) and insufficient_reviews happen in apply_summaries

        # 4. competitors
        if not ll:
            a["flags"].append("no_coordinates")
        elif skip_competitors_at is not None and rating is not None and rating >= skip_competitors_at:
            a["flags"].append(f"competitors_skipped_rating_at_or_above_{skip_competitors_at:g}")
        else:
            prospect = {k: detail[k] for k in MARKET_FIELDS if k in detail}
            prospect["placeId"] = place["placeId"]
            prospect["_domain_aliases"] = list({domain} | set(aliases))
            if defer_competitors:
                a["_prospect"] = prospect
            else:
                a["competitors"] = find_competitors(provider, prospect, ll, a)
        if not defer_competitors and len(a["competitors"]) < 3 and not any(f.startswith("competitors_skipped") for f in a["flags"]):
            a["flags"].append("insufficient_competitors")
        a["status"] = "processed"
    except BudgetExceeded as e:
        a["status"], a["error"] = "budget_exceeded", str(e)
    except ProviderError as e:
        a["status"], a["error"] = "provider_error", str(e)
    except Exception as e:  # noqa: BLE001  one row never stops the batch
        a["status"], a["error"] = "error", f"{type(e).__name__}: {str(e)[:200]}"
    return a


# ============================================================ summaries
def load_summaries(path):
    out = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if d.get("review_id") and d.get("summary"):
                out[(d["review_id"], d.get("text_hash", ""))] = d["summary"].strip().rstrip(".")
    return out


def apply_summaries(audits, summaries):
    """Choose the newest up-to-5 negative reviews that state a complaint and
    attach validated summaries. Reviews marked SKIP (no complaint stated) are
    passed over in favour of the next-newest candidate. Returns the reviews
    that still need a summary."""
    todo = []
    for a in audits:
        if "review_candidates" not in a:
            continue
        chosen, skipped = [], 0
        for r in a["review_candidates"]:
            if len(chosen) >= MAX_REVIEWS_OUT:
                break
            s = summaries.get((r["review_id"], r["text_hash"]))
            if s == SKIP_SUMMARY:
                skipped += 1
                continue
            ok, why = validate_summary(s) if s else (False, "missing")
            r["summary"] = s if ok else ""
            chosen.append(r)
            if not ok:
                todo.append({"review_id": r["review_id"], "text_hash": r["text_hash"],
                             "stars": r["stars"], "text": r["text"],
                             **({"previous_invalid": s, "problem": why} if s else {})})
        a["selected_reviews"] = chosen
        a["skipped_no_complaint"] = skipped
        a["flags"] = [f for f in a["flags"] if f not in ("insufficient_reviews", "review_window_truncated")]
        if len(chosen) < MIN_REVIEWS_OUT:
            a["flags"].append("insufficient_reviews")
            if a.get("reviews_window_complete") is False:
                a["flags"].append("review_window_truncated")
    return todo


# ============================================================ io
def read_input(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        cols = [c.strip().lower() for c in (reader.fieldnames or [])]
        missing = [c for c in REQUIRED_COLUMNS if c not in cols]
        if missing:
            raise SystemExit(f"Input schema error: missing column(s) {missing}; "
                             f"required: {REQUIRED_COLUMNS}")
        rows = []
        for raw in reader:
            rows.append({k.strip().lower(): (v if v is not None else "") for k, v in raw.items() if k})
    return rows


def write_outputs(rows, audits, out_path, audit_path):
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=OUTPUT_COLUMNS)
        w.writeheader()
        for row, a in zip(rows, audits):
            done = [r for r in a["selected_reviews"] if r.get("summary")]
            comps = [c["name"] for c in a["competitors"]] + ["", "", ""]
            w.writerow({"domain": row.get("domain", ""), "city": row.get("city", ""),
                        "state": row.get("state", ""), "zip": row.get("zip", ""),
                        "bad_reviews": format_bad_reviews(done),
                        "competitor_1": comps[0], "competitor_2": comps[1], "competitor_3": comps[2]})
    cols = ["row_id", "input_domain", "domain", "matched_company_name", "place_id", "google_url",
            "listing_match_evidence", "current_rating", "review_count", "business_status", "category",
            "lat", "lng", "reviews_source", "negatives_on_listing", "reviews_scanned", "reviews_window_complete", "negative_reviews_found",
            "rating_only_negatives", "skipped_no_complaint", "bad_review_count", "review_ids", "review_dates", "review_ratings",
            "review_urls", "review_reviewers", "review_summaries", "competitor_count",
            "competitor_place_ids", "competitor_names_raw", "competitor_names", "competitor_ratings",
            "competitor_review_counts", "competitor_distances_mi", "competitor_relevance",
            "competitor_reputation", "competitor_categories", "competitor_urls", "competitor_search",
            "competitor_exclusions", "status", "flags", "error", "retrieved_at", "website_check"]
    with open(audit_path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for a in audits:
            rv = [r for r in a["selected_reviews"] if r.get("summary")]
            cp = a["competitors"]
            j = " | ".join
            flags = list(a["flags"])
            if len(rv) < len(a["selected_reviews"]):
                flags.append("summaries_pending")
            w.writerow({**a,
                        "bad_review_count": len(rv),
                        "review_ids": j(r["review_id"] for r in rv),
                        "review_dates": j(str(r["published_at"]) for r in rv),
                        "review_ratings": j(str(r["stars"]) for r in rv),
                        "review_urls": j(r["review_url"] for r in rv),
                        "review_reviewers": j(r["reviewer"] for r in rv),
                        "review_summaries": j(r["summary"] for r in rv),
                        "competitor_count": len(cp),
                        "competitor_place_ids": j(c["place_id"] for c in cp),
                        "competitor_names_raw": j(c["raw_name"] for c in cp),
                        "competitor_names": j(c["name"] for c in cp),
                        "competitor_ratings": j(str(c["rating"]) for c in cp),
                        "competitor_review_counts": j(str(c["reviews"]) for c in cp),
                        "competitor_distances_mi": j(str(c["distance_mi"]) for c in cp),
                        "competitor_relevance": j(str(c["relevance"]) for c in cp),
                        "competitor_reputation": j(str(c["reputation"]) for c in cp),
                        "competitor_categories": j(str(c["category"]) for c in cp),
                        "competitor_urls": j(str(c["url"] or "") for c in cp),
                        "competitor_search": json.dumps(a["competitor_search"]),
                        "competitor_exclusions": json.dumps(a["competitor_exclusions"]),
                        "flags": ";".join(dict.fromkeys(flags))})


def estimate_report(n_rows, provider):
    listing = 0.0082                       # pilot actual: mean of 7 listing searches
    reviews = provider.estimate_reviews(NEGATIVE_TARGET + 4)
    competitor = provider.estimate(places=COMPETITOR_PLACES, filtered=True)
    exp = listing + reviews + 1.1 * competitor
    worst = provider.estimate(places=2 * RESOLVE_PLACES) + provider.estimate(places=FALLBACK_PLACES) \
        + provider.estimate_reviews(sum(REVIEW_PAGES)) + len(RADII_MILES) * competitor
    return {"rows": n_rows, "pricing_tier": provider.tier,
            "prices_usd": {ACTOR: provider.price_table(ACTOR), REVIEW_ACTOR: provider.price_table(REVIEW_ACTOR)},
            "expected_per_row_usd": round(exp, 4), "worst_case_per_row_usd": round(worst, 4),
            "expected_total_usd": round(exp * n_rows, 2), "worst_case_total_usd": round(worst * n_rows, 2),
            "assumptions": f"expected: listing search ~${listing}, <= {NEGATIVE_TARGET + 4} 1-2 star reviews, "
                           f"1.1 competitor searches of {COMPETITOR_PLACES} places; worst: listing fallback, "
                           f"{sum(REVIEW_PAGES)} reviews, {len(RADII_MILES)} competitor radii. Cached rows and "
                           f"rows reusing a cached nearby search cost less; --skip-competitors-at-rating saves "
                           f"the competitor search for rows at or above that rating.",
            "credit": provider.credit_status()}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input")
    ap.add_argument("output")
    ap.add_argument("--audit", help="audit CSV path (default: <output stem>_audit.csv)")
    ap.add_argument("--max-cost-usd", type=float, default=float(os.getenv("ENRICH_MAX_COST_USD", "2")),
                    help="hard budget for new paid requests in this invocation (default 2)")
    ap.add_argument("--estimate", action="store_true", help="print the cost estimate and exit (no paid calls)")
    ap.add_argument("--refresh", action="store_true", help="ignore cached provider data (fresh reviews/ratings)")
    ap.add_argument("--finalize-only", action="store_true", help="apply summaries to saved fetch results; no network or paid calls")
    ap.add_argument("--max-cache-age-days", type=float, default=7)
    ap.add_argument("--limit", type=int, help="process only the first N rows (others are output blank)")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--skip-competitors-at-rating", type=float, default=None,
                    help="skip the paid competitor search when the verified listing rating is at or above "
                         "this value (e.g. 4.0 for campaigns targeting practices rated below 4.0)")
    args = ap.parse_args(argv)

    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
    except ImportError:
        pass
    token = os.getenv("APIFY_TOKEN", "").strip()
    in_path, out_path = Path(args.input), Path(args.output)
    if not in_path.exists():
        raise SystemExit(f"Input file not found: {in_path}")
    audit_path = Path(args.audit) if args.audit else out_path.with_name(out_path.stem + "_audit.csv")
    work = out_path.with_name(out_path.stem + "_work")
    work.mkdir(parents=True, exist_ok=True)
    rows = read_input(in_path)
    cache_dir = Path(os.getenv("ENRICH_CACHE_DIR", str(ROOT / "data" / "cache" / "part5")))
    provider = ApifyProvider(token, cache_dir, args.max_cost_usd, refresh=args.refresh,
                             max_age_days=args.max_cache_age_days)

    if args.estimate:
        n = min(len(rows), args.limit or len(rows))
        print(json.dumps(estimate_report(n, provider), indent=2))
        if not token:
            print("NOTE: APIFY_TOKEN is not set; credit balance could not be checked.")
        return 0
    if not token and not args.finalize_only:
        print("WARNING: APIFY_TOKEN is not set — only cached rows can be processed; "
              "others will be marked provider_error. Set APIFY_TOKEN (see .env.example).")

    state_path = work / "fetch_state.json"
    fingerprint = hashlib.sha256(json.dumps(rows, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    if args.finalize_only:
        if args.refresh:
            raise SystemExit("--finalize-only cannot be combined with --refresh")
        if not state_path.exists():
            raise SystemExit("No saved fetch state; run the fetch phase first")
        state = json.loads(state_path.read_text())
        if state.get("input_fingerprint") != fingerprint:
            raise SystemExit("Input changed since fetch; use a new fetch/output")
        audits = state["audits"]
    else:
        limit = args.limit or len(rows)
        print(f"[{now_iso()}] {len(rows)} rows, processing {min(limit, len(rows))}; "
              f"budget {args.max_cost_usd:.2f} USD; refresh={args.refresh}", flush=True)
        audits = [None] * len(rows)
        done = [0]
        lock = threading.Lock()

        def task(i):
            a = process_row(i + 1, rows[i], provider, skip_competitors_at=args.skip_competitors_at_rating,
                            defer_competitors=True)
            with lock:
                done[0] += 1
                print(f"  [{done[0]}/{limit}] row {i + 1} {a['domain'] or rows[i].get('domain')}: {a['status']}"
                      f"{' ' + ';'.join(a['flags']) if a['flags'] else ''}{' — ' + a['error'] if a['error'] else ''}",
                      flush=True)
            return i, a

        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            for i, a in pool.map(task, range(min(limit, len(rows)))):
                audits[i] = a
        for i in range(len(rows)):
            if audits[i] is None:
                audits[i] = {"row_id": i + 1, "input_domain": rows[i].get("domain", ""), "status": "not_processed_limit",
                             "flags": [], "error": "", "selected_reviews": [], "competitors": [],
                             "competitor_search": [], "competitor_exclusions": {}}

        # All listing searches have now populated the shared market. Fill only
        # missing coverage, in a deterministic geographic order, then re-rank
        # against all observations collected by the batch.
        eligible = sorted((a for a in audits if a.get("_prospect")), key=lambda a: (
            norm_state(a["_prospect"].get("state")), clean_zip(a["_prospect"].get("postalCode")), a["row_id"]))
        for a in eligible:
            try:
                a["competitors"] = find_competitors(provider, a["_prospect"], place_lat_lng(a["_prospect"]), a)
            except Exception as error:
                a["flags"].append("competitor_search_incomplete")
                a["competitor_search"].append({"source": "error", "error": type(error).__name__})
        if getattr(provider, "market_places", None):
            for a in eligible:
                try:
                    pool = shared_competitor_pool(provider, a["_prospect"])
                    ranked, exclusions, radius = rank_local_pool(a["_prospect"], pool)
                    a["competitors"] = ranked[:3]
                    a["competitor_search"].append({"source": "final_shared_market", "radius_mi": radius,
                                                   "pool_size": len(pool), "eligible": len(ranked)})
                    a["competitor_exclusions"] = dict(Counter(e["reason"] for e in exclusions))
                    if len(ranked) >= 3:
                        a["flags"] = [f for f in a["flags"] if f != "competitor_search_incomplete"]
                except Exception as error:
                    a["flags"].append("competitor_search_incomplete")
        for a in audits:
            a.pop("_prospect", None)
            if a["status"] == "processed" and len(a["competitors"]) < 3 and not any(
                    f.startswith("competitors_skipped") for f in a["flags"]):
                a["flags"].append("insufficient_competitors")
        tmp = state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"input_fingerprint": fingerprint, "audits": audits}, ensure_ascii=False))
        tmp.replace(state_path)

    summaries = load_summaries(work / "summaries.jsonl")
    todo = apply_summaries(audits, summaries)
    todo_path = work / "summaries_todo.jsonl"
    with open(todo_path, "w", encoding="utf-8") as f:
        for t in todo:
            f.write(json.dumps(t, ensure_ascii=False) + "\n")
    write_outputs(rows, audits, out_path, audit_path)

    statuses = {}
    for a in audits:
        statuses[a["status"]] = statuses.get(a["status"], 0) + 1
    summary = {"finished_at": now_iso(), "input": str(in_path), "output": str(out_path),
               "audit": str(audit_path), "rows": len(rows), "statuses": statuses,
               "with_3plus_reviews": sum(1 for a in audits if sum(1 for r in a["selected_reviews"] if r.get("summary")) >= 3),
               "with_3_competitors": sum(1 for a in audits if len(a["competitors"]) >= 3),
               "summaries_pending": len(todo), "paid_runs": provider.runs, "cache_hits": provider.cache_hits,
               "charged_events": provider.events, "cost_usd_this_invocation": round(provider.spent, 4),
               "pricing_tier": provider.tier,
               "uncertain_charge_reserve_usd": round(getattr(provider, "uncertain_spend", 0), 4),
               "finalize_only": args.finalize_only}
    (work / "run_summary.json").write_text(json.dumps(summary, indent=2))
    with open(work / "usage_log.jsonl", "a", encoding="utf-8") as f:   # one line per invocation
        f.write(json.dumps({k: summary[k] for k in ("finished_at", "rows", "paid_runs", "cache_hits",
                                                    "charged_events", "cost_usd_this_invocation",
                                                    "pricing_tier")}) + "\n")
    print(json.dumps(summary, indent=2))
    if todo:
        print(f"\nSUMMARIES NEEDED: {len(todo)} reviews in {todo_path}\n"
              f"Write one JSON line per review to {work / 'summaries.jsonl'} "
              f'({{"review_id", "text_hash", "summary"}}), then rerun with --finalize-only.')
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())

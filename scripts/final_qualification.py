"""Stage 2b: final qualification decision engine.

Combines:
  * data/processed/qualification_results.csv  (Stage-1 screening, all records)
  * data/raw/google_maps.csv                  (categories, place type, owner field,
                                               closure flags, hours)
  * data/raw/nppes_dental_practices.csv       (cross-source linkage, NPIs,
                                               legal names, extra locations)
  * data/cache/sites/*.json                   (website evidence from
                                               verify_practices.py)
  * data/manual/research_overrides.csv        (documented manual web research)

and writes the Part 2 deliverables:
  data/processed/verified_qualification.csv   every evaluated listing
  data/processed/qualified_leads.csv          one row per qualified company
  data/processed/unverified_leads.csv         unresolved companies + reason
  data/processed/final_rejected_leads.csv     rejected listings + reason
  data/reports/final_qualification_report.json

Status semantics (exactly three):
  qualified  - every mandatory criterion is supported by recorded evidence
  rejected   - a specific disqualifying fact is recorded (incl. duplicate
               listings of a company that is already represented)
  unverified - no disqualifying fact found, but at least one mandatory
               criterion lacks evidence (named in rejection_reason/notes)
"""

import csv
import json
import re
import socket
import sys
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    DSO_DOMAINS, GENERIC_BRANDS, REFERRAL_HOSTS, TARGET_STATES,
    address_key, ascii_lower, get_host, is_builder_host, is_shared_host, is_true,
    match_brands, name_tokens, norm_phone, norm_state, norm_zip,
    normalize, registered_domain,
)

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "data" / "raw"
PROCESSED = ROOT / "data" / "processed"
REPORTS = ROOT / "data" / "reports"
CACHE = ROOT / "data" / "cache"
MANUAL = ROOT / "data" / "manual"

SCREENING = PROCESSED / "qualification_results.csv"
GOOGLE_RAW = RAW / "google_maps.csv"
NPPES_RAW = RAW / "nppes_dental_practices.csv"
SITES = CACHE / "sites"
OVERRIDES = MANUAL / "research_overrides.csv"
OFFICIALS = PROCESSED / "nppes_authorized_officials.csv"

OUTPUT_FIELDS = [
    "company_name", "website", "domain", "city", "state", "zip", "phone",
    "place_id", "npi", "source", "rating", "ownership_status",
    "dso_affiliation", "location_count", "website_status", "business_status",
    "duplicate_status", "qualification_status", "rejection_reason",
    "evidence_urls", "qualification_notes",
    # audit / traceability extras
    "listing_id", "company_id", "address", "category", "screening_status",
    "linked_npis", "nppes_legal_names", "location_evidence",
    "ownership_evidence", "verification_methods", "website_access_status",
]

TOLL_FREE = {"800", "833", "844", "855", "866", "877", "888"}

NUM_WORDS = {
    "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
    "fifteen": 15, "twenty": 20, "dozens of": 24,
}

STRONG_DSO_TEXT = re.compile(
    r"(dental (support|service|services|management) organi[sz]ation|"
    r"non-clinical (business |administrative )?(support )?services|"
    r"business support services to|support services to independently owned|"
    r"(member|part) of the [A-Z][\w&' ]{2,40} (family|network) of)",
    re.IGNORECASE,
)

INSTITUTION_NAME_RULES = [
    ("hospital_or_health_system", re.compile(
        r"\b(hospital|medical center|health system|northwell|jackson memorial|"
        r"ambulatory care|department of (dentistry|dental medicine)|"
        r"ur medicine|eastman dental|rrh|rochester regional|ahn dentistry|"
        r"ut southwestern|bronxcare|allegheny general)\b")),
    ("university_or_dental_school", re.compile(
        r"\b(university of|university at|college of dent\w*|school of dent\w*|"
        r"dental school|dental medicine at|residency|faculty (dental )?practice)\b")),
    ("community_health_center", re.compile(
        r"\b(community health|health centers?\b|family health|fqhc|"
        r"federally qualified|clinica de|la clinica|public health|"
        r"health department|county health|floridahealth|vna|"
        r"circle of care|wic program|food distribution|gpha|"
        r"elica health|altamed|father joe|crusader community|christian dental clinic|"
        r"free (dental )?clinic|charitable|"
        r"institute for family health|sdaihc|bms family)\b")),
    ("dental_laboratory_or_supplier", re.compile(
        r"\b(dental lab\w*|handpiece|dental supply|dental equipment|"
        r"denture lab|diversified dental services)\b")),
    ("association_directory_or_referral", re.compile(
        r"\b(dental society|dental association|1800 ?dentist|"
        r"1-800-dentist|emergency dentist 24|referral)\b")),
    ("staffing_or_non_patient_facing", re.compile(
        r"\b(temp agency|staffing|fill-? ?in|dental marketing)\b")),
]

INSTITUTION_CATEGORIES = {
    "community health center": "community_health_center",
    "medical clinic": "community_health_center_or_medical_clinic",
    "medical center": "hospital_or_health_system",
    "medical group": "community_health_center_or_medical_clinic",
    "medical office": "community_health_center_or_medical_clinic",
    "hospital": "hospital_or_health_system",
    "university": "university_or_dental_school",
    "temp agency": "staffing_or_non_patient_facing",
    "dental laboratory": "dental_laboratory_or_supplier",
}

SITE_INSTITUTION_TEXT = re.compile(
    r"(federally qualified health cent|\bFQHC\b|sliding (fee|scale)|non-?profit|501\(c\)|"
    r"community health cent(er|re))", re.IGNORECASE)

# Owner/founder statement: requires a named dentist ("Dr. Smith" or
# "Jane Smith, DDS") in the same excerpt. "private practice" alone is NOT
# evidence — it appears in bios ("practiced in private practice before
# joining our team").
OWNER_SIGNAL = re.compile(
    r"\b(owner|co-owner|owns|founded|founder|founding dentist|"
    r"established (the|this|our|his|her) practice|opened (his|her|their|the|our) "
    r"(own )?(practice|office)|purchased (the|this) practice|took over the practice|"
    r"acquired (the|this) practice|(started|began|built) (his|her|their) (own )?(dental )?practice|"
    r"lead dentist|principal dentist|practice owner|proprietor|has owned)\b",
    re.IGNORECASE)
OFFICIAL_OWNER_TITLE = re.compile(
    r"\b(owner|co-owner|president|principal|proprietor|sole member|managing member|"
    r"member|partner|shareholder)\b", re.IGNORECASE)
OFFICIAL_CORPORATE_TITLE = re.compile(
    r"\b(cfo|chief financial|controller|vp|vice president|general counsel|"
    r"compliance|credentialing|licensing|revenue cycle|director of operations)\b",
    re.IGNORECASE)
INDEP_EXPLICIT = re.compile(
    r"(privately[- ]owned|independently[- ]owned|family[- ]owned|"
    r"(locally|doctor|dentist|woman|women|veteran|family)( and [a-z]+)?[- ]owned|"
    r"not a (corporate|chain)|"
    r"non-corporate|(we are|is) an? independent (dental )?(practice|office))",
    re.IGNORECASE)
NAMED_DENTIST = re.compile(
    r"(\bDr\.?\s+[A-Z][a-zA-Z'\-]{2,}|[A-Z][a-zA-Z'\-]+,?\s+(D\.?D\.?S|D\.?M\.?D)\b)")
NOT_OWNERSHIP_CONTEXT = re.compile(
    r"(job|hiring|candidate|position|apply now|careers?|salary|"
    r"management compan|network|insurance|dental plan)", re.IGNORECASE)
# Site text showing the business is not a patient-facing practice.
NON_PRACTICE_SITE_TEXT = re.compile(
    r"(dental (network|benefits?|plan) management|network management compan|"
    r"dental hmo|dental benefits? (company|provider)|nominate a dentist)",
    re.IGNORECASE)


# --------------------------------------------------------------------- io
def read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def write_csv(path, rows, fields):
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def similarity(a, b):
    a, b = " ".join(name_tokens(a)), " ".join(name_tokens(b))
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def is_self_description(body, match):
    """Independence phrase must describe this practice: a site badge in
    Title Case ("Locally Owned & Operated") or preceded by our/we/as a/is a.
    Bios ("worked in a small family owned practice") and patient reviews
    ("It's a family owned dental ... I would recommend") do not count."""
    before = body[max(0, match.start() - 45): match.start()]
    window = body[max(0, match.start() - 150): match.end() + 150]
    if re.search(r"(recommend|review|stars?\b|worked|previously|for the past|"
                 r"before joining|spent \w+ years)", window, re.I):
        return False
    text = match.group(0)
    if text[:1].isupper() and all(w[:1].isupper() or w in ("and", "&", "-") for w in re.split(r"[\s-]+", text) if w):
        return True
    return bool(re.search(r"\b(our|we|we're|we are|as an?|is an?|are an?|proudly|proud to be)\b[\w\s,&-]{0,30}$",
                          before, re.I))


GENERIC_PRACTICE_WORDS = {
    "dental", "dentistry", "dentist", "dentists", "family", "care", "group",
    "center", "centre", "clinic", "office", "smile", "smiles", "cosmetic",
    "general", "associates", "specialty", "specialists", "professional",
    "corporation", "health", "oral", "orthodontics", "pediatric", "unavail",
    "home", "welcome", "best", "your", "near",
}

PAST_OR_REVIEW_CONTEXT = re.compile(
    r"(appointed|served as|previously|formerly|worked (at|as|in)|review|"
    r"recommend|made me|my old dentist|stars?\b|course|lecturer|academy)",
    re.IGNORECASE)


def refers_to_practice(body, practice_tokens, domains):
    """The ownership statement must be about THIS practice."""
    norm = normalize(body)
    words = set(norm.split())
    if practice_tokens & words:
        return True
    squashed = norm.replace(" ", "")
    if any(d.split(".")[0] in squashed for d in domains if len(d.split(".")[0]) > 5):
        return True
    return bool(re.search(r"\b(our|this|my) (dental )?(practice|office)\b", body, re.I))


def split_list(value):
    return [v for v in str(value or "").split(" || ") if v]


# ----------------------------------------------------------- union-find
class DSU:
    def __init__(self):
        self.parent = {}

    def find(self, x):
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[max(ra, rb)] = min(ra, rb)


# ------------------------------------------------------------ evidence
def load_sites():
    sites = {}
    for path in SITES.glob("*.json"):
        ev = json.loads(path.read_text())
        sites[ev["domain"]] = ev
    return sites


def dns_resolves(domain):
    for host in (domain, "www." + domain):
        try:
            socket.getaddrinfo(host, 443)
            return True
        except OSError:
            continue
    return False


def phrase_location_numbers(phrases):
    nums = []
    for p in phrases:
        text = p.split(" | ", 1)[-1].lower()
        for m in re.finditer(
                r"\b(\d{1,3}|two|three|four|five|six|seven|eight|nine|ten|"
                r"eleven|twelve|fifteen|twenty|dozens of|over \d+|\d+\+)\s+"
                r"(convenient(ly located)?\s+|dental\s+|office\s+|clinic\s+)?"
                r"(locations|offices|practices|clinics)\b", text):
            raw = m.group(1)
            before = text[max(0, m.start() - 50): m.start()]
            after = text[m.end(): m.end() + 40]
            # Only self-descriptions ("our six locations", "with 24 convenient
            # locations", "5 offices across Brooklyn"), not stat counters or
            # marketing copy ("82 Locations 100000 Implants Placed").
            if not (re.search(r"\b(our|we|with|has|have|at|all)\b", before)
                    or re.search(r"^\s*(across|throughout|in|serving)\b", after)):
                continue
            if raw in NUM_WORDS:
                nums.append(NUM_WORDS[raw])
            else:
                digits = re.sub(r"\D", "", raw)
                if digits and 1 < int(digits) < 2000:
                    nums.append(int(digits))
    return nums


def load_overrides():
    if not OVERRIDES.exists():
        return {}
    out = {}
    for r in read_csv(OVERRIDES):
        key = (r.get("domain") or "").strip().lower() or (r.get("place_id") or "").strip()
        if key:
            out[key] = r
    return out


# ------------------------------------------------------------------ main
def main():
    screening = read_csv(SCREENING)
    google_raw = {r["placeId"]: r for r in read_csv(GOOGLE_RAW)}
    nppes = read_csv(NPPES_RAW)
    officials = {}
    if OFFICIALS.exists():
        officials = {r["npi"]: r for r in read_csv(OFFICIALS)}
    sites = load_sites()
    overrides = load_overrides()

    # Candidates: every Google-derived record (531 screened + 130 flagged +
    # 7 missing-data + 2 rejected) plus NPPES records that were selectively
    # enriched with a website (none unless enrichment was run).
    listings = [r for r in screening
                if "Google Maps" in r["source"] or r.get("website")]
    not_evaluated = len(screening) - len(listings)

    # --- NPPES indexes for cross-source linkage
    np_by_phone, np_by_addr, np_by_npi = defaultdict(list), defaultdict(list), {}
    np_by_zip = defaultdict(list)
    for r in nppes:
        np_by_zip[norm_zip(r["zip"])].append(r)
        dba = officials.get(r["npi"], {}).get("other_org_name", "")
        r["_dba"] = "" if dba in ("", "<UNAVAIL>") else dba
        r["_ph"] = norm_phone(r["phone"])
        r["_ak"] = address_key(r["address"], r["zip"])
        np_by_npi[r["npi"]] = r
        if r["_ph"]:
            np_by_phone[r["_ph"]].append(r)
        if r["_ak"]:
            np_by_addr[r["_ak"]].append(r)

    phone_states = defaultdict(set)
    for row in listings:
        ph = norm_phone(row["phone"])
        if ph:
            phone_states[ph].add(norm_state(row["state"]))
    tracking_phones = {
        ph for ph, states in phone_states.items()
        if ph[:3] in TOLL_FREE or len(states) > 1
    }

    records = []
    for i, row in enumerate(listings):
        raw = google_raw.get(row["place_id"], {})
        rec = dict(row)
        rec["listing_id"] = row["place_id"] or f"npi:{row['npi']}" or f"row{i}"
        rec["_raw"] = raw
        rec["_phone"] = norm_phone(row["phone"])
        rec["_zip"] = norm_zip(row["zip"])
        state = norm_state(row["state"])
        if not state:
            m = re.search(r",\s*([A-Z]{2})\s+\d{5}", raw.get("address", ""))
            state = m.group(1) if m else ""
        rec["state"] = state
        rec["_ak"] = address_key(row["address"], row["zip"])
        rec["_web"] = row.get("website", "").strip()
        rec["_shared_host"] = bool(rec["_web"]) and is_shared_host(rec["_web"])
        rec["_domain"] = "" if rec["_shared_host"] else registered_domain(rec["_web"])
        rec["_referral_host"] = registered_domain(rec["_web"]) in REFERRAL_HOSTS
        cats = [raw.get(f"categories/{k}", "") for k in range(13)]
        rec["_categories"] = [c for c in cats if c] or [row.get("category", "")]
        rec["_place_type"] = raw.get("placeType", "")
        rec["_owner_title"] = raw.get("ownerTitle", "")

        # Cross-source linkage to NPPES organization records.
        linked = {}
        rec["_tracking_phone"] = rec["_phone"] in tracking_phones
        cands = {} if rec["_tracking_phone"] else {
            r["npi"]: r for r in np_by_phone.get(rec["_phone"], [])}
        cands.update({r["npi"]: r for r in np_by_addr.get(rec["_ak"], [])})
        if row.get("npi"):
            for n in row["npi"].split(";"):
                if n.strip() in np_by_npi:
                    cands[n.strip()] = np_by_npi[n.strip()]
                    linked[n.strip()] = "stage1_dedup"
        for npi, n in cands.items():
            same_ph = bool(rec["_phone"]) and n["_ph"] == rec["_phone"]
            same_ak = bool(rec["_ak"]) and n["_ak"] == rec["_ak"]
            sim = similarity(row["company_name"], n["company_name"])
            if same_ph and same_ak:
                linked.setdefault(npi, "phone+address")
            elif (same_ph and sim >= 0.6) or (same_ak and sim >= 0.85):
                linked.setdefault(npi, f"{'phone' if same_ph else 'address'}+name({sim:.2f})")
        # Same ZIP + near-identical legal or DBA name.
        for n in np_by_zip.get(rec["_zip"], []) if rec["_zip"] else []:
            if n["npi"] in linked:
                continue
            best = max(similarity(row["company_name"], n["company_name"]),
                       similarity(row["company_name"], n["_dba"]) if n["_dba"] else 0)
            if best >= 0.85 and len(name_tokens(row["company_name"])) >= 2:
                linked[n["npi"]] = f"name+zip({best:.2f})"
        # Phones published on the practice's own website (main line often
        # differs from the Google tracking number), same ZIP as the listing.
        ev = sites.get(rec["_domain"]) if rec["_domain"] else None
        if ev and ev.get("access_status") == "accessible" and rec["_zip"]:
            for ph in ev.get("phones", []):
                if ph in tracking_phones or ph[:3] in TOLL_FREE:
                    continue
                for n in np_by_phone.get(ph, []):
                    if norm_zip(n["zip"]) == rec["_zip"]:
                        linked.setdefault(n["npi"], "website_phone+zip")
        rec["_npis"] = linked
        records.append(rec)

    # --- Company grouping (union-find over listings)
    dsu = DSU()
    by_domain, by_phone, by_npi = defaultdict(list), defaultdict(list), defaultdict(list)
    for idx, rec in enumerate(records):
        dsu.find(idx)
        if rec["_domain"]:
            by_domain[rec["_domain"]].append(idx)
        if rec["_phone"]:
            by_phone[rec["_phone"]].append(idx)
        for npi in rec["_npis"]:
            by_npi[npi].append(idx)
    for group in by_domain.values():
        for other in group[1:]:
            dsu.union(group[0], other)
    # Phones: skip toll-free / call-tracking numbers and numbers shared
    # across states (e.g. 833-546-3522 appears on unrelated listings in five
    # states); those are not company identifiers.
    for phone, group in by_phone.items():
        if phone in tracking_phones:
            continue
        for a in group:
            for b in group:
                if a < b and (similarity(records[a]["company_name"], records[b]["company_name"]) >= 0.5
                              or (records[a]["_ak"] and records[a]["_ak"] == records[b]["_ak"])):
                    dsu.union(a, b)
    # NPIs: only name-supported links, or listings at the same address.
    for npi, group in by_npi.items():
        for a in group:
            for b in group:
                if a >= b:
                    continue
                named = all("name" in records[i]["_npis"].get(npi, "") or
                            records[i]["_npis"].get(npi) == "stage1_dedup" for i in (a, b))
                same_addr = records[a]["_ak"] and records[a]["_ak"] == records[b]["_ak"]
                if named or same_addr:
                    dsu.union(a, b)
    companies = defaultdict(list)
    for idx in range(len(records)):
        companies[dsu.find(idx)].append(idx)

    dns_cache = {}
    decided = []

    for root, members in companies.items():
        recs = [records[i] for i in members]
        domains = sorted({r["_domain"] for r in recs if r["_domain"]})
        site_evs = [sites[d] for d in domains if d in sites]
        all_npis = {}
        for r in recs:
            all_npis.update(r["_npis"])
        np_recs = [np_by_npi[n] for n in all_npis]
        names_text = " ".join(
            [r["company_name"] for r in recs]
            + [r["_owner_title"] for r in recs]
            + [n["company_name"] for n in np_recs]
        )
        evidence_urls = []
        notes = []
        methods = {"Google Maps listing data", "Stage-1 screening"}
        if np_recs:
            methods.add("NPPES NPI registry linkage")

        reject, unverified = [], []
        dso_aff, own_status = "none_found", "unknown"
        website_status, business_status = "unverified", "unverified"
        loc_evidence = []

        # 1. Geography
        bad_geo = [r for r in recs if r["state"] not in TARGET_STATES]
        if bad_geo and len(bad_geo) == len(recs):
            reject.append(f"outside_target_geography ({bad_geo[0]['state'] or 'unknown'})")

        # 2. Closure
        if any(is_true(r["_raw"].get("permanentlyClosed")) or is_true(r.get("permanently_closed")) for r in recs):
            reject.append("permanently_closed (Google Maps)")
        if any(is_true(r["_raw"].get("temporarilyClosed")) or is_true(r.get("temporarily_closed")) for r in recs):
            reject.append("temporarily_closed (Google Maps)")

        # 3. Business type / institution / referral
        inst_labels = set()
        for r in recs:
            text = ascii_lower(" ".join([r["company_name"], r["_web"]]))
            for label, rx in INSTITUTION_NAME_RULES:
                if rx.search(text):
                    inst_labels.add(label)
            for pos, c in enumerate(r["_categories"]):
                lab = INSTITUTION_CATEGORIES.get(c.strip().lower())
                # Secondary categories such as "Dental laboratory" are common
                # on practices with an in-house lab; only the primary category
                # counts, except the explicit community-health-center tag.
                if lab and (pos == 0 or lab == "community_health_center"):
                    inst_labels.add(lab + ("" if pos == 0 else " (Google category)"))
            if r["_place_type"] in ("HOSPITAL", "UNIVERSITY", "GOVERNMENT"):
                inst_labels.add(f"place_type_{r['_place_type'].lower()}")
            host = get_host(r["_web"])
            if host.endswith(".edu"):
                inst_labels.add("university_or_dental_school (listing website on .edu domain)")
            if host.endswith(".gov"):
                inst_labels.add("government_or_public_health (listing website on .gov domain)")
        site_inst, site_nonpractice = [], []
        for ev in site_evs:
            # Only title/footer/privacy text: dentist bios often mention past
            # work "at a community health center".
            brand_blob = " ".join([ev.get("title", ""), ev.get("brand_text", "")[:6000]])
            m = SITE_INSTITUTION_TEXT.search(brand_blob)
            if m:
                site_inst.append(m.group(0))
            for ex in ev.get("ownership_excerpts", []) + [brand_blob]:
                m = NON_PRACTICE_SITE_TEXT.search(ex)
                if m:
                    site_nonpractice.append(m.group(0))
        if site_inst:
            inst_labels.add("community_health_center (website: %s)" % site_inst[0])
        if site_nonpractice:
            inst_labels.add("non_patient_facing_business (website: %s)" % site_nonpractice[0])
        if any(r["_referral_host"] for r in recs) and not domains:
            inst_labels.add("referral_or_directory_listing")
        # "Medical clinic" category alone is weak: only count it when a
        # second institutional signal exists.
        weak = {"community_health_center_or_medical_clinic"}
        strong_inst = {l for l in inst_labels if l not in weak}
        if strong_inst:
            reject.append("non_independent_or_non_practice_entity: " + "; ".join(sorted(strong_inst)))
        elif inst_labels:
            unverified.append("category suggests medical clinic/health center; confirm it is a private dental practice")

        # 4. DSO / chain
        brand_hits = set(match_brands(names_text, include_generic=False))
        generic_hits = set(match_brands(names_text)) - brand_hits
        dso_domain_hits = [d for d in domains if d in DSO_DOMAINS]
        site_dso_strong, site_dso_weak, site_brand_hits = [], [], set()
        for ev in site_evs:
            final_dom = ev.get("final_domain") or ""
            if final_dom in DSO_DOMAINS:
                dso_domain_hits.append(final_dom + " (redirect target)")
            site_brand_hits.update(match_brands(
                " ".join([ev.get("brand_text", ""), " ".join(ev.get("copyright", [])),
                          " ".join(ev.get("jsonld_parents", []))]),
                include_generic=False))
            for ex in ev.get("dso_excerpts", []):
                (site_dso_strong if STRONG_DSO_TEXT.search(ex) else site_dso_weak).append(ex)
        if dso_domain_hits or brand_hits or site_brand_hits or site_dso_strong:
            parts = []
            if dso_domain_hits:
                parts.append("DSO-owned website domain: " + ", ".join(sorted(set(dso_domain_hits))))
            if brand_hits:
                parts.append("DSO/chain brand in listing or NPPES name: " + ", ".join(sorted(brand_hits)))
            if site_brand_hits:
                parts.append("DSO/chain brand on website footer/privacy/JSON-LD: " + ", ".join(sorted(site_brand_hits)))
            if site_dso_strong:
                parts.append("website states DSO support: " + site_dso_strong[0].split(" | ", 1)[-1][:180])
                evidence_urls.append(site_dso_strong[0].split(" | ", 1)[0])
            dso_aff = "dso_or_chain_affiliated"
            reject.append("dso_or_chain_affiliation: " + " | ".join(parts))
        elif site_dso_weak:
            dso_aff = "possible_affiliation_language"
            unverified.append("website contains possible affiliation language: "
                              + site_dso_weak[0].split(" | ", 1)[-1][:160])
        elif generic_hits:
            notes.append("generic brand phrase in name (%s) not treated as DSO evidence without corroboration"
                         % ", ".join(sorted(generic_hits)))

        # 5. Location count (company level; lower bounds from each source)
        dataset_locs = {r["_ak"] or r["listing_id"] for r in recs}
        # Other Google listings on the same domain that may be different
        # addresses already merged; count distinct address keys.
        n_dataset = len(dataset_locs)
        loc_evidence.append(f"Google listings in company group: {len(recs)} ({n_dataset} distinct addresses)")
        np_addrs = {n["_ak"] for n in np_recs if n["_ak"]}
        phone_np_addrs = set()
        for r in recs:
            if r["_tracking_phone"]:
                continue
            for n in np_by_phone.get(r["_phone"], []):
                if n["_ak"]:
                    phone_np_addrs.add(n["_ak"])
        known_addrs = dataset_locs | np_addrs | phone_np_addrs
        n_known = len({a.split("|")[0] + "|" + a.split("|")[-1] if "|" in a else a for a in known_addrs})
        if phone_np_addrs - dataset_locs:
            loc_evidence.append(f"NPPES org records sharing phone at other addresses: {len(phone_np_addrs - dataset_locs)}")

        site_loc_keys, site_zips, site_slugs, site_phrase_nums = set(), set(), set(), []
        accessible_sites = [ev for ev in site_evs if ev.get("access_status") == "accessible"]
        for ev in accessible_sites:
            site_loc_keys.update(ev.get("location_keys", []))
            site_zips.update(ev.get("zips", []))
            site_slugs.update(ev.get("location_link_slugs", []))
            site_phrase_nums += phrase_location_numbers(ev.get("location_phrases", []))
        if accessible_sites:
            loc_evidence.append(
                f"website: {len(site_loc_keys)} distinct street+ZIP addresses, {len(site_zips)} ZIPs, "
                f"{len(site_slugs)} location sub-pages, location-count phrases={site_phrase_nums or 'none'}")
        for ev in accessible_sites:
            for a in ev.get("jsonld_addresses", []):
                street, _, z = a.partition("|")
                num = re.match(r"\s*(\d+)", street)
                if num and z:
                    site_loc_keys.add(f"{num.group(1)}|{z[:5]}")
        n_site_addr = len(site_loc_keys)
        # /locations/<slug> pages are only counted when the site also shows
        # more than one street address (SEO "service area" pages otherwise).
        slug_count = len(site_slugs) if n_site_addr > 1 else 0
        addr_multi = n_site_addr if len(site_zips) > 3 else min(n_site_addr, 3)
        lower_bound = max([n_known, n_dataset, slug_count, addr_multi] + site_phrase_nums)
        if lower_bound > 3:
            reject.append(f"more_than_three_locations (evidence of at least {lower_bound}: "
                          + "; ".join(loc_evidence) + ")")
        location_count = ""
        if lower_bound > 3:
            location_count = f">3 (at least {lower_bound})"
        elif accessible_sites and n_site_addr >= 1:
            # Website shows its address(es) and no multi-location signal > 3.
            location_count = str(max(lower_bound, 1))

        # 6. Website legitimacy and activity
        primary_site = accessible_sites[0] if accessible_sites else (site_evs[0] if site_evs else None)
        if not domains:
            if any(is_builder_host(r["_web"]) for r in recs):
                hosts = sorted({get_host(r["_web"]) for r in recs if r["_web"]})
                website_status = "free_site_builder_subdomain"
                unverified.append("website is on a free site-builder subdomain (%s); confirm it is the "
                                  "practice's official, active website" % ", ".join(hosts))
            elif any(r["_web"] for r in recs):
                hosts = sorted({get_host(r["_web"]) for r in recs if r["_web"]})
                website_status = "no_practice_owned_website"
                reject.append("no_legitimate_website: listing's website field points to a "
                              "social/directory/referral host (%s)" % ", ".join(hosts))
            else:
                website_status = "missing"
                unverified.append("no website on record")
        elif primary_site is None:
            website_status = "not_checked"
            unverified.append("website not yet crawled")
        else:
            acc = primary_site.get("access_status", "")
            evidence_urls.append(primary_site.get("final_url") or primary_site.get("start_url"))
            methods.add("automated website crawl (robots.txt respected, RFC 9309)")
            if acc == "accessible":
                phones = set(primary_site.get("phones", []))
                zips = set(primary_site.get("zips", []))
                title_text = normalize(primary_site.get("title", ""))
                tokens = [t for r in recs for t in name_tokens(r["company_name"]) if len(t) > 3]
                matched = []
                if any(r["_phone"] in phones for r in recs if r["_phone"]):
                    matched.append("listing phone on site")
                if any(r["_zip"] in zips for r in recs if r["_zip"]):
                    matched.append("listing ZIP on site")
                if tokens and any(t in title_text for t in tokens):
                    matched.append("practice name in site title")
                dental = int(primary_site.get("dental_term_count") or 0)
                if dental < 5:
                    website_status = "active_not_dental"
                    unverified.append("website reachable but little dental content; confirm it belongs to the practice")
                elif not matched:
                    website_status = "active_unmatched"
                    unverified.append("website reachable but phone/ZIP/name do not match the listing")
                else:
                    website_status = "active_verified (" + ", ".join(matched) + ")"
                    if primary_site.get("cross_domain_redirect"):
                        website_status += f"; redirects to {primary_site.get('final_domain')}"
            elif acc in ("dns_failure", "parked_or_inactive", "http_404", "http_410"):
                dom = primary_site["domain"]
                if acc == "dns_failure":
                    if dom not in dns_cache:
                        dns_cache[dom] = dns_resolves(dom)
                    if dns_cache[dom]:
                        website_status = "unverified_connection_failed"
                        unverified.append("website DNS resolved on recheck but crawl failed")
                    else:
                        website_status = "inactive_dns_failure"
                        reject.append(f"no_legitimate_website: domain {dom} does not resolve "
                                      "(DNS lookup failed twice)")
                else:
                    website_status = f"inactive_{acc}"
                    reject.append(f"no_legitimate_website: website {dom} is {acc.replace('_', ' ')}")
            else:
                website_status = f"unverified_{acc}"
                unverified.append(f"website could not be checked automatically ({acc}); "
                                  "needs alternative public-source verification")

        # 7. Business operating status
        closed_flag = any("closed (" in x for x in reject)
        has_hours = any(r["_raw"].get("openingHoursText/0") for r in recs)
        if closed_flag:
            business_status = "closed"
        elif website_status.startswith("active_verified") and has_hours:
            business_status = "operating (Google listing not closed, weekly hours published; website live)"
        elif website_status.startswith("active_verified"):
            business_status = "operating (Google listing not closed; website live)"
        else:
            business_status = "unverified (Google listing not marked closed)"
            if not reject:
                unverified.append("operating status not independently confirmed")

        # 8. Ownership / independence
        own_excerpts, indep_excerpts = [], []
        practice_tokens = {
            t for nm in [r["company_name"] for r in recs]
            + [n["company_name"] for n in np_recs]
            + [officials.get(n, {}).get("other_org_name", "") for n in all_npis]
            for t in name_tokens(nm)
            if len(t) > 3 and t not in GENERIC_PRACTICE_WORDS
        }
        for ev in accessible_sites:
            practice_tokens.update(
                t for t in name_tokens(ev.get("title", "").split("|")[0])
                if len(t) > 3 and t not in GENERIC_PRACTICE_WORDS)
        dentists = []
        for ev in accessible_sites:
            for ex in ev.get("ownership_excerpts", []):
                body = ex.split(" | ", 1)[-1]
                if NOT_OWNERSHIP_CONTEXT.search(body):
                    continue
                m = INDEP_EXPLICIT.search(body)
                if m and is_self_description(body, m):
                    indep_excerpts.append(ex)
                elif (OWNER_SIGNAL.search(body) and NAMED_DENTIST.search(body)
                      and not PAST_OR_REVIEW_CONTEXT.search(body)
                      and refers_to_practice(body, practice_tokens, domains)):
                    own_excerpts.append(ex)
            dentists += [d.lstrip("*") for d in ev.get("dentist_names", [])]
        # Dentist-named professional entities: NPPES legal organization names
        # (e.g. "EUGENE SONG DDS INC"), or a practice listing named for the
        # dentist whose surname is in the practice's own domain. Google
        # individual-provider listings ("Practice: Lam Phillip H DMD") are
        # not ownership evidence.
        cred = re.compile(r"\b(D\.?D\.?S|D\.?M\.?D)\b", re.I)
        person_entity = [n["company_name"] for n in np_recs if cred.search(n["company_name"])]
        for r in recs:
            nm = r["company_name"]
            if cred.search(nm) and ":" not in nm and r["_domain"]:
                dom_core = r["_domain"].split(".")[0]
                if any(len(t) > 3 and t in dom_core for t in name_tokens(nm)):
                    person_entity.append(nm)
        entity_dentist_on_site = []
        for ent in person_entity:
            toks = [t for t in name_tokens(ent) if len(t) > 2 and t not in {"inc", "professional", "corporation", "dental", "group"}]
            for d in dentists:
                if any(t in normalize(d).split() for t in toks):
                    entity_dentist_on_site.append(f"{ent} ~ Dr {d}")
                    break
        # NPPES authorized official of a linked organization NPI who is a
        # dentist (credential/title) and is featured on the practice website.
        official_ev, corporate_officials = [], []
        dentist_tokens = {t for d in dentists for t in normalize(d).split() if len(t) > 2}
        for npi in sorted(all_npis):
            off = officials.get(npi)
            if not off or not off["official_last"]:
                continue
            last = normalize(off["official_last"])
            title = (off["official_title"] or "").strip()
            cred = (off["official_credential"] or "").strip()
            full = f"{off['official_first']} {off['official_last']}".strip().title()
            is_dentist = bool(re.search(r"\b(d\.?d\.?s|d\.?m\.?d|dentist)\b", f"{cred} {title}", re.I))
            is_owner_title = bool(OFFICIAL_OWNER_TITLE.search(title))
            on_site = last in dentist_tokens or any(
                last in normalize(r["company_name"]).split() for r in recs)
            if on_site and (is_dentist or is_owner_title):
                official_ev.append(
                    f"NPPES NPI {npi} ({off['legal_name']}) authorized official: {full}"
                    f"{', ' + cred if cred else ''} — title '{title or 'n/a'}'; same dentist featured "
                    f"on practice website/listing")
            elif title and OFFICIAL_CORPORATE_TITLE.search(title) and not is_dentist:
                corporate_officials.append(f"NPI {npi}: {full} ({title})")
        if corporate_officials:
            notes.append("NPPES authorized official is a non-dentist corporate officer: "
                          + "; ".join(corporate_officials[:2]))
        if official_ev:
            methods.add("NPPES authorized-official record (local bulk file, Nov 2026)")
        if dso_aff == "dso_or_chain_affiliated":
            own_status = "dso_or_chain"
        elif any(l.startswith(("hospital", "university", "community", "place_type", "government"))
                 for l in strong_inst):
            own_status = "institutional"
        elif indep_excerpts:
            own_status = "independent (explicit statement on website)"
        elif own_excerpts:
            own_status = "dentist_led (owner/founder dentist named on website)"
        elif official_ev:
            own_status = "dentist_led (NPPES authorized official is the practice dentist)"
        elif entity_dentist_on_site:
            own_status = "dentist_led (dentist-named professional entity; dentist featured on website)"
        else:
            own_status = "unknown"
            if not reject:
                unverified.append("independent dentist-led ownership not evidenced on website or NPPES")
        if corporate_officials and not official_ev and own_status.startswith(("dentist_led", "independent")):
            # A credentialing/finance officer as the NPPES official suggests
            # central (group/DSO) administration: hold unless a dentist owner
            # is also the official on a linked NPI.
            own_status = "unknown"
            if not reject:
                unverified.append("NPPES official is a non-dentist corporate officer; confirm independence")
        own_ev = (indep_excerpts + own_excerpts)[:2] + official_ev[:1] + entity_dentist_on_site[:1]
        for ex in (indep_excerpts + own_excerpts)[:2]:
            evidence_urls.append(ex.split(" | ", 1)[0])

        # 9. Manual research overrides (documented evidence)
        override = None
        for key in domains + [r["place_id"] for r in recs]:
            if key in overrides:
                override = overrides[key]
                break
        if override:
            methods.add("manual web research: " + override.get("method", "public sources"))
            ovs = override.get("qualification_status", "").strip()
            if ovs == "rejected":
                reject.append(override.get("rejection_reason", "").strip() or "rejected_by_research")
            elif ovs in ("qualified", "unverified"):
                if ovs == "qualified":
                    unverified = []
                else:
                    unverified.append(override.get("rejection_reason", "").strip())
            for field, var in (("ownership_status", "own"), ("dso_affiliation", "dso"),
                               ("location_count", "loc"), ("website_status", "web"),
                               ("business_status", "bus")):
                val = override.get(field, "").strip()
                if not val:
                    continue
                if var == "own":
                    own_status = val
                elif var == "dso":
                    dso_aff = val
                elif var == "loc":
                    location_count = val
                elif var == "web":
                    website_status = val
                elif var == "bus":
                    business_status = val
            evidence_urls += [u for u in override.get("evidence_urls", "").split(" ") if u]
            if override.get("notes"):
                notes.append("research: " + override["notes"])

        # Location count must be evidenced for qualification.
        if not reject and not location_count:
            unverified.append("total location count not established from website")
        if not reject and location_count and not location_count[0].isdigit():
            unverified.append("location count unclear")

        # 10. Decision (order reasons so the most decisive comes first)
        priority = ["outside_target", "permanently", "temporarily", "dso_or_chain",
                    "non_independent", "more_than_three", "no_legitimate"]
        reject.sort(key=lambda x: next((i for i, p in enumerate(priority) if x.startswith(p)), 99))
        if reject:
            status = "rejected"
        elif unverified:
            status = "unverified"
        else:
            status = "qualified"

        # Primary listing: prefer one with a verified site, then most reviews.
        def rank(r):
            try:
                reviews = int(float(r.get("reviews_count") or 0))
            except ValueError:
                reviews = 0
            return (r["_domain"] == (primary_site or {}).get("domain"), reviews)
        ordered = sorted(recs, key=rank, reverse=True)
        primary = ordered[0]
        company_id = primary["listing_id"]

        if any(r["_tracking_phone"] for r in recs):
            notes.append("Google listing phone is a toll-free/shared call-tracking number used by "
                         "unrelated listings; not used for matching — confirm direct line from website")
        npi_str = "; ".join(sorted(all_npis))
        nppes_names = "; ".join(sorted({n["company_name"] for n in np_recs}))
        if all_npis:
            notes.append("NPPES link rules: " + "; ".join(f"{k}={v}" for k, v in sorted(all_npis.items())))

        for r in ordered:
            is_primary = r is primary
            src = "Google Maps + NPPES" if (r["_npis"] or "NPPES" in r["source"]) and "Google" in r["source"] else r["source"]
            if len(recs) == 1:
                dup = "unique"
            elif is_primary:
                dup = f"primary_of_{len(recs)}_listings"
            else:
                dup = f"duplicate_of:{company_id}"
            if is_primary or status == "rejected":
                r_status = status
                reason = " || ".join(dict.fromkeys(reject)) if status == "rejected" else (
                    " || ".join(dict.fromkeys(unverified)) if status == "unverified" else "")
            else:
                r_status = "rejected"
                reason = f"duplicate_listing: same company as {company_id} ({primary['company_name']})"
            domain = r["_domain"] or primary["_domain"]
            out = {
                "company_name": r["company_name"],
                "website": r["_web"],
                "domain": domain,
                "city": r["city"], "state": r["state"], "zip": r["_zip"],
                "phone": r["_phone"], "place_id": r["place_id"],
                "npi": "; ".join(sorted(r["_npis"])) if not is_primary else npi_str,
                "source": src,
                "rating": r.get("rating", ""),
                "ownership_status": own_status,
                "dso_affiliation": dso_aff,
                "location_count": location_count,
                "website_status": website_status,
                "business_status": business_status,
                "duplicate_status": dup,
                "qualification_status": r_status,
                "rejection_reason": reason,
                "evidence_urls": " ".join(dict.fromkeys(u for u in evidence_urls + (
                    [r["_raw"].get("url", "")] if r["_raw"].get("url") else []) if u)),
                "qualification_notes": " | ".join(dict.fromkeys(notes)),
                "listing_id": r["listing_id"], "company_id": company_id,
                "address": r["address"],
                "category": "; ".join(r["_categories"]),
                "screening_status": r.get("qualification_status", ""),
                "linked_npis": npi_str, "nppes_legal_names": nppes_names,
                "location_evidence": " ; ".join(loc_evidence),
                "ownership_evidence": " || ".join(e.split(" | ", 1)[-1][:220] if " | " in e else e for e in own_ev),
                "verification_methods": "; ".join(sorted(methods)),
                "website_access_status": (primary_site or {}).get("access_status", "not_applicable"),
                "_company_source": "",
            }
            decided.append(out)

        # Company-level source attribution: union over the group.
        group_rows = decided[-len(ordered):]
        has_np = any(x["source"] == "Google Maps + NPPES" for x in group_rows) or bool(all_npis)
        comp_src = "Google Maps + NPPES" if has_np else group_rows[0]["source"]
        for x in group_rows:
            x["_company_source"] = comp_src

    # ---------------------------------------------------------- outputs
    decided.sort(key=lambda x: (x["qualification_status"], x["company_id"], x["duplicate_status"]))
    write_csv(PROCESSED / "verified_qualification.csv", decided, OUTPUT_FIELDS)

    qualified = []
    for x in decided:
        if x["qualification_status"] == "qualified":
            y = dict(x)
            y["source"] = x["_company_source"]
            qualified.append(y)
    write_csv(PROCESSED / "qualified_leads.csv", qualified, OUTPUT_FIELDS)
    unver = [x for x in decided if x["qualification_status"] == "unverified"]
    write_csv(PROCESSED / "unverified_leads.csv", unver, OUTPUT_FIELDS)
    rej = [x for x in decided if x["qualification_status"] == "rejected"]
    write_csv(PROCESSED / "final_rejected_leads.csv", rej, OUTPUT_FIELDS)

    # ---------------------------------------------------------- report
    def reason_bucket(reason):
        if reason.startswith("duplicate_listing"):
            return "duplicate_listing_of_represented_company"
        first = reason.split(" || ")[0]
        return first.split(":")[0].split(" (")[0]

    def unver_bucket(reason):
        first = reason.split(" || ")[0]
        return re.sub(r"\(.*", "", first).split(":")[0].strip()

    dedup_report = json.loads((REPORTS / "deduplication_report.json").read_text())
    adv_report = json.loads((REPORTS / "advanced_deduplication_report.json").read_text())
    web_report_path = REPORTS / "website_evidence_report.json"
    web_report = json.loads(web_report_path.read_text()) if web_report_path.exists() else {}
    company_ids = {x["company_id"] for x in decided}
    report = {
        "generated_by": "scripts/final_qualification.py",
        "record_counts": {
            "initial_raw_records": dedup_report["statistics"]["total_input"],
            "raw_google_maps_listings": dedup_report["statistics"]["google_input"],
            "raw_nppes_organization_records": dedup_report["statistics"]["nppes_input"],
            "post_deduplication_records": adv_report["statistics"]["remaining_records"],
            "duplicates_removed_stage1": (dedup_report["statistics"]["total_removed"]
                                          + adv_report["statistics"]["additional_duplicates_removed"]),
        },
        "evaluation": {
            "listings_evaluated": len(decided),
            "listings_evaluated_by_screening_status": dict(Counter(x["screening_status"] for x in decided)),
            "unique_companies_evaluated": len(company_ids),
            "nppes_organization_records_linked_to_evaluated_listings": len(
                {n for x in decided for n in x["linked_npis"].split("; ") if n}),
            "records_not_yet_evaluated": not_evaluated,
            "records_not_yet_evaluated_note": (
                "NPPES-only organization records without a website or Google listing; "
                "not evaluated (no website/ownership evidence available without enrichment)"),
        },
        "results_listing_level": dict(Counter(x["qualification_status"] for x in decided)),
        "results_company_level": {
            "qualified_companies": len(qualified),
            "unverified_companies": len(unver),
            "rejected_companies": len({x["company_id"] for x in rej} - {x["company_id"] for x in qualified + unver}),
            "rejected_duplicate_listings_of_qualified_or_unverified_companies": sum(
                1 for x in rej if x["rejection_reason"].startswith("duplicate_listing")),
        },
        "rejection_reasons_listing_level": dict(Counter(reason_bucket(x["rejection_reason"]) for x in rej).most_common()),
        "rejection_reasons_company_level": dict(Counter(
            reason_bucket(x["rejection_reason"]) for x in rej
            if not x["rejection_reason"].startswith("duplicate_listing")
            and not x["duplicate_status"].startswith("duplicate_of")).most_common()),
        "unverified_primary_blockers": dict(Counter(unver_bucket(x["rejection_reason"]) for x in unver).most_common()),
        "qualified_source_distribution": dict(Counter(x["source"] for x in qualified)),
        "qualified_location_count_distribution": dict(Counter(x["location_count"] for x in qualified)),
        "qualified_ownership_evidence_type": dict(Counter(x["ownership_status"] for x in qualified)),
        "qualified_state_distribution": dict(Counter(x["state"] for x in qualified)),
        "website_access_status_unique_domains": web_report.get("access_status", {}),
        "verification_methods": dict(Counter(m for x in decided for m in x["verification_methods"].split("; "))),
        "api_usage_and_costs": {
            "paid_api_calls": 0,
            "estimated_cost_usd": 0.0,
            "website_http_requests_cached": web_report.get("cached_http_requests_total"),
            "notes": "Only free sources used in Part 2: existing Google Maps export, NPPES public file, "
                     "direct HTTP requests to practice websites, and free web search for manual research. "
                     "Cost of the original Google Maps scrape (Part 1) is not recorded in this repository.",
        },
    }
    n_overrides = len(overrides)
    report["api_usage_and_costs"]["manual_web_searches"] = n_overrides
    report["api_usage_and_costs"]["notes"] += (
        f" Manual research: {n_overrides} companies researched with free web search "
        "(recorded in data/manual/research_overrides.csv).")
    report["record_type_definitions"] = {
        "listing": "one Google Maps place (place_id); unit of verified_qualification.csv",
        "organization_record": "one NPPES organization NPI (Entity Type 2); linked to listings via phone/address/name rules",
        "unique_company": "listings grouped by shared practice domain, non-tracking phone, or name-supported NPI; "
                          "unit of qualified_leads.csv and unverified_leads.csv",
    }
    report["data_limitations"] = [
        "Candidate pool is the 670-listing Google Maps scrape, which was restricted to practices rated below 4.0; "
        "56,639 NPPES-only organization records have no website or Google listing and were not evaluated.",
        "Website evidence is automated: up to 8 pages per site (16 for unresolved ownership), static HTML only. "
        "Sites returning HTTP 403/503, bot challenges (HTTP 202 on robots.txt) or JavaScript-only content were "
        "not bypassed; those companies are 'unverified', not rejected.",
        "Independence is business-level evidence (owner/founder statement, explicit independence statement, "
        "NPPES authorized official who is the featured dentist, or dentist-named professional entity), not a "
        "legal ownership search. Undisclosed DSO management agreements cannot be ruled out.",
        "Location counts are lower bounds from the website (street+ZIP addresses, location pages, self-described "
        "location counts), Google listings and NPPES records sharing the phone; qualified counts require at least "
        "one address on the practice website.",
        "Operating status relies on Google 'permanentlyClosed/temporarilyClosed' flags plus a live website; "
        "Google 'businessStatus=closed' in the export means closed at scrape time and is not a closure signal.",
        "Some Google listings use shared toll-free call-tracking numbers; those were excluded from matching and "
        "flagged in qualification_notes.",
        "NPPES data is the November 2026 public file; authorized-official titles are self-reported.",
    ]
    report["verification_methods_description"] = {
        "automated website crawl": "robots.txt per RFC 9309, identified UA, cached, rate limited",
        "NPPES linkage": "phone+address, phone+name>=0.6, address+name>=0.85, name/DBA+ZIP>=0.85, website phone+ZIP",
        "NPPES authorized official": "official is a dentist or owner-titled and is the dentist featured on the site",
        "manual web research": "free web search for blocked sites; every finding stored with source URLs",
        "deduplication": "union-find over practice domain, non-tracking phone (name-supported) and NPI",
    }
    report["reconciliation"] = {
        "listings_evaluated == qualified + rejected + unverified listings":
            len(decided) == sum(report["results_listing_level"].values()),
        "post_dedup_records == evaluated + not_yet_evaluated":
            report["record_counts"]["post_deduplication_records"] == len(decided) + not_evaluated,
    }
    (REPORTS / "final_qualification_report.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()

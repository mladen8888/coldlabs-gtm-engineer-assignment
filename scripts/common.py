"""Shared normalization and classification helpers for Part 2 qualification.

Used by verify_practices.py (website crawler), final_qualification.py
(decision engine) and tests/. Keep rules here so every stage applies the
same definitions.
"""

import re
import unicodedata
from urllib.parse import urlsplit

import tldextract

_EXTRACT = tldextract.TLDExtract(suffix_list_urls=())  # offline, bundled PSL

TARGET_STATES = {"CA", "TX", "FL", "NY", "IL", "PA"}

STATE_MAP = {
    "CALIFORNIA": "CA", "TEXAS": "TX", "FLORIDA": "FL",
    "NEW YORK": "NY", "ILLINOIS": "IL", "PENNSYLVANIA": "PA",
}

# Hosts that are not a practice's own website.
SHARED_HOSTS = {
    "facebook.com", "instagram.com", "yelp.com", "healthgrades.com",
    "zocdoc.com", "google.com", "linktr.ee", "business.site",
    "weence.com", "1800dentist.com", "emergencydentalservice.com",
    "doctor.com", "vitals.com", "webmd.com", "opencare.com",
    "sites.google.com", "wixsite.com", "linkedin.com", "twitter.com",
    "x.com", "tiktok.com", "youtube.com", "nextdoor.com",
    "carecredit.com", "dentalplans.com", "smilegeneration.com",
}

# Free site-builder subdomains: a site may be the practice's own, but the
# registered domain is shared by unrelated businesses, so it is neither
# grouped nor treated as a verified practice domain (=> unverified).
BUILDER_HOSTS = {
    "sites.google.com", "wixsite.com", "lovable.app", "square.site",
    "business.site", "godaddysites.com", "weebly.com", "webflow.io",
}


def is_builder_host(url):
    host = get_host(url)
    return any(host == h or host.endswith("." + h) for h in BUILDER_HOSTS)


# Lead-generation / referral / directory services. A listing whose website
# is one of these is a referral listing or lacks its own site.
REFERRAL_HOSTS = {
    "1800dentist.com", "emergencydentalservice.com", "weence.com",
    "myfamilydentalcare.com",
}

# Known DSOs, DSO brands and multi-state dental chains (name or domain
# evidence). Matched on word boundaries against normalized text.
DSO_BRANDS = [
    "aspen dental", "heartland dental", "western dental", "brident",
    "gentle dental", "west coast dental", "ideal dental",
    "great expressions", "dental dreams", "affordable dentures",
    "clearchoice", "clear choice dental", "smile brands",
    "pacific dental services", "pds health", "dental care alliance",
    "sage dental", "sonrava", "benevis", "kool smiles", "dental365",
    "mint dentistry", "dentalworks", "tend dental", "coast dental",
    "castle dental", "monarch dental", "bright now", "newport dental",
    "midwest dental", "comfort dental", "perfect teeth", "smile doctors",
    "jefferson dental", "familia dental", "risas dental", "dental depot",
    "absolute dental", "lumio dental", "smile generation", "mb2 dental",
    "north american dental group", "nadg", "dentalcorp", "interdent",
    "american dental partners", "dental associates group",
    "abc dental", "smilecare", "small smiles", "my kid s dentist",
    "my kids dentist", "children s dental group", "1st family dental",
    "elite dental partners", "smile partners usa", "lightwave dental",
    "dental care partners", "ocean dental", "allcare dental", "dentfirst",
    "imagen dental partners", "community dental partners", "spark dso",
    "gen4 dental partners", "specialty dental brands", "smile america",
    "frontier dental", "affordable care", "rodeo dental",
    "123 dental", "dental experts", "willow dental", "orthodontic partners",
    "us oral surgery management", "uosm", "dental arts group",
]

# Explicit DSO relationship language found on websites.
DSO_PHRASES = [
    r"dental (support|service|services|management) organi[sz]ation",
    r"\bdso\b",
    r"supported by [A-Z]",  # checked case-sensitively on raw text
    r"(proud|a) (member|part) of (the )?[A-Z][A-Za-z0-9&' ]{2,40} (family|network|group) of (dental )?(practices|offices)",
    r"managed by [A-Z][A-Za-z0-9&' ]{2,40}(dental|management|partners|group)",
    r"affiliated (dental )?practice",
    r"(administrative|business) (support|services) (are )?provided by",
]

INSTITUTION_PATTERNS = {
    "hospital_owned": [
        r"\bhospital\b", r"\bmedical center\b", r"\bhealth system\b",
        r"\bnorthwell\b", r"\bahn\b", r"\bjackson health\b",
        r"\bdepartment of (dentistry|dental medicine)\b",
        r"\bur medicine\b", r"\brochester regional\b", r"\brrh\b",
    ],
    "university_or_dental_school": [
        r"\buniversity\b", r"\bcollege of dent", r"\bschool of dent",
        r"\bdental school\b", r"\bresidency\b", r"\.edu\b",
    ],
    "community_health_center": [
        r"\bcommunity health\b", r"\bhealth cent(er|re)s?\b",
        r"\bfqhc\b", r"\bfederally qualified\b", r"\bfamily health center",
        r"\bclinica\b", r"\bfood distribution\b", r"\bwic\b",
        r"\bsliding (fee|scale)\b", r"\bpublic health\b",
        r"\bhealth department\b", r"\bfloridahealth\b", r"\bvna\b",
        r"\bvillages?\b.*\bhealth\b", r"\bcircle of care\b",
    ],
    "dental_laboratory_or_supplier": [
        r"\bdental lab(oratory|oratories|s)?\b", r"\bhandpiece repair\b",
        r"\bdental supply\b", r"\bdental equipment\b", r"\bdenture lab\b",
    ],
    "association_or_directory": [
        r"\bdental society\b", r"\bdental association\b",
        r"\bdirectory\b", r"\breferral service\b",
    ],
    "staffing_or_non_patient": [
        r"\btemp agency\b", r"\bstaffing\b", r"\bfill in\b",
        r"\bdental marketing\b", r"\binsurance\b",
    ],
}

NON_DENTAL_CATEGORIES = {
    "temp agency", "medical group", "medical office", "medical center",
    "community health center", "medical clinic",
}

DENTAL_TERMS = re.compile(
    r"\b(dentist\w*|dental|teeth|tooth|orthodont\w*|endodont\w*|"
    r"periodont\w*|implants?|crowns?|veneers?|cleanings?|hygien\w*|"
    r"root canal|invisalign|dds|dmd)\b",
    re.IGNORECASE,
)


def ascii_lower(value):
    value = unicodedata.normalize("NFKD", str(value or ""))
    return value.encode("ascii", "ignore").decode().lower()


def normalize(value):
    return " ".join(re.findall(r"[a-z0-9]+", ascii_lower(value)))


LEGAL_SUFFIXES = {
    "llc", "pllc", "pc", "p c", "pa", "inc", "corp", "ltd", "llp",
    "dds", "dmd", "ms", "md", "co", "the", "of", "and",
}


def name_tokens(value):
    return [
        t for t in normalize(value).split()
        if t not in LEGAL_SUFFIXES and len(t) > 1
    ]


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


ADDRESS_WORDS = {
    "street": "st", "avenue": "ave", "road": "rd", "boulevard": "blvd",
    "drive": "dr", "lane": "ln", "suite": "ste", "highway": "hwy",
    "north": "n", "south": "s", "east": "e", "west": "w",
    "parkway": "pkwy", "place": "pl", "court": "ct", "fouth": "4th",
    "first": "1st", "second": "2nd", "third": "3rd", "fourth": "4th",
}


def norm_address(value):
    words = [ADDRESS_WORDS.get(w, w) for w in normalize(value).split()]
    return " ".join(words)


def address_key(value, zip_code=""):
    """Street number + first street token + zip: robust to suite and
    abbreviation differences ("131-11 Rockaway" == "13111 ROCKAWAY")."""
    text = norm_address(str(value or "").replace("-", ""))
    words = text.split()
    if not words or not words[0][0].isdigit():
        return ""
    number = re.sub(r"\D", "", words[0])
    rest = [w for w in words[1:] if w not in {"n", "s", "e", "w"}]
    street = rest[0] if rest else ""
    zip5 = norm_zip(zip_code)
    return f"{number}|{street}|{zip5}" if number and zip5 else ""


def get_host(url):
    url = str(url or "").strip().lower()
    if not url:
        return ""
    if "://" not in url:
        url = "https://" + url
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return ""
    return host.removeprefix("www.").rstrip(".")


def registered_domain(url):
    host = get_host(url)
    if not host:
        return ""
    ext = _EXTRACT(host)
    if ext.domain and ext.suffix:
        return f"{ext.domain}.{ext.suffix}"
    return host


def is_shared_host(url):
    host = get_host(url)
    reg = registered_domain(url)
    return any(
        host == h or host.endswith("." + h) or reg == h
        for h in SHARED_HOSTS | BUILDER_HOSTS
    ) or host.startswith("sites.google.")


# Brand phrases that are generic enough that independent practices also use
# them (e.g. "Cohen's Gentle Dental"). A match is a flag, not proof; it
# needs corroboration (brand domain, website, or Google owner field).
GENERIC_BRANDS = {
    "gentle dental", "ideal dental", "ocean dental", "comfort dental",
    "perfect teeth", "dental experts", "abc dental", "affordable care",
    "123 dental", "dental depot", "smilecare", "willow dental",
    "smile america", "dental arts group", "1st family dental",
    "children s dental group", "my kids dentist", "my kid s dentist",
    "dental associates group", "nadg", "dso",
}

# Corporate domains of DSO brands: listing on these is proof of affiliation.
DSO_DOMAINS = {
    "westerndental.com", "brident.com", "dentaldreams.com",
    "greatexpressions.com", "westcoastdental.com", "mysagedental.com",
    "aspendental.com", "heartland.com", "gentledental.com",
    "coastdental.com", "brightnow.com", "castledental.com",
    "monarchdental.com", "midwestdental.com", "kool-smiles.com",
    "dental365.com", "mintdentistry.com", "tend.com", "perfectteeth.com",
    "smiledoctors.com", "jeffersondental.com", "familiadental.com",
    "risasdental.com", "absolutedental.com", "lumiodental.com",
    "smilegeneration.com", "affordabledentures.com", "clearchoice.com",
}


def match_brands(text, include_generic=True):
    norm = f" {normalize(text)} "
    return sorted({
        b for b in DSO_BRANDS
        if f" {normalize(b)} " in norm
        and (include_generic or b not in GENERIC_BRANDS)
    })


def match_institution(text):
    lowered = ascii_lower(text)
    hits = {}
    for label, patterns in INSTITUTION_PATTERNS.items():
        found = [p for p in patterns if re.search(p, lowered)]
        if found:
            hits[label] = found
    return hits


def is_true(value):
    return str(value).strip().lower() in {"true", "1", "yes"}

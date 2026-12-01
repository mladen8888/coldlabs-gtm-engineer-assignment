"""Stage 2a: website evidence crawler (corrected replacement for the pilot).

Fixes vs. the 100-record pilot (whose output, website_verification.csv, is
preserved untouched):
  * robots.txt was fetched with the default "Python-urllib" user agent. Many
    WAFs return 403 to that UA and RobotFileParser turns any 401/403 into
    "disallow all", producing 36 false "robots_disallowed" results. robots.txt
    is now fetched with our own UA and interpreted per RFC 9309
    (4xx => no restrictions, 5xx/unreachable => full disallow).
  * Cross-domain redirects were treated as failures; they are now followed
    and the final domain is recorded for review.
  * Evidence is extracted for phone/address matching, distinct locations,
    JSON-LD, footer/copyright and privacy pages (where DSO parents are named).
  * Every fetch is cached on disk, so reruns are resumable and make no
    redundant requests.

Usage:
    python scripts/verify_practices.py            # all Google-derived candidates
    python scripts/verify_practices.py --limit 20 # smoke test
    python scripts/verify_practices.py --refresh  # ignore site-level cache
"""

import argparse
import csv
import gzip
import hashlib
import json
import re
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import warnings
warnings.filterwarnings("ignore")

import requests
from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    DENTAL_TERMS, get_host, is_shared_host, norm_phone, registered_domain,
)

ROOT = Path(__file__).resolve().parent.parent
PROCESSED = ROOT / "data" / "processed"
REPORTS = ROOT / "data" / "reports"
CACHE = ROOT / "data" / "cache"
PAGE_CACHE = CACHE / "pages"
SITE_CACHE = CACHE / "sites"

INPUT = PROCESSED / "qualification_results.csv"
PILOT = PROCESSED / "website_verification.csv"
OUTPUT = PROCESSED / "website_evidence.csv"
REPORT = REPORTS / "website_evidence_report.json"

UA_TOKEN = "DentalPracticeVerifier"
USER_AGENT = f"Mozilla/5.0 (compatible; {UA_TOKEN}/2.0; business verification)"
WORKERS = 8
CONNECT_TIMEOUT = 8
READ_TIMEOUT = 15
MAX_PAGES = 8
MIN_DELAY = 0.75
MAX_CRAWL_DELAY = 10
MAX_BYTES = 2_000_000

PAGE_HINTS = [
    ("location", 10), ("office", 8), ("about", 9), ("team", 8),
    ("doctor", 8), ("dentist", 7), ("meet", 7), ("staff", 5),
    ("our-practice", 6), ("contact", 6), ("privacy", 4), ("bio", 4),
    ("dr-", 5), ("history", 3),
]

PARKED_PATTERNS = re.compile(
    r"(domain (is|may be) for sale|buy this domain|this domain is parked|"
    r"parked free|domain has expired|account (has been )?suspended|"
    r"website coming soon|site is under construction|hugedomains|"
    r"godaddy\.com/domainsearch|sedoparking|this site can.t be reached|"
    r"default web site page|welcome to nginx|it works!)",
    re.IGNORECASE,
)
CHALLENGE_PATTERNS = re.compile(
    r"(just a moment\.\.\.|attention required! \| cloudflare|"
    r"cf-browser-verification|cf_chl_|checking your browser|"
    r"access denied|request unsuccessful\. incapsula|ddos protection by)",
    re.IGNORECASE,
)
JS_PATTERNS = re.compile(
    r"(enable javascript|requires javascript|javascript is (disabled|required))",
    re.IGNORECASE,
)
OWNERSHIP_PATTERNS = re.compile(
    r"\b(owner|co-owner|owns|owned|founded|founder|founding|"
    r"established (the|this|our|his|her) (practice|office)|"
    r"opened (his|her|their|the|our) (own )?(practice|office)|"
    r"purchased (the|this) practice|took over the practice|acquired (the|this) practice|"
    r"(started|began|built|opened) (his|her|their) (own )?(dental )?practice|"
    r"lead dentist|principal dentist|practice owner|proprietor|has owned|"
    r"privately[- ]owned|independently[- ]owned|family[- ]owned|"
    r"locally[- ]owned|doctor[- ]owned|dentist[- ]owned|"
    r"not a (corporate|chain)|independent (dental )?practice|"
    r"private (dental )?practice|solo practice)\b",
    re.IGNORECASE,
)
DSO_TEXT_PATTERNS = re.compile(
    r"(dental (support|service|services|management) organi[sz]ation|"
    r"\bDSO\b|supported by [A-Z][\w&' ]{2,40}|"
    r"(proud |a )?(member|part) of (the )?[A-Z][\w&' ]{2,40} "
    r"(family|network|group) of (dental )?(practices|offices)|"
    r"managed by [A-Z][\w&' ]{2,40}|affiliated (dental )?practices?|"
    r"(administrative|business|management) (support|services) "
    r"(are |is )?provided by [A-Z][\w&' ]{2,40}|"
    r"non-clinical (business |administrative )?(support )?services|"
    r"business support services to|support services to independently owned)",
)
LOCATION_PHRASE = re.compile(
    r"\b(\d{1,3}|two|three|four|five|six|seven|eight|nine|ten|eleven|"
    r"twelve|fifteen|twenty|dozens of|over \d+|\d+\+)\s+"
    r"(convenient(ly located)?\s+|dental\s+|office\s+|clinic\s+)?"
    r"(locations|offices|practices|clinics)\b",
    re.IGNORECASE,
)
PHONE_RE = re.compile(r"\(?\b(\d{3})\)?[\s.\-]?(\d{3})[\s.\-](\d{4})\b")
STATE_ZIP_RE = re.compile(
    r"\b(AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|"
    r"MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|"
    r"UT|VT|VA|WA|WV|WI|WY|DC|California|Texas|Florida|New York|Illinois|"
    r"Pennsylvania)\.?,?\s+(\d{5})(?:-\d{4})?\b"
)
STREET_NUM_RE = re.compile(r"\b(\d{1,6})(?:-\d{1,5})?\s+[A-Za-z0-9]")
DR_NAME_RE = re.compile(
    r"\bDr\.?\s+([A-Z][a-zA-Z'\-]+(?:\s+[A-Z]\.)?(?:\s+[A-Z][a-zA-Z'\-]+)?)"
)
CRED_NAME_RE = re.compile(
    r"\b([A-Z][a-zA-Z'\-]+(?:\s+[A-Z]\.?)?\s+[A-Z][a-zA-Z'\-]+),?\s+"
    r"(D\.?D\.?S|D\.?M\.?D)\b"
)
COPYRIGHT_RE = re.compile(
    r"(?:©|&copy;|copyright)\s*(?:\d{4}\s*[-–]?\s*)?(?:\d{4})?\s*"
    r"([^|\n]{2,120})",
    re.IGNORECASE,
)

_robots_lock = threading.Lock()


def clean_url(url):
    url = str(url or "").strip()
    if not url:
        return ""
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    parts = urlsplit(url)
    query = "&".join(
        q for q in parts.query.split("&")
        if q and not q.lower().startswith(("utm_", "gclid", "fbclid"))
    )
    return urlunsplit((parts.scheme, parts.netloc, parts.path or "/", query, ""))


def cache_path(url):
    digest = hashlib.sha1(url.encode()).hexdigest()
    return PAGE_CACHE / digest[:2] / f"{digest}.json.gz"


def fetch(session, url):
    """GET with disk cache, one retry on timeout/5xx. Returns dict."""
    path = cache_path(url)
    if path.exists():
        with gzip.open(path, "rt", encoding="utf-8") as f:
            return json.load(f)

    result = {"url": url, "final_url": "", "status": 0, "content_type": "",
              "html": "", "error": "", "fetched_at": time.time()}
    for attempt in range(2):
        try:
            resp = session.get(
                url, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
                allow_redirects=True, stream=True,
            )
            body = resp.raw.read(MAX_BYTES, decode_content=True)
            result.update(
                final_url=resp.url, status=resp.status_code,
                content_type=resp.headers.get("Content-Type", ""),
                error="",
            )
            if "html" in result["content_type"].lower() or not result["content_type"]:
                enc = resp.encoding or "utf-8"
                if enc.lower() == "iso-8859-1":
                    enc = "utf-8"
                result["html"] = body.decode(enc, errors="replace")
            if resp.status_code >= 500 and attempt == 0:
                time.sleep(2)
                continue
            break
        except requests.exceptions.SSLError as e:
            # The system Python here links LibreSSL 2.8.3, which fails TLS
            # handshakes that curl completes. Fall back to curl (same UA,
            # same URL) — a client limitation, not a site restriction.
            curl = curl_fetch(url)
            if curl:
                result.update(curl)
                result["error"] = ""
                break
            result["error"] = f"ssl_error: {str(e)[:160]}"
            break
        except requests.exceptions.ConnectionError as e:
            msg = str(e)
            if re.search(r"NameResolution|nodename nor servname|"
                         r"Name or service not known|getaddrinfo", msg):
                result["error"] = "dns_failure"
                break
            result["error"] = f"connection_error: {msg[:160]}"
            if attempt == 0:
                time.sleep(2)
        except requests.exceptions.Timeout:
            result["error"] = "timeout"
            if attempt == 0:
                time.sleep(2)
        except Exception as e:  # noqa: BLE001
            result["error"] = f"error: {type(e).__name__}: {str(e)[:160]}"
            break

    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as f:
        json.dump(result, f)
    return result


def curl_fetch(url):
    import subprocess
    marker = "\n__CURL_META__"
    try:
        proc = subprocess.run(
            ["curl", "-sL", "--max-time", str(READ_TIMEOUT + CONNECT_TIMEOUT),
             "--max-filesize", str(MAX_BYTES), "-A", USER_AGENT,
             "-w", marker + "%{http_code} %{url_effective} %{content_type}", url],
            capture_output=True, timeout=READ_TIMEOUT + CONNECT_TIMEOUT + 5,
        )
    except Exception:  # noqa: BLE001
        return None
    out = proc.stdout.decode("utf-8", errors="replace")
    if marker not in out:
        return None
    body, meta = out.rsplit(marker, 1)
    parts = meta.split(" ", 2)
    try:
        code = int(parts[0])
    except ValueError:
        return None
    if code == 0:
        return None
    return {"status": code, "final_url": parts[1] if len(parts) > 1 else url,
            "content_type": parts[2] if len(parts) > 2 else "",
            "html": body, "via": "curl_tls_fallback"}


def load_robots(session, base):
    """RFC 9309 interpretation. Returns (parser_or_None, status, delay)."""
    page = fetch(session, base + "/robots.txt")
    code = page["status"]
    if page["error"] == "dns_failure":
        return None, "dns_failure", 0
    if code == 200:
        parser = RobotFileParser()
        text = page["html"] or ""
        if "<html" in text[:500].lower():
            # Soft-404 HTML page instead of robots.txt => no rules.
            parser.parse([])
            return parser, "robots_soft404_allow_all", 0
        parser.parse(text.splitlines())
        delay = parser.crawl_delay(UA_TOKEN) or 0
        return parser, "robots_parsed", min(float(delay), MAX_CRAWL_DELAY)
    if 400 <= code < 500:
        parser = RobotFileParser()
        parser.parse([])
        return parser, f"robots_{code}_allow_all", 0
    if code >= 500:
        return None, f"robots_{code}_disallow_all", 0
    return None, f"robots_unreachable:{page['error'][:60]}", 0


def allowed(parser, url):
    if parser is None:
        return False
    with _robots_lock:
        return parser.can_fetch(UA_TOKEN, url)


def parse_page(page):
    soup = BeautifulSoup(page["html"] or "", "html.parser")
    jsonld = []
    for tag in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            jsonld.append(json.loads(tag.string or ""))
        except Exception:  # noqa: BLE001
            pass
    links = []
    for a in soup.find_all("a", href=True):
        links.append((a["href"], a.get_text(" ", strip=True)[:80]))
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    footer = " ".join(
        f.get_text(" ", strip=True) for f in soup.find_all("footer")
    )
    for tag in soup(["script", "style", "noscript", "svg", "template"]):
        tag.decompose()
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    return {"title": title, "text": text, "links": links,
            "jsonld": jsonld, "footer": footer}


def walk_jsonld(node, out):
    if isinstance(node, list):
        for item in node:
            walk_jsonld(item, out)
    elif isinstance(node, dict):
        types = node.get("@type")
        types = types if isinstance(types, list) else [types]
        out["types"].update(str(t) for t in types if t)
        for key in ("parentOrganization", "brand", "memberOf"):
            if key in node:
                val = node[key]
                name = val.get("name") if isinstance(val, dict) else val
                if name:
                    out["parents"].add(f"{key}: {str(name)[:80]}")
        addr = node.get("address")
        if isinstance(addr, dict) and addr.get("postalCode"):
            out["addresses"].add(
                f"{addr.get('streetAddress', '')}|{str(addr.get('postalCode'))[:5]}"
            )
        for value in node.values():
            if isinstance(value, (dict, list)):
                walk_jsonld(value, out)


def excerpt_all(pattern, text, url, limit=6, width=110):
    out = []
    for m in pattern.finditer(text):
        s, e = max(0, m.start() - width), min(len(text), m.end() + width)
        out.append(f"{url} | …{text[s:e].strip()}…")
        if len(out) >= limit:
            break
    return out


def pick_links(base_url, links, reg):
    scored = {}
    for href, label in links:
        target = urljoin(base_url, href).split("#")[0]
        parts = urlsplit(target)
        if parts.scheme not in ("http", "https"):
            continue
        if registered_domain(target) != reg:
            continue
        if re.search(r"\.(pdf|jpg|jpeg|png|gif|zip|docx?)$", parts.path, re.I):
            continue
        hay = (parts.path + " " + label).lower()
        score = sum(w for key, w in PAGE_HINTS if key in hay)
        if score and target.rstrip("/") != base_url.rstrip("/"):
            scored[target] = max(score, scored.get(target, 0))
    return [u for u, _ in sorted(scored.items(), key=lambda kv: -kv[1])]


def crawl_site(start_url, seeds=()):
    reg = registered_domain(start_url)
    site_file = SITE_CACHE / f"{reg}.json"
    session = requests.Session()
    session.headers.update({
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-US,en;q=0.8",
    })

    ev = {
        "domain": reg, "start_url": start_url, "final_url": "",
        "final_domain": "", "cross_domain_redirect": False,
        "robots_status": "", "http_status": "", "fetch_error": "",
        "access_status": "", "title": "", "pages_checked": [],
        "pages_blocked_by_robots": [], "dental_term_count": 0,
        "text_chars": 0, "phones": [], "zips": [], "location_keys": [],
        "location_link_slugs": [], "location_phrases": [],
        "ownership_excerpts": [], "dso_excerpts": [], "jsonld_types": [],
        "jsonld_parents": [], "jsonld_addresses": [], "copyright": [],
        "dentist_names": [], "brand_text": "", "page_errors": [],
    }

    base = f"{urlsplit(start_url).scheme}://{urlsplit(start_url).netloc}"
    robots, robots_status, delay = load_robots(session, base)
    ev["robots_status"] = robots_status
    delay = max(MIN_DELAY, delay)

    if robots_status == "dns_failure":
        ev["access_status"] = "dns_failure"
        return ev
    if robots is None:
        ev["access_status"] = "robots_unavailable_not_fetched"
        return ev
    if not allowed(robots, start_url):
        ev["access_status"] = "robots_disallowed"
        return ev

    home = fetch(session, start_url)
    ev["http_status"] = home["status"]
    ev["fetch_error"] = home["error"]
    ev["final_url"] = home["final_url"]
    ev["final_domain"] = registered_domain(home["final_url"]) if home["final_url"] else ""
    ev["cross_domain_redirect"] = bool(ev["final_domain"] and ev["final_domain"] != reg)

    if home["error"]:
        ev["access_status"] = (
            "dns_failure" if home["error"] == "dns_failure"
            else "timeout" if home["error"] == "timeout"
            else "connection_error"
        )
        return ev

    parsed_home = parse_page(home)
    raw = (home["html"] or "")[:5000]
    if home["status"] in (401, 403, 429, 503) or CHALLENGE_PATTERNS.search(
            parsed_home["title"] + " " + raw):
        ev["access_status"] = f"blocked_http_{home['status']}"
        return ev
    if home["status"] == 404 or home["status"] >= 400:
        ev["access_status"] = f"http_{home['status']}"
        return ev
    if PARKED_PATTERNS.search(parsed_home["title"] + " " + parsed_home["text"][:3000]):
        ev["access_status"] = "parked_or_inactive"
        ev["title"] = parsed_home["title"][:150]
        return ev

    ev["title"] = parsed_home["title"][:150]
    pages = [(home["final_url"], parsed_home)]
    final_reg = ev["final_domain"] or reg
    candidates = list(dict.fromkeys(
        [s for s in seeds if registered_domain(s) == final_reg]
        + pick_links(home["final_url"], parsed_home["links"], final_reg)
    ))

    final_base = f"{urlsplit(home['final_url']).scheme}://{urlsplit(home['final_url']).netloc}"
    if final_reg != reg:
        robots, robots_status2, d2 = load_robots(session, final_base)
        ev["robots_status"] += f"; final:{robots_status2}"
        delay = max(delay, d2)

    for target in candidates[: MAX_PAGES - 1]:
        if not allowed(robots, target):
            ev["pages_blocked_by_robots"].append(target)
            continue
        cached = cache_path(target).exists()
        if not cached:
            time.sleep(delay)
        page = fetch(session, target)
        if page["error"] or page["status"] >= 400 or not page["html"]:
            ev["page_errors"].append(f"{target}: {page['status']} {page['error'][:60]}")
            continue
        pages.append((page["final_url"], parse_page(page)))

    jl = {"types": set(), "parents": set(), "addresses": set()}
    phones, zips, loc_keys, slugs, names = set(), set(), set(), set(), Counter()
    all_text_len, dental = 0, 0
    brand_text_parts = [parsed_home["title"]]

    for url, p in pages:
        ev["pages_checked"].append(url)
        text = p["text"]
        all_text_len += len(text)
        dental += len(DENTAL_TERMS.findall(text))
        for d in p["jsonld"]:
            walk_jsonld(d, jl)
        for href, _ in p["links"]:
            if href.lower().startswith("tel:"):
                ph = norm_phone(href[4:])
                if ph:
                    phones.add(ph)
            m = re.search(r"/(?:locations?|offices?)/([a-z0-9\-]{3,60})/?$",
                          urlsplit(urljoin(url, href)).path.lower())
            if m and registered_domain(urljoin(url, href)) == final_reg:
                slugs.add(m.group(1))
        for m in PHONE_RE.finditer(text):
            phones.add("".join(m.groups()))
        for m in STATE_ZIP_RE.finditer(text):
            zips.add(m.group(2))
            window = text[max(0, m.start() - 90): m.start()]
            nums = STREET_NUM_RE.findall(window)
            if nums:
                loc_keys.add(f"{nums[-1]}|{m.group(2)}")
        for m in LOCATION_PHRASE.finditer(text):
            s = max(0, m.start() - 60)
            ev["location_phrases"].append(f"{url} | …{text[s:m.end() + 60]}…")
        ev["ownership_excerpts"] += excerpt_all(OWNERSHIP_PATTERNS, text, url, 10)
        ev["dso_excerpts"] += excerpt_all(DSO_TEXT_PATTERNS, text, url, 4)
        for m in COPYRIGHT_RE.finditer(p["footer"] or text[-1500:]):
            ev["copyright"].append(m.group(0)[:140])
        for m in DR_NAME_RE.finditer(text):
            names[m.group(1).strip()] += 1
        for m in CRED_NAME_RE.finditer(text):
            names["*" + m.group(1).strip()] += 1
        brand_text_parts.append(p["footer"][-600:])
        if "privacy" in url.lower() or "terms" in url.lower():
            brand_text_parts.append(text[:6000])

    ev["text_chars"] = all_text_len
    ev["dental_term_count"] = dental
    ev["phones"] = sorted(phones)[:40]
    ev["zips"] = sorted(zips)[:40]
    ev["location_keys"] = sorted(loc_keys)[:40]
    ev["location_link_slugs"] = sorted(slugs)[:40]
    ev["jsonld_types"] = sorted(jl["types"])[:20]
    ev["jsonld_parents"] = sorted(jl["parents"])[:10]
    ev["jsonld_addresses"] = sorted(jl["addresses"])[:20]
    ev["dentist_names"] = [n for n, _ in names.most_common(25)]
    ev["copyright"] = list(dict.fromkeys(ev["copyright"]))[:5]
    ev["location_phrases"] = ev["location_phrases"][:8]
    ev["ownership_excerpts"] = ev["ownership_excerpts"][:30]
    ev["dso_excerpts"] = ev["dso_excerpts"][:8]
    ev["brand_text"] = " ".join(brand_text_parts)[:12000]

    if all_text_len < 400 or (all_text_len < 1500 and JS_PATTERNS.search(raw)):
        ev["access_status"] = "js_required_or_empty"
    else:
        ev["access_status"] = "accessible"
    return ev


def run_site(start_url, seeds, refresh):
    reg = registered_domain(start_url)
    site_file = SITE_CACHE / f"{reg}.json"
    if site_file.exists() and not refresh:
        return json.loads(site_file.read_text())
    try:
        ev = crawl_site(start_url, seeds)
    except Exception as e:  # noqa: BLE001
        ev = {"domain": reg, "start_url": start_url,
              "access_status": "crawler_error",
              "fetch_error": f"{type(e).__name__}: {str(e)[:200]}"}
    ev["checked_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    SITE_CACHE.mkdir(parents=True, exist_ok=True)
    site_file.write_text(json.dumps(ev))
    return ev


def main():
    global MAX_PAGES
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--input", default=str(INPUT))
    ap.add_argument("--max-pages", type=int, default=MAX_PAGES,
                    help="pages per site incl. homepage (deeper pass for unresolved sites)")
    ap.add_argument("--domains", default="",
                    help="file with one registered domain per line: only (re)crawl these")
    args = ap.parse_args()

    with open(args.input, encoding="utf-8-sig", newline="") as f:
        rows = [r for r in csv.DictReader(f)]
    # Every Google-derived record (screened + flagged + missing-data) and any
    # NPPES record that has been enriched with a website.
    rows = [r for r in rows if r.get("website")]

    seeds = {}
    if PILOT.exists():
        with PILOT.open(encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                for u in (r.get("pages_checked") or "").split(" | "):
                    if u.strip():
                        seeds.setdefault(registered_domain(r["website"]), []).append(u.strip())

    targets = {}
    skipped = Counter()
    for r in rows:
        url = clean_url(r["website"])
        if is_shared_host(url):
            skipped["shared_or_directory_host"] += 1
            continue
        reg = registered_domain(url)
        if reg and reg not in targets:
            targets[reg] = url

    MAX_PAGES = args.max_pages
    only = set()
    if args.domains:
        only = {l.strip() for l in open(args.domains) if l.strip()}
        for d in only:
            (SITE_CACHE / f"{d}.json").unlink(missing_ok=True)
    items = [(d, u) for d, u in targets.items() if not only or d in only]
    if args.limit:
        items = items[: args.limit]
    print(f"Unique practice domains to verify: {len(items)} "
          f"(skipped listings on shared hosts: {dict(skipped)})", flush=True)

    PAGE_CACHE.mkdir(parents=True, exist_ok=True)
    results = []
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = {ex.submit(run_site, url, seeds.get(reg, []), args.refresh): reg
                for reg, url in items}
        for i, fut in enumerate(as_completed(futs), 1):
            ev = fut.result()
            results.append(ev)
            print(f"[{i}/{len(items)}] {ev['domain']}: {ev['access_status']}", flush=True)

    # Outputs always cover every target domain (from the site cache), even
    # when only a subset was (re)crawled in this run.
    results = [json.loads((SITE_CACHE / f"{d}.json").read_text())
               for d in targets if (SITE_CACHE / f"{d}.json").exists()]
    fields = list(dict.fromkeys(k for ev in results for k in ev))
    with OUTPUT.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for ev in sorted(results, key=lambda e: e["domain"]):
            w.writerow({k: (" || ".join(map(str, v)) if isinstance(v, list) else v)
                        for k, v in ev.items()})

    pages_fetched = sum(1 for _ in PAGE_CACHE.rglob("*.json.gz"))
    report = {
        "unique_domains_verified": len(results),
        "access_status": dict(Counter(e["access_status"] for e in results)),
        "robots_status": dict(Counter(
            (e.get("robots_status") or "").split(";")[0].split(":")[0]
            for e in results)),
        "cached_http_requests_total": pages_fetched,
        "listings_on_shared_hosts_skipped": dict(skipped),
        "user_agent": USER_AGENT,
        "paid_api_calls": 0,
    }
    REPORT.write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()

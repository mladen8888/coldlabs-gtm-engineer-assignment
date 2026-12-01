"""Part 5 offline tests — no network, no paid API calls.

Run:  python tests/test_part5.py   (or pytest tests/test_part5.py)
All provider responses are fixtures shaped like compass/crawler-google-places
dataset items (placeId, title, website, location, categoryName, categories,
totalScore, reviewsCount, permanentlyClosed, reviews[...]).
"""

import csv
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import enrich_dental_leads as E  # noqa: E402

LAT, LNG = 32.64, -117.08     # prospect location
MI = 1 / 69.0                  # ~1 mile of latitude


def place(pid, title, website="", zip5="91911", city="Chula Vista", state="California",
          rating=3.6, reviews=40, cat="Dentist", cats=None, lat=LAT, lng=LNG, closed=False, address=None):
    return {"placeId": pid, "title": title, "website": website, "postalCode": zip5, "city": city,
            "state": state, "totalScore": rating, "reviewsCount": reviews, "categoryName": cat,
            "categories": cats or [cat], "location": {"lat": lat, "lng": lng},
            "permanentlyClosed": closed, "temporarilyClosed": False,
            "address": address or f"1 Main St, {city}", "url": f"https://maps.google.com/?cid={pid}"}


def review(rid, stars, date, text="The wait was very long and nobody apologized", name="Sarah Miller"):
    return {"reviewId": rid, "stars": stars, "publishedAtDate": date, "text": text, "name": name,
            "reviewUrl": f"https://maps.google.com/review/{rid}", "reviewOrigin": "Google"}


class FakeProvider:
    """Stands in for ApifyProvider; records calls, never touches the network.
    `detail` holds the listing's reviews (compass shape); negative_reviews()
    serves them like serpdata: 1–2★ only, newest first, paged by continue token."""

    def __init__(self, search=None, fallback=None, detail=None, nearby=None, fail=None,
                 serp_fail=None, cached_reviews=None, cached_nearby=None):
        self._search, self._fallback = search or [], fallback or []
        self._detail, self._nearby = detail, nearby or {}
        self.fail, self.serp_fail = fail, serp_fail
        self._cached_reviews, self._cached_nearby = cached_reviews, cached_nearby or []
        self.calls = []

    def search(self, strings, n, reuse_query=None):
        self.calls.append(("search", strings))
        if self.fail:
            raise self.fail
        return (self._fallback if strings[0].startswith("dentist ") else self._search), "2026-12-01T00:00:00Z"

    def negative_reviews(self, pid, size, token=None):
        self.calls.append(("serp", pid, size, token))
        if self.serp_fail:
            raise self.serp_fail
        revs = (self._detail or {}).get("reviews") or []
        negs = sorted((r for r in revs if r["stars"] in (1, 2)), key=lambda r: r["publishedAtDate"], reverse=True)
        off = int(token or 0)
        page = negs[off:off + size]
        nxt = str(off + size) if off + size < len(negs) else None
        return [{"placeId": pid, "continueToken": nxt, "reviews": [
            {"reviewId": r["reviewId"], "rating": r["stars"], "publishedAt": r["publishedAtDate"],
             "authorName": r["name"], "text": r["text"], "reviewUrl": r["reviewUrl"]} for r in page]}], \
            "2026-12-01T00:00:00Z"

    def place_with_reviews(self, pid, n):
        self.calls.append(("reviews", pid, n))
        d = dict(self._detail or {})
        d["reviews"] = sorted(d.get("reviews") or [], key=lambda r: r["publishedAtDate"], reverse=True)[:n]
        return [d], "2026-12-01T00:00:00Z"

    def cached_place_reviews(self, pid):
        return self._cached_reviews

    def cached_nearby(self, lat, lng, max_offset):
        return self._cached_nearby

    @staticmethod
    def load_items(entry):
        return entry["items"]

    def nearby_dentists(self, lat, lng, radius, n):
        self.calls.append(("nearby", radius))
        return self._nearby.get(radius, []), "2026-12-01T00:00:00Z"


def site(domain):
    return {"names": ["Family Dental Care"], "final_domain": "", "status": "200"}


PROSPECT = place("P1", "Family Dental Care", "https://www.chulavistafamilydentist.net/")


def competitors_3mi():
    return [
        place("C1", "Bright Smiles Dental, LLC", "https://brightsmiles.com", rating=4.8, reviews=300, lat=LAT + MI),
        place("C2", "Bonita Dental Group | Best Dentist in Chula Vista", "https://bonitadental.com",
              rating=4.5, reviews=120, lat=LAT + 2 * MI),
        place("C3", "Sunrise Pediatric Dentistry", "https://sunrisekids.com", rating=4.9, reviews=80,
              cat="Pediatric dentist", lat=LAT + 0.5 * MI),
    ]


# ------------------------------------------------------------ listing resolution
def test_successful_listing_resolution():
    other = place("X", "Family Dental Care", "https://familydentalcare-sd.com")
    r = E.resolve_listing([other, PROSPECT], "chulavistafamilydentist.net", [], "chula vista", "CA", "91911", [])
    assert r["status"] == "matched" and r["place"]["placeId"] == "P1"
    assert r["evidence"]["match"] == "domain+zip+city"


def test_incorrect_domain_match_rejected():
    impostor = place("X", "Family Dental Care", "https://otherpractice.com")
    r = E.resolve_listing([impostor], "chulavistafamilydentist.net", [], "chula vista", "CA", "91911",
                          ["Family Dental Care"])
    assert r["status"] == "listing_not_found"
    assert r["evidence"]["rejected"][0]["reason"].startswith("different_website_domain")


def test_multi_location_picks_supplied_geography():
    a = place("A", "Smile Co", "https://smileco.com", zip5="91911", address="1 A St")
    b = place("B", "Smile Co", "https://smileco.com/b", zip5="92101", city="San Diego", address="9 B St")
    r = E.resolve_listing([b, a], "smileco.com", [], "chula vista", "CA", "91911", [])
    assert r["status"] == "matched" and r["place"]["placeId"] == "A"


def test_ambiguous_listings():
    a = place("A", "Smile Co", "https://smileco.com", address="1 A St")
    b = place("B", "Smile Co", "https://smileco.com", address="900 Other Ave")
    r = E.resolve_listing([a, b], "smileco.com", [], "chula vista", "CA", "91911", [])
    assert r["status"] == "ambiguous_listing" and r["place"] is None
    # same domain, but neither listing in the supplied ZIP or city
    c = place("C", "Smile Co", "https://smileco.com", zip5="10001", city="New York", state="New York")
    r = E.resolve_listing([c], "smileco.com", [], "chula vista", "CA", "91911", [])
    assert r["status"] == "listing_not_found"


def test_same_building_with_suite_is_not_ambiguous():
    a = place("A", "Santa Clara Dental", "https://sjfamilydentist.com", zip5="95112", reviews=19,
              address="478 E Santa Clara St, San Jose, CA 95112", city="San Jose")
    b = place("B", "Steve P. Trinh, DDS, PC", "https://sjfamilydentist.com", zip5="95112", reviews=3,
              address="478 E Santa Clara St Ste 103, San Jose, CA 95112", city="San Jose")
    r = E.resolve_listing([b, a], "sjfamilydentist.com", [], "san jose", "CA", "95112", [])
    assert r["status"] == "matched" and r["place"]["placeId"] == "A"      # most-reviewed listing
    c = dict(b, placeId="C", address="1207 E Santa Clara St, San Jose, CA 95112")
    assert E.resolve_listing([a, c], "sjfamilydentist.com", [], "san jose", "CA", "95112", [])["status"] \
        == "ambiguous_listing"                                             # different building


def test_website_address_disambiguates_multi_location():
    a = place("A", "GP Dental", "https://gpdental.nyc", zip5="11373", city="Elmhurst", state="New York",
              address="82-02 Grand Ave, Elmhurst, NY 11373")
    b = place("B", "GP Dental", "https://gpdental.nyc", zip5="11373", city="Elmhurst", state="New York",
              address="86-16 Whitney Ave, Elmhurst, NY 11373")
    keys = E.site_street_keys("Visit us at 8616 Whitney Ave. Elmhurst, NY 11373")
    r = E.resolve_listing([a, b], "gpdental.nyc", [], "elmhurst", "NY", "11373", [], keys)
    assert r["status"] == "matched" and r["place"]["placeId"] == "B"
    assert r["evidence"]["website_address_match"] == "8616|whitney"
    both = E.site_street_keys("8202 Grand Ave and 86-16 Whitney Ave")
    assert E.resolve_listing([a, b], "gpdental.nyc", [], "elmhurst", "NY", "11373", [], both)["status"] \
        == "ambiguous_listing"                                    # website lists both -> stay ambiguous
    assert E.resolve_listing([a, b], "gpdental.nyc", [], "elmhurst", "NY", "11373", [], [])["status"] \
        == "ambiguous_listing"


def test_missing_listing_row_kept():
    prov = FakeProvider(search=[], fallback=[])
    a = E.process_row(1, {"domain": "nolisting.com", "city": "Austin", "state": "TX", "zip": "78701"},
                      prov, site_lookup=site)
    assert a["status"] == "listing_not_found"
    assert [c[0] for c in prov.calls] == ["search", "search"]      # direct search + fallback, no reviews/nearby


def test_invalid_domain_and_blank_zip():
    a = E.process_row(1, {"domain": "not a domain", "city": "X", "state": "CA", "zip": ""},
                      FakeProvider(), site_lookup=site)
    assert a["status"] == "invalid_domain"
    assert E.normalize_domain("https://www.Example.com/contact?x=1") == "example.com"
    assert E.normalize_domain("facebook.com/somepractice") == ""
    prov = FakeProvider(search=[PROSPECT], detail=dict(PROSPECT, reviews=[]), nearby={3: competitors_3mi()})
    a = E.process_row(1, {"domain": "chulavistafamilydentist.net", "city": "Chula Vista", "state": "CA", "zip": ""},
                      prov, site_lookup=site)
    assert a["status"] == "processed" and "zip_missing" in a["flags"]


def test_site_name_prefers_brand_over_seo_title():
    assert E.site_names("Dentists Chula Vista, CA | Family Dental Care", [], "")[0] == "Family Dental Care"
    assert E.site_names("Dentist in Downey, CA | Mission Dental Group", [], "")[0] == "Mission Dental Group"
    assert E.site_names("For Smiles Only/Joliet, IL", [], "", "forsmilesonlydds.com")[0] == "For Smiles Only"
    assert E.site_names("Home/Joliet, IL", [], "", "forsmilesonlydds.com") == []


# ------------------------------------------------------------ reviews
def test_review_filter_order_dedup_rating_only():
    revs = [
        review("r1", 5, "2026-11-30T10:00:00Z"),
        review("r2", 1, "2026-01-01T10:00:00Z"),
        review("r3", 2, "2026-10-01T10:00:00Z"),
        review("r3", 2, "2026-10-01T10:00:00Z"),                    # duplicate
        review("r4", 1, "2026-11-01T10:00:00Z", text=""),           # rating-only
        review("r5", 3, "2026-11-15T10:00:00Z"),
        review("r6", 1, "2025-05-01T10:00:00Z"),
        dict(review("r7", 1, "2026-11-20T10:00:00Z"), reviewOrigin="Tripadvisor"),
    ]
    sel = E.select_negative_reviews(revs)
    assert [r["reviewId"] for r in sel["selected"]] == ["r3", "r2", "r6"]      # newest first, 1–2 stars
    assert sel["negatives_found"] == 4 and sel["rating_only"] == 1


def test_most_recent_negatives_not_limited_to_recent_overall():
    # 30 newer positive reviews precede the negatives: they must still be found
    revs = [review(f"p{i}", 5, f"2026-11-{i % 28 + 1:02d}T00:00:00Z") for i in range(30)]
    revs += [review(f"n{i}", 1, f"2025-0{i + 1}-01T00:00:00Z") for i in range(7)]
    sel = E.select_negative_reviews(revs)
    assert [r["reviewId"] for r in sel["selected"]] == ["n6", "n5", "n4", "n3", "n2"]


def test_insufficient_reviews_not_padded():
    detail = dict(PROSPECT, reviews=[review("r1", 1, "2026-01-01T00:00:00Z"),
                                     review("r2", 5, "2026-02-01T00:00:00Z")], reviewsCount=2)
    prov = FakeProvider(search=[PROSPECT], detail=detail, nearby={3: competitors_3mi()})
    a = E.process_row(1, {"domain": "chulavistafamilydentist.net", "city": "Chula Vista", "state": "CA",
                          "zip": "91911"}, prov, site_lookup=site)
    assert len(a["review_candidates"]) == 1
    E.apply_summaries([a], {})
    assert len(a["selected_reviews"]) == 1 and "insufficient_reviews" in a["flags"]
    assert "review_window_truncated" not in a["flags"]           # all reviews scanned


def test_non_complaint_skipped_for_next_newest():
    cands = [{"review_id": f"r{i}", "text_hash": "h", "stars": 1, "text": "t"} for i in range(7)]
    a = {"review_candidates": cands, "flags": [], "reviews_window_complete": True}
    summ = {(f"r{i}", "h"): "reported long wait times" for i in range(7)}
    summ[("r1", "h")] = E.SKIP_SUMMARY
    todo = E.apply_summaries([a], summ)
    assert not todo and [r["review_id"] for r in a["selected_reviews"]] == ["r0", "r2", "r3", "r4", "r5"]


def test_summary_validation_four_to_five_words():
    assert E.validate_summary("reported excessive appointment waiting")[0]
    assert E.validate_summary("reported unexpected charges after visit")[0]
    assert not E.validate_summary("long wait")[0]
    assert not E.validate_summary("reported very rude staff at front desk")[0]   # 7 words
    assert not E.validate_summary("excessive appointment waiting time")[0]       # not attributed
    assert not E.validate_summary("reported Dr Smith was rude")[0]               # name / capitals
    assert not E.validate_summary("reported 300 dollar surprise bill")[0]        # digits


def test_reviewer_name_and_bullet_format():
    assert E.short_reviewer_name("Sarah Miller") == "Sarah M."
    assert E.short_reviewer_name("José de la Cruz") == "José C."
    assert E.short_reviewer_name("Madonna") == "Madonna"
    out = E.format_bad_reviews([{"reviewer": "Sarah M.", "summary": "reported excessive appointment waiting"}])
    assert out == "- Sarah M. - reported excessive appointment waiting"


def test_summaries_roundtrip_requires_matching_text():
    audits = [{"flags": [], "review_candidates": [{"review_id": "r1", "text_hash": "h1", "stars": 1, "text": "t"},
                                                  {"review_id": "r2", "text_hash": "h2", "stars": 2, "text": "t"}]}]
    todo = E.apply_summaries(audits, {("r1", "h1"): "reported rude front desk staff",
                                      ("r2", "OLD"): "reported long wait times"})
    assert audits[0]["selected_reviews"][0]["summary"] == "reported rude front desk staff"
    assert [t["review_id"] for t in todo] == ["r2"]                 # edited review -> re-summarize


# ------------------------------------------------------------ competitors
def test_competitor_exclusions_and_ranking():
    pool = competitors_3mi() + [
        dict(PROSPECT),                                                               # itself
        place("S2", "Family Dental Care", "https://chulavistafamilydentist.net/b", rating=4.7),  # same org
        place("D1", "Bright Smiles Dental", "https://brightsmiles.com/loc2", rating=4.6, reviews=90),  # dup org
        place("L1", "Precision Dental Lab", cat="Dental laboratory", rating=4.9),
        place("O1", "Elite Orthodontics", "https://eliteortho.com", cat="Orthodontist", rating=4.9),  # no overlap
        place("N1", "Chula Vista Pharmacy", "https://cvpharm.com", cat="Pharmacy", rating=4.9),
        place("Z1", "Closed Dental", "https://closed.com", rating=4.9, closed=True),
        place("F1", "Far Dental", "https://far.com", rating=4.9, lat=LAT + 4 * MI),
        place("R1", "Low Dental", "https://low.com", rating=3.9),
        place("Y1", "Few Reviews Dental", "https://few.com", rating=5.0, reviews=2),
    ]
    ranked, log = E.evaluate_competitors(PROSPECT, pool, 3)
    reasons = {e["place_id"]: e["reason"] for e in log}
    assert reasons["P1"] == "prospect_itself"
    assert reasons["S2"] == "same_organization_as_prospect"
    assert reasons["D1"] == "duplicate_organization"
    assert reasons["L1"] == "lab_supplier_directory_or_institution"
    assert reasons["O1"] == "no_service_overlap"
    assert reasons["N1"] == "non_dental_business"
    assert reasons["Z1"] == "closed"
    assert reasons["F1"] == "outside_radius"
    assert reasons["R1"] == "rating_below_4"
    # same-service practices (relevance 2) outrank the pediatric overlap (1);
    # 5.0 with 2 reviews ranks below 4.8 with 300 / 4.5 with 120 (Bayesian prior)
    assert [c["place_id"] for c in ranked] == ["C1", "C2", "Y1", "C3"]
    assert [c["name"] for c in ranked[:2]] == ["Bright Smiles Dental", "Bonita Dental Group"]
    assert ranked[0]["distance_mi"] < 1.1


def test_secondary_lab_category_does_not_exclude_practice():
    c = place("C9", "Smile Studio", "https://smilestudio.com", rating=4.9,
              cats=["Dentist", "Dental laboratory", "Dental radiology"])
    ranked, log = E.evaluate_competitors(PROSPECT, [c], 3)
    assert [r["place_id"] for r in ranked] == ["C9"]


def test_competitor_must_beat_prospect_rating():
    hi = dict(PROSPECT, totalScore=3.9)
    ranked, log = E.evaluate_competitors(hi, [place("C", "Ok Dental", "https://ok.com", rating=3.9)], 3)
    assert not ranked


def test_radius_expansion_and_insufficient_competitors():
    near = competitors_3mi()[:1]
    mid = [place("C5", "Mid Dental", "https://mid.com", rating=4.4, lat=LAT + 4 * MI)]
    prov = FakeProvider(search=[PROSPECT], detail=dict(PROSPECT, reviews=[]), nearby={3: near, 5: mid, 10: []})
    a = E.process_row(1, {"domain": "chulavistafamilydentist.net", "city": "Chula Vista", "state": "CA",
                          "zip": "91911"}, prov, site_lookup=site)
    assert [c for c in prov.calls if c[0] == "nearby"] == [("nearby", 3), ("nearby", 5), ("nearby", 10)]
    assert len(a["competitors"]) == 2 and "insufficient_competitors" in a["flags"]

    prov = FakeProvider(search=[PROSPECT], detail=dict(PROSPECT, reviews=[]), nearby={3: competitors_3mi()})
    a = E.process_row(1, {"domain": "chulavistafamilydentist.net", "city": "Chula Vista", "state": "CA",
                          "zip": "91911"}, prov, site_lookup=site)
    assert [c for c in prov.calls if c[0] == "nearby"] == [("nearby", 3)]  # no expansion needed
    assert len(a["competitors"]) == 3


def test_competitor_name_cleaning_from_pilot_titles():
    cases = {
        "Dr. Nick Addario | Smile Expert": "Smile Expert",
        "Dr. Robert Peracchia, DDS. Central Park West Pediatric Dentistry": "Central Park West Pediatric Dentistry",
        "MediDental Care - Astoria, Queens": "MediDental Care",
        "Lopez Dental CenterInc": "Lopez Dental Center",
        "Central Park West Dental Studio\U0001F9B7": "Central Park West Dental Studio",
        "Garcia F Carlos DDS | Dentist in San Ysidro": "Garcia F Carlos DDS",
        "Woodside Dental | Chula Vista Family Dentist": "Woodside Dental",
        "Bloomfield Dental - Dana M. Monahan DDS, LLC": "Bloomfield Dental",
        "Trey Kaliher, DDS": "Trey Kaliher, DDS",
    }
    for raw, want in cases.items():
        assert E.clean_name(raw, "Astoria") == want, (raw, E.clean_name(raw, "Astoria"))


def test_specialist_named_dentist_category_is_not_general():
    assert E.families({"title": "LoneStar Oral & Maxillofacial Surgery", "categoryName": "Dentist"}) == {"oral_surgery"}
    assert E.families({"title": "Coastal Family Dentistry & Orthodontics", "categoryName": "Dentist"}) == {"general"}


# ------------------------------------------------------------ cost optimizations
ROW = {"domain": "chulavistafamilydentist.net", "city": "Chula Vista", "state": "CA", "zip": "91911"}


def many_negatives(n, rating_only_every=0):
    return [review(f"n{i:02d}", 1 if i % 2 else 2, f"2026-{12 - i // 28:02d}-{28 - i % 28:02d}T00:00:00Z",
                   text="" if rating_only_every and i % rating_only_every == 0 else
                   "The wait was very long and nobody apologized") for i in range(n)]


def test_serpdata_stops_after_first_page_when_enough():
    detail = dict(PROSPECT, reviews=many_negatives(25) + [review("p1", 5, "2026-12-30T00:00:00Z")])
    prov = FakeProvider(search=[PROSPECT], detail=detail, nearby={3: competitors_3mi()})
    a = E.process_row(1, ROW, prov, site_lookup=site)
    serp = [c for c in prov.calls if c[0] == "serp"]
    assert serp == [("serp", "P1", 10, None)]                   # 10 reviews billed, nothing else
    assert a["reviews_window_complete"] is True and a["reviews_source"].startswith("serpdata")
    dates = [r["published_at"] for r in a["review_candidates"]]
    assert dates == sorted(dates, reverse=True) and all(r["stars"] in (1, 2) for r in a["review_candidates"])


def test_serpdata_pages_with_continue_token_without_rebilling():
    detail = dict(PROSPECT, reviews=many_negatives(30, rating_only_every=2))   # half are rating-only
    prov = FakeProvider(search=[PROSPECT], detail=detail, nearby={3: competitors_3mi()})
    a = E.process_row(1, ROW, prov, site_lookup=site)
    serp = [c for c in prov.calls if c[0] == "serp"]
    assert serp == [("serp", "P1", 10, None), ("serp", "P1", 30, "10")]   # resumes after review 10
    assert len({r["review_id"] for r in a["review_candidates"]}) == len(a["review_candidates"])
    assert a["rating_only_negatives"] == 15 and a["reviews_window_complete"] is True


def test_no_review_call_when_listing_has_no_negatives():
    p = dict(PROSPECT, reviewsDistribution={"oneStar": 0, "twoStar": 0, "threeStar": 1, "fourStar": 2, "fiveStar": 37})
    prov = FakeProvider(search=[p], detail=p, nearby={3: competitors_3mi()})
    a = E.process_row(1, ROW, prov, site_lookup=site)
    assert not [c for c in prov.calls if c[0] in ("serp", "reviews")]
    assert a["reviews_source"] == "none_on_listing" and a["reviews_window_complete"] is True


def test_compass_fallback_sized_from_distribution():
    p = dict(PROSPECT, reviewsCount=200, reviewsDistribution={"oneStar": 30, "twoStar": 10})
    detail = dict(p, reviews=many_negatives(40) + [review(f"p{i}", 5, "2025-01-01T00:00:00Z") for i in range(160)])
    prov = FakeProvider(search=[p], detail=detail, nearby={3: competitors_3mi()},
                        serp_fail=E.ProviderError("HTTP 503 after retries"))
    old = E.os.environ.get("ENRICH_COMPASS_REVIEW_FALLBACK")
    E.os.environ["ENRICH_COMPASS_REVIEW_FALLBACK"] = "on"
    try:
        a = E.process_row(1, ROW, prov, site_lookup=site)
    finally:
        if old is None:
            E.os.environ.pop("ENRICH_COMPASS_REVIEW_FALLBACK", None)
        else:
            E.os.environ["ENRICH_COMPASS_REVIEW_FALLBACK"] = old
    # need ~ 6 * 200/40 * 1.3 = 39 newest reviews -> first step 60, then stop (enough negatives)
    assert [c for c in prov.calls if c[0] == "reviews"] == [("reviews", "P1", 60)]
    assert any(f.startswith("serpdata_failed") for f in a["flags"]) and a["reviews_source"].startswith("compass(")


def test_review_source_switch_forces_compass():
    p = dict(PROSPECT, reviewsCount=12)
    prov = FakeProvider(search=[p], detail=dict(p, reviews=many_negatives(12)), nearby={3: competitors_3mi()})
    E.os.environ["ENRICH_REVIEW_SOURCE"] = "compass"
    try:
        a = E.process_row(1, ROW, prov, site_lookup=site)
    finally:
        del E.os.environ["ENRICH_REVIEW_SOURCE"]
    assert not [c for c in prov.calls if c[0] == "serp"] and [c for c in prov.calls if c[0] == "reviews"]
    assert len(a["review_candidates"]) == 10


def test_compass_fallback_can_be_disabled():
    prov = FakeProvider(search=[PROSPECT], detail=dict(PROSPECT, reviews=many_negatives(8)),
                        nearby={3: competitors_3mi()}, serp_fail=E.ProviderError("HTTP 503 after retries"))
    E.os.environ["ENRICH_COMPASS_REVIEW_FALLBACK"] = "off"
    try:
        a = E.process_row(1, ROW, prov, site_lookup=site)
    finally:
        del E.os.environ["ENRICH_COMPASS_REVIEW_FALLBACK"]
    assert a["status"] == "provider_error" and not [c for c in prov.calls if c[0] == "reviews"]


def test_cached_pilot_reviews_are_reused_not_rebought():
    revs = many_negatives(8)
    cached = {"input": {"placeIds": ["P1"], "maxReviews": 22}, "items": [dict(PROSPECT, reviews=revs)]}
    prov = FakeProvider(search=[dict(PROSPECT, reviewsCount=8)], detail=None, nearby={3: competitors_3mi()},
                        cached_reviews=cached)
    a = E.process_row(1, ROW, prov, site_lookup=site)
    assert not [c for c in prov.calls if c[0] in ("serp", "reviews")]
    assert a["reviews_source"].startswith("compass_cache") and len(a["review_candidates"]) == 8


def test_cached_nearby_search_reused_for_close_prospect():
    entry = {"items": competitors_3mi()}
    prov = FakeProvider(search=[PROSPECT], detail=dict(PROSPECT, reviews=[]),
                        cached_nearby=[(0.4, 3.0, entry)])
    a = E.process_row(1, ROW, prov, site_lookup=site)
    assert not [c for c in prov.calls if c[0] == "nearby"] and len(a["competitors"]) == 3
    assert a["competitor_search"][0]["source"] == "reused_cache"
    # reuse pool too small -> a paid search is still made, and the pools are merged
    prov = FakeProvider(search=[PROSPECT], detail=dict(PROSPECT, reviews=[]),
                        cached_nearby=[(0.4, 3.0, {"items": competitors_3mi()[:1]})],
                        nearby={3: competitors_3mi()[1:]})
    a = E.process_row(1, ROW, prov, site_lookup=site)
    assert [c for c in prov.calls if c[0] == "nearby"] == [("nearby", 3)] and len(a["competitors"]) == 3


def test_skip_competitors_for_ineligible_rating():
    p = dict(PROSPECT, totalScore=4.6)
    prov = FakeProvider(search=[p], detail=dict(p, reviews=[]), nearby={3: competitors_3mi()})
    a = E.process_row(1, ROW, prov, site_lookup=site, skip_competitors_at=4.0)
    assert not [c for c in prov.calls if c[0] == "nearby"]
    assert "rating_not_below_4" in a["flags"] and "competitors_skipped_rating_at_or_above_4" in a["flags"]
    assert "insufficient_competitors" not in a["flags"]


def test_provider_cache_index_and_actor_keys():
    with tempfile.TemporaryDirectory() as tmp:
        p = E.ApifyProvider("t", tmp, 1.0, session=FakeSession([]))
        k1 = p._cache_file({"x": 1})
        k2 = p._cache_file({"x": 1}, E.REVIEW_ACTOR)
        assert k1 != k2                                        # serpdata never collides with compass
        near = {"searchStringsArray": ["dentist"], "maxCrawledPlacesPerSearch": 20,
                "customGeolocation": {"type": "Point", "coordinates": [LNG, LAT], "radiusKm": 4.83}}
        far = dict(near, customGeolocation={"type": "Point", "coordinates": [LNG, LAT + 3 * MI], "radiusKm": 4.83})
        for inp in (near, far, {"placeIds": ["P1"], "maxReviews": 22}):
            p._cache_file(inp).write_text(json.dumps({"retrieved_at": "x", "retrieved_epoch": E.time.time(),
                                                      "actor": E.ACTOR, "input": inp, "items": []}))
        hits = p.cached_nearby(LAT + 0.5 * MI, LNG, 1.0)
        assert len(hits) == 1 and abs(hits[0][0] - 0.5) < 0.05 and abs(hits[0][1] - 3.0) < 0.01
        assert p.cached_place_reviews("P1")["input"]["maxReviews"] == 22
        assert p.cached_place_reviews("P2") is None
        assert abs(p.estimate_reviews(10) - 10 * 0.00001) < 1e-12   # fallback price table (offline)
        old = {"searchStringsArray": ["Old Name Austin TX 78701", "a.com Austin TX 78701"],
               "maxCrawledPlacesPerSearch": E.RESOLVE_PLACES, "language": "en", "maxReviews": 0,
               "maxImages": 0, "skipClosedPlaces": False}
        p._cache_file(old).write_text(json.dumps({"retrieved_at": "t0", "retrieved_epoch": E.time.time(),
                                                  "actor": E.ACTOR, "input": old, "items": [PROSPECT]}))
        p._index = None
        items, ts = p.search(["New Name Austin TX 78701", "a.com Austin TX 78701"], E.RESOLVE_PLACES,
                             reuse_query="a.com Austin TX 78701")
        assert items == [PROSPECT] and ts == "t0" and p.runs == 0     # reused, nothing paid


# ------------------------------------------------------------ provider robustness
class Resp:
    def __init__(self, code, body=None, headers=None):
        self.status_code, self._body, self.headers = code, body or {}, headers or {}
        self.text = json.dumps(self._body)

    def json(self):
        return self._body


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.seen = []

    def request(self, method, url, headers=None, timeout=None, **kw):
        self.seen.append((method, url, dict(headers or {}), kw))
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    def get(self, url, timeout=None):
        raise E.requests.ConnectionError("offline")       # price lookup -> fallback table


def provider(tmp, responses, token="secret-token-123", budget=1.0):
    p = E.ApifyProvider(token, tmp, budget, session=FakeSession(responses))
    p.sleep = lambda s: None                                 # no real waiting in tests
    return p


def test_timeout_and_rate_limit_retried():
    with tempfile.TemporaryDirectory() as tmp:
        run = {"data": {"id": "run1", "status": "SUCCEEDED", "defaultDatasetId": "ds1",
                        "chargedEventCounts": {"place-scraped": 2, "apify-actor-start": 1}}}
        p = provider(tmp, [Resp(429, headers={"Retry-After": "1"}), Resp(201, run),
                           E.requests.Timeout("t"), E.requests.exceptions.ChunkedEncodingError("cut"),
                           Resp(200, [PROSPECT, PROSPECT]), Resp(200, run)])
        items, _ = p.search(["x"], 5)
        assert len(items) == 2 and p.runs == 1
        assert abs(p.spent - (2 * 0.004 + 0.00005)) < 1e-9
        hdrs = p.http.seen[-1][2]
        assert hdrs["Authorization"] == "Bearer secret-token-123"
        assert all("secret-token-123" not in url for _, url, _, _ in p.http.seen)   # never in URLs
        # second identical call is served from cache: no HTTP
        n = len(p.http.seen)
        p.search(["x"], 5)
        assert len(p.http.seen) == n and p.cache_hits == 1


def test_persistent_failure_is_bounded_and_row_isolated():
    with tempfile.TemporaryDirectory() as tmp:
        p = provider(tmp, [Resp(503)] * (E.MAX_RETRIES + 1))
        try:
            p.search(["x"], 5)
            raise AssertionError("expected ProviderError")
        except E.ProviderError as e:
            assert "503" in str(e) and "secret" not in str(e)
    a = E.process_row(1, {"domain": "a.com", "city": "X", "state": "CA", "zip": "90001"},
                      FakeProvider(fail=E.ProviderError("HTTP 503 after retries")), site_lookup=site)
    assert a["status"] == "provider_error"


def test_missing_credentials_and_budget():
    with tempfile.TemporaryDirectory() as tmp:
        p = E.ApifyProvider("", tmp, 1.0, session=FakeSession([]))
        try:
            p.search(["x"], 5)
            raise AssertionError("expected ProviderError")
        except E.ProviderError as e:
            assert "APIFY_TOKEN" in str(e)
        p = provider(tmp, [], budget=0.001)
        try:
            p.search(["y"], 5)
            raise AssertionError("expected BudgetExceeded")
        except E.BudgetExceeded:
            pass
        assert p.http.seen == []                                   # nothing was sent


# ------------------------------------------------------------ end-to-end schema
def test_output_schema_and_row_order():
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        inp, out = tmp / "in.csv", tmp / "out.csv"
        with open(inp, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["domain", "city", "state", "zip"])
            w.writerow(["https://www.chulavistafamilydentist.net", "Chula Vista", "CA", "01911"])
            w.writerow(["bad domain", "Austin", "TX", ""])
            w.writerow(["nolisting.com", "Austin", "TX", "78701"])
        detail = dict(PROSPECT, postalCode="01911", reviewsCount=4, reviews=[
            review("r1", 1, "2026-11-01T00:00:00Z", name="Sarah Miller"),
            review("r2", 2, "2026-10-01T00:00:00Z", name="James Reed"),
            review("r3", 1, "2026-09-01T00:00:00Z", name="Ana"),
            review("r4", 5, "2026-12-01T00:00:00Z")])
        fake = FakeProvider(search=[dict(PROSPECT, postalCode="01911")], detail=detail,
                            nearby={3: competitors_3mi()})
        orig_provider, orig_site = E.ApifyProvider, E.fetch_site_identity
        E.ApifyProvider = lambda *a, **k: _Wrap(fake)
        E.fetch_site_identity = site
        try:
            code = E.main([str(inp), str(out), "--workers", "2"])
            assert code == 3                                         # summaries needed
            todo = [json.loads(l) for l in (tmp / "out_work" / "summaries_todo.jsonl").read_text().splitlines()]
            assert [t["review_id"] for t in todo] == ["r1", "r2", "r3"]
            with open(tmp / "out_work" / "summaries.jsonl", "w") as f:
                for t, s in zip(todo, ["reported excessive appointment waiting",
                                       "reported unexpected treatment charges",
                                       "felt rushed during cleaning visit"]):
                    f.write(json.dumps({"review_id": t["review_id"], "text_hash": t["text_hash"],
                                        "summary": s}) + "\n")
            calls_before = len(fake.calls)
            assert E.main([str(inp), str(out), "--finalize-only"]) == 0
            assert len(fake.calls) == calls_before
        finally:
            E.ApifyProvider = orig_provider
            E.fetch_site_identity = orig_site
        with open(out, newline="") as f:
            rows = list(csv.DictReader(f))
            assert list(rows[0].keys()) == E.OUTPUT_COLUMNS
        assert [r["domain"] for r in rows] == ["https://www.chulavistafamilydentist.net", "bad domain", "nolisting.com"]
        assert rows[0]["zip"] == "01911" and rows[1]["zip"] == ""           # input values preserved
        assert rows[0]["bad_reviews"].split("\n") == [
            "- Sarah M. - reported excessive appointment waiting",
            "- James R. - reported unexpected treatment charges",
            "- Ana - felt rushed during cleaning visit"]
        assert [rows[0][f"competitor_{i}"] for i in (1, 2, 3)] == [
            "Bright Smiles Dental", "Bonita Dental Group", "Sunrise Pediatric Dentistry"]
        assert rows[1]["bad_reviews"] == "" and rows[1]["competitor_1"] == ""
        with open(tmp / "out_audit.csv", newline="") as f:
            audit = list(csv.DictReader(f))
        assert [a["status"] for a in audit] == ["processed", "invalid_domain", "listing_not_found"]
        assert audit[0]["competitor_place_ids"] == "C1 | C2 | C3" and audit[0]["review_ids"] == "r1 | r2 | r3"


def test_input_schema_validation():
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "bad.csv"
        p.write_text("domain,city,state\nx.com,A,CA\n")
        try:
            E.read_input(p)
            raise AssertionError("expected schema error")
        except SystemExit as e:
            assert "zip" in str(e)


class _Wrap:
    """Gives FakeProvider the attributes main() reads."""

    def __init__(self, fake):
        self.fake, self.runs, self.cache_hits, self.events, self.spent, self.tier = fake, 0, 0, {}, 0.0, "FREE"

    def __getattr__(self, name):
        return getattr(self.fake, name)


def test_market_index_zip_boundary_and_latest_observation():
    idx = E.MarketIndex()
    old = place("C1", "Bright Dental", "bright.com", rating=4.2, zip5="91911")
    new = dict(old, totalScore=4.9, postalCode="91910", reviews=[{"text": "not market data"}])
    idx.add([old], 1, "listing")
    idx.add([new, place("C2", "Near Dental", "near.com", rating=4.8, zip5="91911", lat=LAT+MI),
             place("C3", "Far Dental", "far.com", rating=5, lat=LAT+12*MI)], 2, "nearby")
    idx.add([old], 1, "old")
    result = idx.nearby(LAT, LNG, 3, "CA", "91911")
    assert {p["placeId"] for p in result} == {"C1", "C2"}
    assert idx.places["C1"]["totalScore"] == 4.9
    assert "reviews" not in idx.places["C1"]
    assert "C1" not in idx.zip_ids[("CA", "91911")]


def test_market_reuses_places_across_search_centers():
    with tempfile.TemporaryDirectory() as tmp:
        p = E.ApifyProvider("", tmp, 0, session=FakeSession([]))
        inp = {"searchStringsArray": ["dentist"], "customGeolocation": {"type": "Point", "coordinates": [LNG, LAT+2*MI], "radiusKm": 4.83}}
        p._cache_file(inp).write_text(json.dumps({"actor": E.ACTOR, "input": inp, "items": competitors_3mi(), "retrieved_epoch": E.time.time(), "retrieved_at": "now"}))
        a = {"flags": [], "competitor_search": [], "competitor_exclusions": {}}
        result = E.find_competitors(p, PROSPECT, (LAT, LNG), a)
        assert len(result) == 3 and p.runs == 0
        assert a["competitor_search"][0]["source"] == "shared_market_index"


def test_specialty_categories_and_name_cleanup():
    assert E.families({"title": "West LA Endodontics", "categoryName": "Endodontist", "categories": ["Dentist", "Emergency dental service"]}) == {"endodontics"}
    assert E.families({"title": "Dopazo Orthodontics", "categoryName": "Orthodontist", "categories": ["Dentist", "Cosmetic dentist"]}) == {"orthodontics"}
    assert E.clean_name("Maria S. Sales DDS - Owner of Gentle Dental Care and Smiles PC") == "Gentle Dental Care and Smiles"
    assert E.clean_name("Smile Art Dental in Sacramento CA", "Sacramento") == "Smile Art Dental"


def test_uncertain_paid_start_does_not_retry_or_reuse_budget():
    with tempfile.TemporaryDirectory() as tmp:
        p = provider(tmp, [E.requests.Timeout("unknown outcome")], budget=2)
        try:
            p.search(["x"], 5)
            raise AssertionError("expected uncertain provider failure")
        except E.ProviderError:
            pass
        assert len(p.http.seen) == 1 and p.uncertain_spend == 0.5
        try:
            p.search(["y"], 5)
            raise AssertionError("expected budget stop")
        except E.BudgetExceeded:
            pass
        assert len(p.http.seen) == 1


def test_provider_cap_not_just_estimate_is_reserved():
    with tempfile.TemporaryDirectory() as tmp:
        p = provider(tmp, [], budget=0.49)
        try:
            p.search(["x"], 5)
            raise AssertionError("expected budget stop")
        except E.BudgetExceeded:
            pass
        assert p.http.seen == []


def test_review_response_for_other_listing_is_not_accepted():
    class WrongPlace(FakeProvider):
        def negative_reviews(self, pid, size, token=None):
            return [{"placeId": "WRONG", "reviews": [{"reviewId": "x", "rating": 1, "text": "wrong practice review"}]}], "now"
    old = E.os.environ.get("ENRICH_COMPASS_REVIEW_FALLBACK")
    E.os.environ["ENRICH_COMPASS_REVIEW_FALLBACK"] = "off"
    try:
        p = WrongPlace(search=[PROSPECT], detail=dict(PROSPECT, reviews=[]))
        a = E.process_row(1, ROW, p, site_lookup=site)
        assert a["status"] == "provider_error" and not a.get("review_candidates")
    finally:
        if old is None:
            E.os.environ.pop("ENRICH_COMPASS_REVIEW_FALLBACK", None)
        else:
            E.os.environ["ENRICH_COMPASS_REVIEW_FALLBACK"] = old


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            try:
                fn()
                print("ok  ", name)
            except Exception as e:  # noqa: BLE001
                failed += 1
                print("FAIL", name, type(e).__name__, e)
    sys.exit(1 if failed else 0)

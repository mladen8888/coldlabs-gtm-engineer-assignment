"""Offline market consolidation and competitor matching for this project.

One table contains both rating bands. It is a dated snapshot of Google Maps
business observations already retrieved in Part 5, not a fresh scrape/census.
No API calls. The reusable command uses the same MarketIndex/ranking rules,
without requiring any of these project-specific files.

  python scripts/rebuild_market.py --export-cache   # build table + local replay
  python scripts/rebuild_market.py                  # replay from the saved table
"""
import argparse
import csv
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import enrich_dental_leads as E
from build_final_leads import blockers_for, FINAL_COLUMNS

ROOT = Path(__file__).resolve().parent.parent
P = ROOT / 'data/processed'
M = ROOT / 'data/manual'
D = ROOT / 'deliverables'
MARKET = D / 'market_database.csv'
MARKET_COLUMNS = ['place_id', 'raw_name', 'company_name', 'domain', 'website_host', 'city', 'state', 'zip',
                  'address', 'latitude', 'longitude', 'google_rating', 'review_count',
                  'category', 'categories_json', 'permanently_closed', 'temporarily_closed',
                  'google_url', 'observed_at', 'observation_sources', 'rating_band',
                  'matched_candidate_domain', 'prospect_source']
MATCH_COLUMNS = ['prospect_domain', 'prospect_place_id', 'prospect_zip', 'prospect_rating',
                 'rank', 'competitor_place_id', 'competitor_name', 'competitor_domain',
                 'competitor_zip', 'same_zip', 'competitor_rating', 'competitor_review_count',
                 'distance_mi', 'radius_mi', 'service_relevance', 'reputation_score',
                 'competitor_google_url', 'competitor_observed_at']


def read(path):
    with Path(path).open(encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))


def write(path, rows, fields):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', encoding='utf-8', newline='') as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction='ignore')
        w.writeheader()
        w.writerows(rows)


def export_market(cache_dir, audit, leads, path=MARKET):
    idx = E.MarketIndex()
    for file in sorted(Path(cache_dir).glob('*.json')):
        data = json.loads(file.read_text())
        if data.get('actor', E.ACTOR) != E.ACTOR:
            continue
        inp = data.get('input', {})
        source = ('nearby_search' if inp.get('customGeolocation') else
                  'review_listing' if inp.get('placeIds') else 'listing_search')
        idx.add(data.get('items', []), float(data['retrieved_epoch']), source)
    candidate_by_id = {a['place_id']: a['input_domain'] for a in audit if a['place_id']}
    sources = {r['domain']: r['source'] for r in leads}
    rows = []
    for pid, p in sorted(idx.places.items()):
        lat, lng = E.place_lat_lng(p)
        rating = E.as_float(p.get('totalScore'))
        domain = candidate_by_id.get(pid, '')
        rows.append(dict(place_id=pid, raw_name=p.get('title') or '',
                         company_name=E.clean_name(p.get('title'), p.get('city')),
                         domain=E.place_domain(p), website_host=E.get_host(p.get('website') or ''), city=p.get('city') or '',
                         state=E.norm_state(p.get('state')), zip=E.clean_zip(p.get('postalCode')),
                         address=p.get('address') or '', latitude=lat, longitude=lng,
                         google_rating='' if rating is None else rating,
                         review_count=p.get('reviewsCount') or 0,
                         category=p.get('categoryName') or '',
                         categories_json=json.dumps(p.get('categories') or [], ensure_ascii=False),
                         permanently_closed=bool(p.get('permanentlyClosed')),
                         temporarily_closed=bool(p.get('temporarilyClosed')),
                         google_url=p.get('url') or '',
                         observed_at=datetime.fromtimestamp(idx.observed[pid], timezone.utc).isoformat(),
                         observation_sources=';'.join(sorted(idx.sources[pid])),
                         rating_band='unknown' if rating is None else 'below_4' if rating < 4 else '4_or_above',
                         matched_candidate_domain=domain, prospect_source=sources.get(domain, '')))
    write(path, rows, MARKET_COLUMNS)
    return rows


def load_market(path):
    rows = read(path)
    idx = E.MarketIndex()
    by_id = {}
    for r in rows:
        pid = r['place_id']
        if not pid or pid in by_id:
            raise ValueError(f'Duplicate or missing Place ID in market: {pid}')
        by_id[pid] = r
        idx.add([dict(placeId=pid, title=r['raw_name'], website=r['website_host'], city=r['city'],
                      state=r['state'], postalCode=r['zip'], address=r['address'],
                      location={'lat': float(r['latitude']), 'lng': float(r['longitude'])},
                      totalScore=E.as_float(r['google_rating']), reviewsCount=int(r['review_count']),
                      categoryName=r['category'], categories=json.loads(r['categories_json']),
                      permanentlyClosed=r['permanently_closed'].lower() == 'true',
                      temporarilyClosed=r['temporarily_closed'].lower() == 'true', url=r['google_url'])],
                datetime.fromisoformat(r['observed_at']).timestamp(), r['observation_sources'])
    return rows, idx, by_id




def replay(market_path=MARKET, output_dir=D):
    rows, index, market_by_id = load_market(market_path)
    leads = read(P / 'cleaned_enriched_leads.csv')
    original = read(P / 'part5_output.csv')
    audit = read(P / 'part5_audit.csv')
    previous = read(P / 'final_leads.csv')
    by_domain = {r['domain']: r for r in leads}
    assert len(by_domain) == len(leads) == len(original) == len(audit)
    assert [r['domain'] for r in leads] == [r['domain'] for r in original] == [r['input_domain'] for r in audit]
    flag_decisions = {}
    for d in read(M / 'part5_flag_resolutions.csv'):
        flag_decisions.setdefault(d['domain'], []).append(d)

    final, incomplete, matches, decisions = [], [], [], []
    ranked_count = 0
    # Select the prospect set directly from the common dated market table.
    # Low-rated competitor observations without Part 2 qualification are not leads.
    market_prospects = {r['matched_candidate_domain']: r for r in rows
                        if r['matched_candidate_domain'] and r['rating_band'] == 'below_4'}
    for lead, out, evidence in zip(leads, original, audit):
        row, out, evidence = dict(lead), dict(out), dict(evidence)
        domain = lead['domain']
        if evidence.get('current_rating'):
            row['google_rating'] = f"{float(evidence['current_rating']):.1f}"
        market_row = market_prospects.get(domain)
        reason = []
        ranked, radius, pool_size = [], None, 0
        if market_row and evidence['status'] == 'processed':
            pid = evidence['place_id']
            # Do not silently change prospect identity/rating or transfer reviews
            # between locations. Conflicting snapshots remain unverified.
            if market_row['place_id'] != pid or float(market_row['google_rating']) != float(evidence['current_rating']):
                reason.append('market_listing_or_rating_conflict')
            elif market_row['permanently_closed'].lower() == 'true' or market_row['temporarily_closed'].lower() == 'true':
                reason.append('market_listing_closed')
            else:
                p = index.places[pid]
                # When the public website was redirected, the campaign domain
                # is another confirmed alias for the prospect, not a competitor.
                aliases = {lead['domain'], E.place_domain(p)} - {''}
                local_pool = [c for c in index.nearby(*E.place_lat_lng(p), E.RADII_MILES[-1], p.get('state'), p.get('postalCode'))
                              if c.get('placeId') == pid or E.place_domain(c) not in aliases]
                pool_size = len(local_pool)
                ranked, _, radius = E.rank_local_pool(p, local_pool)
                ranked = ranked[:3]
                ranked_count += 1
        elif evidence['status'] == 'processed' and float(evidence.get('current_rating') or 5) < 4:
            reason.append('market_snapshot_missing_prospect')
        # A competitor match from the unified table replaces the old per-search
        # picks; historical data remains untouched under data/processed.
        for i in range(3):
            out[f'competitor_{i+1}'] = ranked[i]['name'] if i < len(ranked) else ''
        row.update({k: out[k] for k in ['bad_reviews','competitor_1','competitor_2','competitor_3']})
        reason += blockers_for(lead, out, evidence, flag_decisions)
        if reason:
            # Skipped high ratings are not competitor-search failures.
            if any(r.startswith('current_rating_') and r.endswith('_not_below_4') for r in reason):
                reason = [r for r in reason if not r.startswith('only_0_eligible_competitors')]
            incomplete.append(dict(row, part5_status=evidence['status'], place_id=evidence['place_id'],
                                   blocking_reasons='; '.join(dict.fromkeys(reason))))
        else:
            final.append(row)
        for n, c in enumerate(ranked, 1):
            mr = market_by_id[c['place_id']]
            matches.append(dict(prospect_domain=domain, prospect_place_id=evidence['place_id'],
                                prospect_zip=market_row['zip'], prospect_rating=market_row['google_rating'],
                                rank=n, competitor_place_id=c['place_id'], competitor_name=c['name'],
                                competitor_domain=c['domain'], competitor_zip=mr['zip'],
                                same_zip=bool(market_row['zip'] and market_row['zip'] == mr['zip'] and market_row['state'] == mr['state']),
                                competitor_rating=c['rating'], competitor_review_count=c['reviews'],
                                distance_mi=c['distance_mi'], radius_mi=radius, service_relevance=c['relevance'],
                                reputation_score=c['reputation'], competitor_google_url=c['url'],
                                competitor_observed_at=mr['observed_at']))
        decisions.append(dict(domain=domain, place_id=evidence['place_id'], rating=row['google_rating'],
                              market_selected=bool(market_row), local_pool_size=pool_size,
                              competitors_selected=len(ranked), radius_mi=radius or '',
                              campaign_status='incomplete' if reason else 'complete',
                              blocking_reasons='; '.join(dict.fromkeys(reason))))
    previous_by_domain = {r['domain']: r for r in previous}
    final_by_domain = {r['domain']: r for r in final}
    assert len(final) + len(incomplete) == len(leads)
    assert len(final_by_domain) == len(final)
    assert all(float(r['google_rating']) < 4 and all(r[f'competitor_{i}'] for i in (1,2,3)) for r in final)
    assert all(3 <= len(r['bad_reviews'].splitlines()) <= 5 for r in final)
    for r in final:
        assert all(E.validate_summary(line.rsplit(' - ',1)[-1])[0] for line in r['bad_reviews'].splitlines())
    for r in final:
        cs = [c for c in matches if c['prospect_domain'] == r['domain']]
        assert len(cs) == 3 and len({c['competitor_place_id'] for c in cs}) == 3
        assert all(float(c['competitor_rating']) >= 4 and float(c['distance_mi']) <= float(c['radius_mi']) <= 10 for c in cs)
    report = {
        'snapshot_kind': 'post-collection consolidation of existing Part 5 Google Maps observations',
        'market_unique_place_ids': len(rows),
        'rating_bands': dict(Counter(r['rating_band'] for r in rows)),
        'observations_from': min(r['observed_at'] for r in rows),
        'observations_to': max(r['observed_at'] for r in rows),
        'candidate_companies': len(leads), 'matched_low_rating_candidates': len(market_prospects),
        'locally_ranked_candidates': ranked_count,
        'historical_complete_leads': len(previous), 'optimized_complete_leads': len(final),
        'incomplete_leads': len(incomplete),
        'newly_complete_domains': sorted(set(final_by_domain) - set(previous_by_domain)),
        'no_longer_complete_domains': sorted(set(previous_by_domain) - set(final_by_domain)),
        'complete_leads_with_changed_competitor_picks': sum(
            any(r[f'competitor_{i}'] != previous_by_domain[d][f'competitor_{i}'] for i in (1,2,3))
            for d,r in final_by_domain.items() if d in previous_by_domain),
        'complete_lead_competitor_pairs': sum(c['prospect_domain'] in final_by_domain for c in matches),
        'complete_lead_pairs_same_zip': sum(c['prospect_domain'] in final_by_domain and c['same_zip'] for c in matches),
        'complete_lead_pairs_other_zip': sum(c['prospect_domain'] in final_by_domain and not c['same_zip'] for c in matches),
        'paid_api_calls': 0, 'additional_cost_usd': 0,
        'limits': ['Part 5 source coverage is sampled, not a complete market census.',
                   'The snapshot is historical; the live command uses fresh or time-limited cached observations.',
                   'ZIP is a lookup/grouping field; actual distance controls eligibility across ZIP boundaries.',
                   'Qualification and review evidence are inherited from the verified campaign inputs.']}
    write(output_dir / 'final_leads.csv', final, FINAL_COLUMNS)
    write(output_dir / 'incomplete_leads.csv', incomplete, FINAL_COLUMNS + ['part5_status','place_id','blocking_reasons'])
    write(output_dir / 'competitor_matches.csv', matches, MATCH_COLUMNS)
    write(output_dir / 'market_decisions.csv', decisions, ['domain','place_id','rating','market_selected','local_pool_size','competitors_selected','radius_mi','campaign_status','blocking_reasons'])
    (output_dir / 'optimization_report.json').write_text(json.dumps(report, indent=2))
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--export-cache', action='store_true', help='rebuild dated market CSV from existing local cache')
    args = parser.parse_args()
    D.mkdir(parents=True, exist_ok=True)
    if args.export_cache:
        export_market(ROOT / 'data/cache/part5', read(P/'part5_audit.csv'), read(P/'cleaned_enriched_leads.csv'))
    print(json.dumps(replay(), indent=2))

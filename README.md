# Cold Labs GTM — Dental practice intelligence

**Submission:** 51 campaign-ready practices, each with 3–5 attributed complaint summaries and three relevant local competitors. See `deliverables/final_leads.csv`. The original production run yielded 52; a stricter specialty check removed one oral-surgery practice whose competing practices were not established. The final export, not the historical output, is the submission.

**Privacy in this public copy:** Google reviewer display names in all published data are replaced with consistent pseudonyms (`Reviewer 001` … `Reviewer 411`, the same reviewer getting the same pseudonym in every file), review URLs are removed from `data/processed/part5_audit.csv`, and review dates there are reduced to year and month (`YYYY-MM`). Google review IDs are replaced with synthetic IDs (`R0001` … `R0417`, one per review, in the same order as the pseudonyms and summaries, so each summary stays traceable within the audit). Ratings and the 4–5-word attributed summaries are kept, so the offline tests and `scripts/rebuild_market.py` reproduce the deliverables exactly. Raw review text is not published. Project costs are kept; Apify account balance and cumulative account usage are removed. Running the command on a new list writes real abbreviated reviewer names (for example `Sarah M.`), as specified.

## Run the reusable command on your own list

From the repository root, with Python 3.9+ and Claude Code installed:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Set `APIFY_TOKEN` in `.env` (never commit it). Use a CSV with headers `domain,city,state,zip` (ZIP may be blank). In Claude Code, run a campaign list like this:

```text
/enrich-dental-leads input.csv output.csv --skip-competitors-at-rating 4.0
```

`--skip-competitors-at-rating 4.0` is recommended for every campaign run. It is **off by default**: without it, a prospect whose current Google rating has risen to 4.0 or higher still gets a paid competitor search, even though it no longer qualifies as a low-rated lead. With it, such rows keep their review summaries, are flagged `rating_not_below_4` and `competitors_skipped_rating_at_or_above_4`, and skip the competitor search.

The command estimates cost before requesting approval, resolves the Google listing, retrieves filtered reviews, builds/reuses the shared local market, writes summaries in-session, and finalizes **without new network requests**. No original dataset, hardcoded prospect IDs, or additional API key is required. Output is the input columns in their original order plus `bad_reviews,competitor_1,competitor_2,competitor_3`; evidence is in `output_audit.csv`. Use `--max-cost-usd N` to supply an approved budget; `--refresh` to ignore older cache. Re-run the fetch after interruption using its cache; use `--finalize-only` after completing the summary file. Never refresh during finalization.

Practical notes:

- **Budget:** each paid actor run reserves at least $0.50 of the `--max-cost-usd` budget while it runs (Apify's minimum per-run charge cap), so choose a budget of at least the worst-case estimate plus $0.50. Actual charges are usually far lower. The free `--estimate` step prints expected and worst-case cost and your remaining Apify monthly credit.
- **Cache:** provider responses are cached in `data/cache/part5/` (or `ENRICH_CACHE_DIR` if set) and reused for 7 days. Leave `ENRICH_CACHE_DIR` unset, or point it at an empty folder, for a genuinely fresh run.
- **macOS:** the system Python 3.9 may print `NotOpenSSLWarning` (LibreSSL) from urllib3. It is harmless.

## Fresh-list test (repeatability evidence)

On 2026-12-01 the command was run end to end on three practices from the original sourcing data that had never been processed in Part 5 and had no cached provider data (`evidence/fresh_list_test/fresh_input.csv`). Budget cap $1.50; **actual cost $0.14 (0.1409 USD) across 7 paid actor runs**, 0 cache hits. Summaries were written in-session and finalized with no further network requests.

| Practice | Result |
|---|---|
| smoothsailingdentistry.com (Orlando, FL) | `listing_closed`: correct listing matched (two nearby practices rejected on website domain); Google marks it permanently closed, so the row is kept with blank fields |
| dormontdental.com (Pittsburgh, PA) | `processed`: rating 3.5, 5 complaint summaries (newest 5 of 7 negatives), 3 competitors |
| acaciafamilydental.com (Lisle, IL) | `processed`: rating now 4.7, so flagged `rating_not_below_4` and `insufficient_reviews` (2 written complaints, not padded); 3 competitors were bought because the test ran without `--skip-competitors-at-rating 4.0` |

Sanitized evidence is in `evidence/fresh_list_test/`: the input, the output and audit CSVs with reviewer names, review IDs, review URLs and review dates removed, and `run_summary.json` (statuses, flags, per-invocation cost). Raw review text, provider caches and account data are not included.

## Architecture and decisions

1. **Sourcing:** 670 low-rated Google Maps listings via Apify; 57,711 active dental-organization NPPES records across CA, TX, FL, NY, IL, PA (138,317 nationwide records under the selected taxonomy filters). NPPES provides entity/ownership indicators, not Google ratings. Two Python matching passes removed 1,072 records; the final qualification stage refined matching further.
2. **Qualification:** 670 Google-derived listings grouped into 528 companies; 99 qualified, 207 rejected, 222 unverified. The remaining 56,639 NPPES-only records were retained as an expansion pool, not declared qualified. No chains/DSOs, closed practices, missing legitimate websites, >3 locations, or non-patient-facing/institutional entities. Website evidence and dentist-led indicators support decisions; undisclosed ownership agreements and additional locations cannot be ruled out.
3. **Cleaning:** 64 names changed (49 website-backed brand resolutions), 99 root domains normalized, six LinkedIn pages verified across the candidate pool. Unsupported LinkedIn fields remain blank. Part 5 rechecked the actual practice listing; 36 no longer met the rating threshold, frequently because the initial scrape had selected a secondary listing.
4. **Reviews:** Apify SerpData actor retrieves 1–2-star reviews newest-first using continuation tokens; the Compass actor resolves listings and fills competitor coverage gaps. The original live comparison matched review IDs/order for all seven test practices. The lower-cost provider is the default; Compass review fallback is opt-in. Summaries use 4–5 words and attribution, exclude unnecessary sensitive detail, and are tied to review ID + text hash.
5. **Competitors:** the optimized implementation first gathers all resolved listing observations, builds a shared ZIP/spatial index, then fills coverage gaps. Latest observation per Place ID; use actual distances across ZIP boundaries (3/5/10 miles), service overlap, operational status, rating ≥4.0 and higher than the prospect, and distinct organizations. Rank by relevance, Bayesian reputation (rating weighted by review count), distance, then Place ID. Specialist-only practices are not substituted for general dental competitors. All rows are re-ranked against the completed shared market.

## Reproduce the submitted result without API calls

```bash
python scripts/rebuild_market.py
```

This reads the included dated `deliverables/market_database.csv` and historical qualification/review evidence; it actually filters the prospect set and re-matches competitors locally. It does not claim a live census or a different initial sourcing history. On the original local project only, `python scripts/rebuild_market.py --export-cache` regenerates the snapshot from the existing Part 5 cache (raw cache not included in the submission). The table has 945 unique Place IDs: 93 below 4.0, 840 at least 4.0, and 12 unknown. Of those, 61 are matched, low-rated campaign candidates. The local rematch changes competitor selections for 35 of the surviving 51 leads. 153 final competitor pairs: 36 in the same ZIP and 117 across ZIP boundaries. No new paid calls were made. The earlier live pilot/production cost $6.15 as recorded by the Apify account; production was about $0.05 per candidate versus $0.20 during the pilot. The refactor was tested offline, not billed or live-retested.

## Edge cases and costs

- Missing or ambiguous listing: keep input row, flag it, leave unsupported fields blank.
- Fewer than three written complaints: retain actual available summaries; never pad; flag incomplete retrieval where applicable.
- Fewer than three relevant competitors: use permitted radius expansion, return only verified candidates, leave remaining fields blank.
- API errors: bounded retries for reads and explicit rate-limit rejections; do not blindly retry uncertain paid actor starts. A possibly charged failed run reserves its full provider cap and stops further paid requests until reconciled. Reserve the actual actor charge ceiling (provider minimum $0.50), not just the expected cost. Keep all rows, including errors. Provider-side charges and account limits remain authoritative.
- Cache: seven-day default; local replay is a historical snapshot. Summary finalization is network-free and rejects changed inputs. Keep raw review and website caches local; confirm provider terms before redistribution.

## Deliverables and tests

- `deliverables/final_leads.csv`: 51 final leads; use this file for submission.
- `deliverables/market_database.csv`: unified dated business observation table (both rating ranges).
- `deliverables/competitor_matches.csv`: auditable local matches, ZIP relationship, actual distance, rank and source.
- `deliverables/market_decisions.csv`, `incomplete_leads.csv`, `optimization_report.json`: all 99 candidate outcomes and exclusions.
- `data/processed/`: the nine historical evidence/output files read by the offline tests and `scripts/rebuild_market.py`; not the final campaign submission. Other intermediate files are not published.
- `evidence/fresh_list_test/`: sanitized output of the fresh-list test described above.
- `.claude/commands/enrich-dental-leads.md` and `scripts/`: executable command and supporting code.
- `docs/assignment_writeup.md`, `docs/slack_updates.md`: write-up and communication drafts.

Run the offline tests (no token, network or cache needed) from the repository root with the virtual environment activated (`source .venv/bin/activate`):

```bash
python tests/test_qualification.py
python tests/test_enrichment.py
python tests/test_part5.py
python tests/test_market_replay.py
```

All source scripts remain in `scripts/` so the earlier decisions are auditable. The raw bulk NPPES file, original caches, virtual environment, Git history and actual credentials are intentionally omitted. The full sourcing and qualification rerun requires the original local exports and website evidence; the fresh-list command does not. Competitor coverage is sampled, not exhaustive, and Google categories are self-reported. No hidden DSO affiliation is asserted absent positive evidence. LinkedIn coverage is a lower bound, not proof that other pages do not exist.

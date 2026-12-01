---
description: Add recent 1–2★ Google review summaries and top-3 local competitors to a CSV of dental practices (domain, city, state, zip)
argument-hint: <input.csv> <output.csv> [--max-cost-usd N] [--skip-competitors-at-rating 4.0] [--refresh] [--limit N] [--audit path.csv]
allowed-tools: Bash(.venv/bin/python scripts/enrich_dental_leads.py:*), Bash(python3 scripts/enrich_dental_leads.py:*), Read, Write
---

# /enrich-dental-leads

Arguments: `$ARGUMENTS`
The first two arguments are the input and output CSV paths; any further flags are passed through
unchanged to `scripts/enrich_dental_leads.py`.

The input CSV needs exactly these columns: `domain, city, state, zip` (ZIP may be blank). The output has
`domain, city, state, zip, bad_reviews, competitor_1, competitor_2, competitor_3`, in the same row order
and with the original input values. Evidence goes to `<output stem>_audit.csv`.

Use `PY=.venv/bin/python` if that file exists, otherwise `PY=python3`. Run every step from the repository
root. Never print, echo or log the value of `APIFY_TOKEN`.

## Step 1 — preflight (free)

1. Check that a token is configured without showing it:
   `test -n "$APIFY_TOKEN" || grep -qE '^APIFY_TOKEN=.+' .env && echo token-present || echo token-missing`.
   If it is missing, stop and tell the user to put `APIFY_TOKEN=...` in `.env` (see `.env.example`).
2. Run `$PY scripts/enrich_dental_leads.py <input> <output> --estimate` (plus any `--limit` the user passed).
   This makes no paid requests. It validates the input schema and prints expected and worst-case USD,
   along with the remaining Apify monthly credit.
3. If the user did **not** pass `--max-cost-usd`, show them the estimate and ask for approval and a
   budget. Do not continue without approval. If they did pass it, treat that as the approved budget.
4. For campaign runs, recommend `--skip-competitors-at-rating 4.0` if the user did not pass it. It is off
   by default; with it, rows whose current rating is 4.0 or higher skip the paid competitor search and are
   flagged `rating_not_below_4`. Pass it in Step 2 only if the user agrees.

## Step 2 — fetch (paid, capped by the budget)

Run `$PY scripts/enrich_dental_leads.py <input> <output> --max-cost-usd <budget> [other flags]`.
Run it in the background if there are more than about 20 rows; it logs progress per row. Cached provider
data (up to 7 days old) is reused, so an interrupted run can simply be rerun and resumes for free. Pass
`--refresh` only when the user wants current data re-fetched.

- Exit code 0: done, go to Step 4.
- Exit code 3: complaint summaries are needed, go to Step 3.
- Any other exit code: report the error message (it never contains secrets) and stop.

## Step 3 — complaint summaries (you write them)

Read `<output stem>_work/summaries_todo.jsonl`. Each line has `review_id`, `text_hash`, `stars` and `text`.
Lines that also have `problem` were rejected last time. For every line, append one JSON line to
`<output stem>_work/summaries.jsonl`:

```json
{"review_id": "<same>", "text_hash": "<same>", "summary": "<4-5 words>"}
```

Rules for each summary (the script enforces the format and rejects anything else):

- Use 4 or 5 lowercase words with no digits, names or punctuation other than hyphens or apostrophes.
- Start with one attribution verb: `reported`, `described`, `cited`, `felt`, `alleged`, `claimed`,
  `said`, `complained`, `noted` or `experienced`. This keeps the reviewer's perspective; never state a
  claim as fact.
- Summarize the reviewer's main complaint only. Add nothing the review does not say. Use "alleged" for
  accusations such as fraud or malpractice.
- Leave out personal or medical details: no staff or patient names, diagnoses, medications, amounts or
  dates. Generalize, for example "reported pain after procedure" or "reported unexpected billing charges".
- Write in English even if the review is in another language.
- If the review states no complaint at all (for example a neutral remark), set `"summary": "SKIP_NOT_A_COMPLAINT"`.
  The next-newest negative review then takes its place in the todo list on the rerun. Never invent a complaint.
- Base every summary on the actual review text. Never reuse example phrases.

Process the file in batches of about 50 reviews. Then run `$PY scripts/enrich_dental_leads.py <input> <output> --finalize-only` (include the same `--audit` path if supplied).
Do not repeat the fetch or pass `--refresh` during finalization. The saved fetch state is reused with no network or paid requests. Repeat finalization as needed (at most three rounds; report any unresolved summaries).

## Step 4 — report

Read `<output stem>_work/run_summary.json` and report:

- rows processed, and the status counts (`processed`, `listing_not_found`, `ambiguous_listing`,
  `invalid_domain`, `listing_closed`, `provider_error`, `budget_exceeded`)
- rows with 3 or more review summaries, and rows with 3 competitors
- flag counts from the audit CSV (`insufficient_reviews`, `insufficient_competitors`,
  `review_window_truncated`, `rating_not_below_4`)
- actual cost in USD and the number of paid actor runs
- the output and audit file paths

Do not modify `scripts/enrich_dental_leads.py` to process a new list. Every list-specific value comes
from the input CSV.

"""Part 5 (project step) — join the /enrich-dental-leads output back to Part 3.

Not part of the reusable command: this only builds this project's campaign
deliverable from the command's outputs.

Inputs : data/processed/cleaned_enriched_leads.csv   (Part 3)
         data/processed/part5_input.csv              (4-column command input)
         data/processed/part5_output.csv / part5_audit.csv  (command outputs)
         data/manual/part5_flag_resolutions.csv      (decisions for Part 3 quality flags)
         data/processed/part5_*_work/usage_log.jsonl         (actual Apify usage per invocation)
Outputs: data/processed/final_leads.csv       campaign-ready rows only
         data/processed/incomplete_leads.csv  everything else + blocking reasons
         data/reports/part5_report.json
"""

import csv
import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
P, R, M = ROOT / "data" / "processed", ROOT / "data" / "reports", ROOT / "data" / "manual"
FINAL_COLUMNS = ["company_name", "domain", "linkedin_url", "city", "state", "zip", "source",
                 "google_rating", "bad_reviews", "competitor_1", "competitor_2", "competitor_3"]


def read(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def write(path, rows, cols):
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def blockers_for(lead, out, audit, flag_decisions):
    b = []
    status = audit["status"]
    if status != "processed":
        return [status + (f": {audit['error']}" if audit.get("error") else "")]
    if audit["business_status"] != "operational":
        b.append(f"google_{audit['business_status']}")
    try:
        rating = float(audit["current_rating"])
        if rating >= 4.0:
            b.append(f"current_rating_{rating}_not_below_4")
    except ValueError:
        b.append("current_rating_missing")
    if "summaries_pending" in audit.get("flags", "").split(";"):
        b.append("summaries_pending")
    if "review_window_truncated" in audit.get("flags", "").split(";"):
        b.append("review_window_truncated")
    n_rev = len([x for x in out["bad_reviews"].split("\n") if x.strip()])
    if not 3 <= n_rev <= 5:
        reason = f"only_{n_rev}_negative_reviews_with_text"
        if "review_window_truncated" in audit["flags"]:
            reason += "_in_scanned_window"
        b.append(reason)
    n_comp = sum(1 for i in (1, 2, 3) if out[f"competitor_{i}"].strip())
    if n_comp < 3:
        b.append(f"only_{n_comp}_eligible_competitors_within_10mi")
    for d in flag_decisions.get(lead["domain"], []):
        if d["material"] != "yes":
            continue
        if d["decision"] == "unresolved":
            b.append(f"unresolved_flag:{d['flag']}")
        elif d["decision"] == "auto_part5_listing" and not audit["listing_match_evidence"]:
            b.append(f"unresolved_flag:{d['flag']}")
        elif d["decision"] == "auto_part5_operational" and audit["business_status"] != "operational":
            b.append(f"unresolved_flag:{d['flag']}")
    return b


def main():
    leads = read(P / "cleaned_enriched_leads.csv")
    inp = read(P / "part5_input.csv")
    out = read(P / "part5_output.csv")
    audit = read(P / "part5_audit.csv")
    assert len(leads) == len(inp) == len(out) == len(audit), "row counts differ"
    for l, i, o in zip(leads, inp, out):
        assert l["domain"] == i["domain"] == o["domain"], f"row order mismatch at {l['domain']}"
    flag_decisions = {}
    for d in read(M / "part5_flag_resolutions.csv"):
        flag_decisions.setdefault(d["domain"], []).append(d)

    final, incomplete = [], []
    for lead, o, a in zip(leads, out, audit):
        row = dict(lead)
        row.update(bad_reviews=o["bad_reviews"], competitor_1=o["competitor_1"],
                   competitor_2=o["competitor_2"], competitor_3=o["competitor_3"])
        if a.get("current_rating"):
            row["google_rating"] = f"{float(a['current_rating']):.1f}"   # re-checked in Part 5
        b = blockers_for(lead, o, a, flag_decisions)
        if b:
            incomplete.append(dict(row, part5_status=a["status"], place_id=a.get("place_id", ""),
                                   flags=a.get("flags", ""), blocking_reasons="; ".join(b)))
        else:
            final.append(row)
    write(P / "final_leads.csv", final, FINAL_COLUMNS)
    write(P / "incomplete_leads.csv", incomplete,
          FINAL_COLUMNS + ["part5_status", "place_id", "flags", "blocking_reasons"])

    reasons = Counter(r.split(":")[0] if r.startswith(("unresolved_flag", "provider_error", "error"))
                      else r for x in incomplete for r in x["blocking_reasons"].split("; "))
    usage = {"invocations": 0, "paid_actor_runs": 0, "cache_hits": 0, "charged_events": Counter(),
             "cost_usd": 0.0, "logs": []}
    for log_path in sorted(P.glob("part5_*_work/usage_log.jsonl")):     # pilot + production
        usage["logs"].append(str(log_path.relative_to(ROOT)))
        for line in log_path.read_text().splitlines():
            u = json.loads(line)
            usage["invocations"] += 1
            usage["paid_actor_runs"] += u["paid_runs"]
            usage["cache_hits"] += u["cache_hits"]
            usage["charged_events"].update(u["charged_events"])
            usage["cost_usd"] += u["cost_usd_this_invocation"]
    usage["cost_usd"] = round(usage["cost_usd"], 4)
    usage["charged_events"] = dict(usage["charged_events"])
    usage["anthropic_api_cost_usd"] = 0.0   # summaries written in the Claude Code session
    n_rev = Counter(len([x for x in o["bad_reviews"].split("\n") if x.strip()]) for o in out)
    report = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "command": "/enrich-dental-leads data/processed/part5_input.csv data/processed/part5_output.csv",
        "provider": "Apify actor compass/crawler-google-places (pay per event)",
        "practices_processed": len(audit),
        "status_counts": dict(Counter(a["status"] for a in audit)),
        "listing_matches": sum(1 for a in audit if a.get("place_id")),
        "match_methods": dict(Counter((json.loads(a["listing_match_evidence"]) or {}).get("match", "none")
                                      for a in audit if a.get("listing_match_evidence"))),
        "with_3_to_5_negative_reviews": sum(v for k, v in n_rev.items() if 3 <= k <= 5),
        "negative_review_count_distribution": {str(k): v for k, v in sorted(n_rev.items())},
        "with_3_competitors": sum(1 for o in out if o["competitor_3"].strip()),
        "final_campaign_leads": len(final),
        "incomplete_leads": len(incomplete),
        "incomplete_reasons": dict(reasons.most_common()),
        "target_met_50": len(final) >= 50,
        "flag_resolutions": {d["domain"] + ":" + d["flag"]: d["decision"]
                             for ds in flag_decisions.values() for d in ds},
        "api_usage_from_run_logs": usage,
        "apify_account_usage_measured": (json.loads((M / "part5_account_usage.json").read_text())
                                         if (M / "part5_account_usage.json").exists() else None),
        "outputs": ["data/processed/part5_output.csv", "data/processed/part5_audit.csv",
                    "data/processed/final_leads.csv", "data/processed/incomplete_leads.csv"],
    }
    (R / "part5_report.json").write_text(json.dumps(report, indent=2))
    print(json.dumps({k: report[k] for k in ("practices_processed", "listing_matches",
                                             "with_3_to_5_negative_reviews", "with_3_competitors",
                                             "final_campaign_leads", "incomplete_reasons")}, indent=2))
    # deliverable invariants
    assert all(r["bad_reviews"] and r["competitor_3"] for r in final)
    assert len({r["domain"] for r in final}) == len(final)
    assert all(float(r["google_rating"]) < 4.0 for r in final)
    return 0


if __name__ == "__main__":
    sys.exit(main())

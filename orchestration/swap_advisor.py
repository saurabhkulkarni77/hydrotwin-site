#!/usr/bin/env python3
"""Model swap advisor — rule-based swap analysis for the cycle.

Step 6 of the orchestration cycle (orchestration/run_cycle.py). Where
the Evaluation agent asks "did retraining the SAME champion help?",
this step asks a different question: "is the live champion even the
right model at this station?" For every station it compares the live
daily champion's held-out error against every other roster model's
held-out error at the same station, using the per-station, per-model
errors already baked in drift/drift_report.json (concept_drift):

  * live build      = protocol A (train <= 2023-09-30), `rmse_early`
  * candidate build = protocol B (train <= 2024-09-30), `rmse_late`

Both builds were scored on the same untouched WY2026 windows, so the
comparison is apples-to-apples. A station becomes a SWAP CANDIDATE
when another roster model beats the live champion on the LIVE build
at that station by at least SWAP_MARGIN_PCT (relative). Each candidate
also records whether the suggested model still beats the champion on
the candidate build — a swap that wins on both builds is stronger
evidence than one that only wins on the live build.

This module only computes and records. It changes nothing live: the
AI agent step (orchestration/llm_agent.py, run_swap_agent) reviews
the candidates and gives an advisory verdict per candidate, and any
actual swap remains a human decision, exactly like promotion.
"""
import math

# Relative held-out RMSE improvement on the live build that counts as
# a "clear margin" for a swap candidate.
SWAP_MARGIN_PCT = 2.0

BASIS = (
    "Per-station, per-model held-out log-flow RMSE from "
    "drift/drift_report.json (concept_drift): live build = protocol A "
    "(train <= 2023-09-30, rmse_early), candidate build = protocol B "
    "(train <= 2024-09-30, rmse_late), both scored on the same "
    "untouched WY2026 windows."
)


def analyse_swaps(drift_report, registry, stations, names, log):
    """Compare the live daily champion against the rest of the roster
    at every station. Returns the "swap_advisor" analysis dict (the
    AI review is attached to it later, under "ai_agent")."""
    champ = registry["champions"]["daily"]
    roster = list(drift_report.get("models", []))
    rows = []
    counts = {"swap_candidates": 0, "champion_best_on_live_build": 0,
              "within_margin": 0, "insufficient_data": 0}

    for sid in stations:
        cd = drift_report.get("stations", {}).get(sid, {}) \
                         .get("concept_drift", {})
        base = {"station": sid, "name": names.get(sid, sid),
                "current_model": champ}
        if champ not in cd or len(cd) < 2:
            rows.append({**base,
                         "data_status": "insufficient_data",
                         "has_candidate": False,
                         "champion_live_rmse": None,
                         "champion_candidate_rmse": None,
                         "best_alternative_model": None,
                         "alternative_live_rmse": None,
                         "alternative_candidate_rmse": None,
                         "margin_pct": None,
                         "alternative_wins_on_candidate_build": None,
                         "n_windows": None})
            counts["insufficient_data"] += 1
            continue

        c_live = cd[champ]["rmse_early"]
        c_cand = cd[champ]["rmse_late"]
        alt_name, alt = min(
            ((k, v) for k, v in cd.items() if k != champ),
            key=lambda kv: kv[1]["rmse_early"])
        a_live = alt["rmse_early"]
        a_cand = alt["rmse_late"]
        margin = round(100.0 * (c_live - a_live) / c_live, 2) \
            if c_live else 0.0
        has_candidate = margin >= SWAP_MARGIN_PCT
        if has_candidate:
            counts["swap_candidates"] += 1
        elif margin <= 0:
            counts["champion_best_on_live_build"] += 1
        else:
            counts["within_margin"] += 1
        rows.append({
            **base,
            "data_status": "ok",
            "has_candidate": has_candidate,
            "champion_live_rmse": c_live,
            "champion_candidate_rmse": c_cand,
            "best_alternative_model": alt_name,
            "alternative_live_rmse": a_live,
            "alternative_candidate_rmse": a_cand,
            "margin_pct": margin,
            "alternative_wins_on_candidate_build": a_cand < c_cand,
            "n_windows": cd[champ].get("n_early"),
        })

    cands = [r for r in rows if r["has_candidate"]]
    if cands:
        detail = "; ".join(
            f"{r['station']} ({r['name']}): {r['best_alternative_model']} "
            f"{r['alternative_live_rmse']} vs live {champ} "
            f"{r['champion_live_rmse']} ({r['margin_pct']:+.2f}%"
            + (", also wins on the candidate build)"
               if r["alternative_wins_on_candidate_build"]
               else ", champion retakes the lead on the candidate build)")
            for r in cands)
        log.append(("Swap advisor",
                    f"Compared live champion {champ} against the other "
                    f"{len(roster) - 1} roster models at {len(rows)} "
                    f"stations on the live build (protocol A, same "
                    f"WY2026 windows). {len(cands)} swap candidate(s) "
                    f"beat the champion by at least {SWAP_MARGIN_PCT}%: "
                    + detail + "."))
    else:
        log.append(("Swap advisor",
                    f"Compared live champion {champ} against the rest "
                    f"of the roster at {len(rows)} stations on the live "
                    f"build; no model beats it by the "
                    f"{SWAP_MARGIN_PCT}% clear-margin threshold anywhere."))
    log.append(("Swap advisor",
                f"Champion is already the best roster model on the live "
                f"build at {counts['champion_best_on_live_build']} "
                f"station(s); another model leads but inside the "
                f"margin at {counts['within_margin']}; insufficient "
                f"per-model data at {counts['insufficient_data']}. "
                f"These are suggestions only — a swap changes nothing "
                f"live without human approval."))

    return {
        "champion": champ,
        "roster_models": roster,
        "margin_threshold_pct": SWAP_MARGIN_PCT,
        "basis": BASIS,
        "stations": rows,
        "summary": {"stations_checked": len(rows), **counts},
        "ai_agent": None,
    }

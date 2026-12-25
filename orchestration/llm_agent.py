#!/usr/bin/env python3
"""AI agent step for the orchestration cycle — LLM-based, advisory only.

Runs AFTER the four rule-based agents in orchestration/run_cycle.py
(Data, Training, Evaluation, Drift). It collects their structured
outputs, sends a compact evidence summary to an LLM through the GitHub
Models inference endpoint (OpenAI-compatible chat completions), and
records the model's structured recommendation in retraining-status.json
under the "ai_agent" key.

Hard constraints (enforced in code, not just in the prompt):

  * The strict-improvement gate result from the Evaluation agent
    STANDS. A station whose candidate the gate rejected can never be
    recommended "promote" by the AI — such a recommendation is
    downgraded to "keep live" and the adjustment is recorded.
  * The AI output is ADVISORY ONLY. Nothing in this module promotes
    anything; promotion remains a human decision on the page
    (dev -> main), exactly as in the rule-based cycle.

Configuration (environment only — no token is ever hardcoded or printed):

  GITHUB_TOKEN           token for the GitHub Models endpoint. If it
                         is not set, the step skips gracefully and
                         records status "skipped_no_token".
  HYDROTWIN_AGENT_MODEL  model id, default "openai/gpt-4o-mini".

Failure handling: any API error, timeout, malformed response or schema
violation falls back to "no AI recommendation" (status "failed") with
the reason recorded. The cycle itself never breaks because of this
step.

Dry run: `--dry-run` (or run_ai_agent(..., dry_run=True)) skips the
network entirely and feeds a canned sample LLM response — built from
the actual gate verdicts so it is schema-valid — through the same
parse/validate path. The output is marked "dry_run": true.

Standalone use (exercises the step against an existing snapshot):

    python3 orchestration/llm_agent.py [--dry-run] \
        [--status retraining-status.json]

which writes the "ai_agent" section back into the status file.
"""
import argparse
import datetime as dt
import json
import os
import pathlib
import sys
import urllib.error
import urllib.request

ENDPOINT = "https://models.github.ai/inference"
DEFAULT_MODEL = "openai/gpt-4o-mini"
TIMEOUT_S = 60

VALID_RECOMMENDATIONS = ("promote", "keep live", "retrain", "investigate")

GATE_CONSTRAINT = (
    "The strict improvement gate result from the Evaluation agent "
    "stands and the AI cannot override it. The AI output is advisory "
    "only: nothing promotes without human approval on this page."
)

SYSTEM_PROMPT = """You are the AI agent in the HydroTwin river digital twin's retraining orchestration. Four rule-based agents have already run: a Data agent (feed coverage per station), a Training agent (model artifact inventory and the registry gate), an Evaluation agent (candidate vs live held-out RMSE per station and pooled, with a strict improvement gate), and a Drift agent (PSI drift and monthly live error vs an early-retrain trigger).

You read their evidence and give an advisory recommendation. Hard rules you must follow:
- The Evaluation agent's gate verdicts are final. NEVER recommend "promote" for a station whose gate verdict is "rejected".
- You cannot promote anything. Promotion is a human decision. Your output is advisory only.
- Base every recommendation only on the evidence given. Do not invent numbers.

Reply with ONLY a JSON object, no markdown fences, of exactly this shape:
{"overall_recommendation": "<one short sentence>",
 "rationale": "<2-4 plain-language sentences>",
 "stations": [{"station": "<USGS id>", "recommendation": "promote|keep live|retrain|investigate", "reason": "<one short sentence>"}, ...]}
Include one entry for every station in the evidence. Use "promote" only for gate-accepted stations where promotion looks wise, "keep live" where the live build should stay, "retrain" where another retrain attempt is the right next step, and "investigate" where the evidence (drift, data gaps, conflicting signals) needs a human look first."""


# ---------------------------------------------------------------- evidence
def build_evidence(status):
    """Compact, prompt-sized summary of the four rule-based agents'
    outputs, taken from the same dict run_cycle assembles into
    retraining-status.json."""
    da = status.get("data_agent", {})
    tr = status.get("training_agent", {})
    ev = status.get("evaluation_agent", {})
    dr = status.get("drift_agent", {})
    cyc = status.get("cycle", {})

    names = {b["station"]: b["name"] for b in status.get("board", [])}
    data_by = {s["station"]: s for s in da.get("stations", [])}
    psi_by = {r["station"]: r for r in dr.get("psi", [])}

    stations = []
    for r in ev.get("stations", []):
        sid = r["station"]
        drow = data_by.get(sid, {})
        prow = psi_by.get(sid, {})
        stations.append({
            "station": sid,
            "name": names.get(sid, drow.get("name", sid)),
            "data_status": drow.get("status"),
            "feed_coverage_pct": {
                k: v.get("coverage_pct")
                for k, v in drow.get("feeds", {}).items()
                if v.get("status") != "not_instrumented"
            },
            "live_rmse": r["live_rmse"],
            "candidate_rmse": r["candidate_rmse"],
            "pct_change": r["pct_change"],
            "gate_verdict": r["verdict"],
            "best_candidate_model": r["best_candidate_model"],
            "best_candidate_rmse": r["best_candidate_rmse"],
            "drift_psi": prow.get("psi"),
            "drift_status": prow.get("status"),
        })

    return {
        "champion": ev.get("champion"),
        "dataset_window": cyc.get("dataset", {}).get("window"),
        "stations_waiting_approval": cyc.get("stations_waiting_approval", []),
        "data": {
            "feed_totals": da.get("feed_totals", {}),
            "stations_gap_or_missing": [
                s["station"] for s in da.get("stations", [])
                if s.get("status") in ("gap", "missing")
            ],
        },
        "training": {
            "artifact_files_found": tr.get("artifact_files_found"),
            "artifact_files_expected": tr.get("artifact_files_expected"),
            "registry_gate_exit_code": tr.get("gate", {}).get("exit_code"),
            "structural_problems": tr.get("structural_problems", []),
            "models_missing_stations": [
                m["name"] for m in tr.get("models", [])
                if m.get("stations_with_artifacts", 0) < m.get("stations_total", 0)
            ],
        },
        "evaluation": {
            "accepted_stations": ev.get("accepted_stations"),
            "models_pooled": ev.get("models", []),
        },
        "drift": {
            "stations_over_threshold": dr.get("stations_over_threshold"),
            "test_era_rmse": dr.get("test_era_rmse"),
            "trigger_rmse": dr.get("trigger_rmse"),
            "months_over_trigger": dr.get("months_over_trigger", []),
        },
        "stations": stations,
    }


def build_messages(evidence):
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content":
            "Evidence from this retraining cycle (JSON):\n"
            + json.dumps(evidence, indent=1)
            + "\n\nReturn the JSON decision object now."},
    ]


# ------------------------------------------------------------------- LLM IO
def call_llm(messages, model, token):
    """One chat-completions call to the GitHub Models endpoint.
    Returns the message content string. Raises on any failure; the
    caller converts that into the recorded fallback."""
    body = json.dumps({
        "model": model,
        "messages": messages,
        "temperature": 0.2,
    }).encode("utf-8")
    req = urllib.request.Request(
        ENDPOINT + "/chat/completions",
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    return payload["choices"][0]["message"]["content"]


def canned_response(evidence):
    """Sample LLM response for --dry-run: derived from the actual gate
    verdicts so it passes the same validation as a real response, and
    clearly a canned sample (the run output is flagged dry_run)."""
    stations = []
    for s in evidence["stations"]:
        if s["gate_verdict"] == "accepted":
            rec = "promote"
            reason = ("DRY RUN sample: candidate improved on held-out "
                      "data at this station and passed the gate.")
        elif (s.get("drift_psi") or 0) > 0.25:
            rec = "investigate"
            reason = ("DRY RUN sample: candidate was rejected by the "
                      "gate and drift is above the 0.25 threshold, so "
                      "a human should look before the next retrain.")
        else:
            rec = "keep live"
            reason = ("DRY RUN sample: candidate did not improve on "
                      "held-out data, so the live build stays.")
        stations.append({"station": s["station"], "recommendation": rec,
                         "reason": reason})
    champ_pool = next(
        (m for m in evidence["evaluation"]["models_pooled"]
         if m["name"] == evidence["champion"]), None)
    pooled_note = ""
    if champ_pool:
        pooled_note = (f" Pooled, the {evidence['champion']} candidate is "
                       f"{champ_pool['pct_change']:+.2f}% versus live, so a "
                       f"blanket promotion is not advised.")
    return json.dumps({
        "overall_recommendation":
            "DRY RUN sample: consider per station promotion only where "
            "the gate accepted the candidate; keep the live build "
            "everywhere else.",
        "rationale":
            "DRY RUN sample rationale (no model was called). The gate "
            f"accepted the candidate at {evidence['evaluation']['accepted_stations']} "
            f"of {len(evidence['stations'])} stations." + pooled_note,
        "stations": stations,
    })


# -------------------------------------------------------------- validation
def parse_and_validate(content, evidence):
    """Parse the LLM's reply and validate it against the evidence.
    Enforces the hard gate constraint. Returns (decision, adjustments).
    Raises ValueError on any schema problem."""
    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("response contains no JSON object")
    obj = json.loads(text[start:end + 1])

    overall = obj.get("overall_recommendation")
    rationale = obj.get("rationale")
    rows = obj.get("stations")
    if not isinstance(overall, str) or not overall.strip():
        raise ValueError("overall_recommendation missing or not a string")
    if not isinstance(rationale, str) or not rationale.strip():
        raise ValueError("rationale missing or not a string")
    if not isinstance(rows, list) or not rows:
        raise ValueError("stations missing or not a non-empty list")

    by_id = {s["station"]: s for s in evidence["stations"]}
    adjustments = []
    out_rows = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("station entry is not an object")
        sid = row.get("station")
        rec = row.get("recommendation")
        reason = row.get("reason", "")
        if sid not in by_id:
            raise ValueError(f"unknown station id in response: {sid!r}")
        if rec not in VALID_RECOMMENDATIONS:
            raise ValueError(f"invalid recommendation for {sid}: {rec!r}")
        if sid in seen:
            raise ValueError(f"duplicate station in response: {sid}")
        seen.add(sid)
        # HARD CONSTRAINT: the gate stands. A rejected candidate can
        # never be recommended for promotion by the AI.
        if rec == "promote" and by_id[sid]["gate_verdict"] != "accepted":
            adjustments.append(
                f"{sid}: AI recommended 'promote' but the gate verdict "
                f"is '{by_id[sid]['gate_verdict']}'; downgraded to "
                f"'keep live' (the gate stands).")
            rec = "keep live"
        out_rows.append({
            "station": sid,
            "name": by_id[sid]["name"],
            "recommendation": rec,
            "reason": str(reason).strip(),
            "gate_verdict": by_id[sid]["gate_verdict"],
        })
    missing = [sid for sid in by_id if sid not in seen]
    if missing:
        raise ValueError("response is missing stations: "
                         + ", ".join(sorted(missing)))
    out_rows.sort(key=lambda r: r["station"])
    return {
        "overall_recommendation": overall.strip(),
        "rationale": rationale.strip(),
        "stations": out_rows,
    }, adjustments


# -------------------------------------------------------------------- step
def run_ai_agent(status, dry_run=False, log=None):
    """Run the AI agent step over the assembled cycle outputs.

    `status` is the dict run_cycle is about to write (it must already
    carry data_agent / training_agent / evaluation_agent / drift_agent
    / cycle / board). Returns the "ai_agent" section dict. Never
    raises: every failure mode is recorded in the returned dict."""
    model = os.environ.get("HYDROTWIN_AGENT_MODEL", DEFAULT_MODEL)
    base = {
        "advisory_only": True,
        "model": model,
        "endpoint": ENDPOINT,
        "dry_run": bool(dry_run),
        "generated_at": dt.datetime.now(dt.timezone.utc)
                        .strftime("%Y-%m-%dT%H:%M:%SZ"),
        "gate_constraint": GATE_CONSTRAINT,
        "overall_recommendation": None,
        "rationale": None,
        "stations": [],
        "constraint_adjustments": [],
        "error": None,
    }

    evidence = build_evidence(status)

    if dry_run:
        base["status"] = "dry_run"
        raw = canned_response(evidence)
        try:
            decision, adjustments = parse_and_validate(raw, evidence)
        except Exception as exc:  # canned sample must never fail; be safe
            base["status"] = "failed"
            base["error"] = f"dry-run sample failed validation: {exc}"
            _log(log, base)
            return base
        base.update(decision)
        base["constraint_adjustments"] = adjustments
        _log(log, base)
        return base

    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        base["status"] = "skipped_no_token"
        base["error"] = ("GITHUB_TOKEN is not set, so the AI agent step "
                         "was skipped and no model was called.")
        _log(log, base)
        return base

    try:
        content = call_llm(build_messages(evidence), model, token)
        decision, adjustments = parse_and_validate(content, evidence)
    except urllib.error.HTTPError as exc:
        base["status"] = "failed"
        base["error"] = (f"GitHub Models API returned HTTP {exc.code}; "
                         f"no AI recommendation recorded.")
    except Exception as exc:
        base["status"] = "failed"
        base["error"] = (f"AI agent call/parse failed ({type(exc).__name__}: "
                         f"{exc}); no AI recommendation recorded.")
    else:
        base["status"] = "ok"
        base.update(decision)
        base["constraint_adjustments"] = adjustments
    _log(log, base)
    return base


def _log(log, result):
    if log is None:
        return
    if result["status"] in ("ok", "dry_run"):
        tag = " (dry run — canned sample, no model called)" \
            if result["status"] == "dry_run" else ""
        counts = {}
        for r in result["stations"]:
            counts[r["recommendation"]] = counts.get(r["recommendation"], 0) + 1
        summary = ", ".join(f"{k}: {v}" for k, v in sorted(counts.items()))
        log.append(("AI agent",
                    f"LLM {result['model']} read the four agents' evidence "
                    f"and gave an advisory recommendation{tag}. Per station: "
                    f"{summary}. Overall: {result['overall_recommendation']} "
                    f"Advisory only — the gate stands and promotion still "
                    f"needs human approval."))
        for adj in result["constraint_adjustments"]:
            log.append(("AI agent", "Constraint enforced: " + adj))
    elif result["status"] == "skipped_no_token":
        log.append(("AI agent",
                    "Skipped: GITHUB_TOKEN is not set, so no model was "
                    "called and there is no AI recommendation this cycle. "
                    "The rule-based results above stand on their own."))
    else:
        log.append(("AI agent",
                    f"No AI recommendation this cycle. {result['error']} "
                    f"The rule-based results above stand on their own."))


# --------------------------------------------------------------------- CLI
def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Run the AI agent step against an existing "
                    "retraining-status.json and write the ai_agent "
                    "section back into it.")
    ap.add_argument("--dry-run", action="store_true",
                    help="use the canned sample response; no token, "
                         "no network")
    ap.add_argument("--status", default="retraining-status.json",
                    help="path to retraining-status.json "
                         "(default: ./retraining-status.json)")
    args = ap.parse_args(argv)

    path = pathlib.Path(args.status)
    if not path.is_absolute():
        path = pathlib.Path.cwd() / path
    status = json.loads(path.read_text(encoding="utf-8"))
    result = run_ai_agent(status, dry_run=args.dry_run)
    status["ai_agent"] = result
    path.write_text(json.dumps(status, indent=1), encoding="utf-8")
    print(f"ai_agent status: {result['status']} "
          f"(model {result['model']}, dry_run={result['dry_run']})")
    if result["error"]:
        print(f"note: {result['error']}")
    if result["overall_recommendation"]:
        print(f"overall: {result['overall_recommendation']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

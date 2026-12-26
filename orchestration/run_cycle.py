#!/usr/bin/env python3
"""Agent-orchestrated retraining cycle — v1 (dev branch).

Runs one full orchestration cycle over the artifacts that actually live
in THIS repo and writes retraining-status.json at the repo root
(orchestration/gen_page.py renders retraining.html from it).

The four worker steps ("agents"):

  1. Data agent      — recomputes coverage / gap / freshness statistics
                       for every feed baked into chart3d/<station>.json
                       (USGS flow, weather, NRCS SCAN soil, SNOTEL SWE).
  2. Training agent  — validates that every registered model's artifacts
                       are present in the repo tree (onnx*/ and params*/
                       per station), runs the structural registry checks
                       and the real models/gate.py, and assembles the
                       retrain candidate set. Heavy training itself runs
                       in hydrotwin-models (see retrain/README.md); the
                       candidate evaluated here is the protocol-B retrain
                       (train <= 2024-09-30) whose held-out metrics are
                       baked in drift/drift_report.json, against the live
                       protocol-A build (train <= 2023-09-30, the
                       registry's production build). This script never
                       trains anything and never claims to.
  3. Evaluation agent— the gatekeeper. Per station and pooled, compares
                       candidate (protocol B) vs live (protocol A) RMSE on
                       the same untouched WY2026 windows from
                       drift/drift_report.json. A candidate is accepted
                       only if its error strictly improves; any worsening
                       is rejected. Nothing is promoted either way —
                       accepted candidates are listed as "waiting on you".
  4. Drift agent     — reads the baked PSI drift results
                       (drift/drift_report.json) per station and recomputes
                       the live daily champion's monthly held-out error
                       from the baked predictions in chart3d/ vs observed
                       flow over the registry test era (WY2025-2026),
                       flagging months above the early-retrain trigger
                       (test-era pooled RMSE x 1.25).
  5. AI agent        — an LLM step (orchestration/llm_agent.py) that
                       reads the four agents' structured outputs and
                       returns an advisory per-station recommendation
                       with a plain-language rationale. It cannot
                       override the gate and cannot promote anything;
                       see orchestration/README.md.
  6. Swap advisor    — a rule-based step (orchestration/
                       swap_advisor.py) that asks whether the live
                       champion is even the right model per station:
                       it compares the champion's held-out error on
                       the live build against every other roster
                       model's at the same station (same WY2026
                       windows, drift/drift_report.json) and records
                       a swap candidate where another model wins by a
                       clear margin. The AI agent then reviews each
                       candidate (llm_agent.run_swap_agent) and gives
                       an advisory verdict. Nothing swaps live —
                       human approval required, as everywhere here.

Every number in the output JSON is computed by this run from repo files.
No value is hand-written. Run from anywhere:

    python3 orchestration/run_cycle.py
"""
import argparse
import datetime as dt
import json
import math
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT = ROOT / "retraining-status.json"

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
try:
    import llm_agent
except Exception:  # the AI step must never break the cycle
    llm_agent = None
try:
    import swap_advisor
except Exception:  # the swap step must never break the cycle either
    swap_advisor = None

# Feed status thresholds (also printed on the page).
COV_OK = 99.5      # % of axis days present
COV_WATCH = 95.0   # below COV_OK but at least this = watch
LAG_OK_DAYS = 7    # last observation may lag the axis end by this much
TRIGGER_MULT = 1.25  # monthly error above test-era RMSE * this = trigger


def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def series_stats(values, dates):
    """Coverage / gap / freshness for one daily series aligned to dates."""
    n = len(values)
    present_idx = [i for i, v in enumerate(values) if v is not None]
    present = len(present_idx)
    longest_gap = 0
    run = 0
    for v in values:
        if v is None:
            run += 1
            longest_gap = max(longest_gap, run)
        else:
            run = 0
    last_date = dates[present_idx[-1]].isoformat() if present_idx else None
    lag = (dates[-1] - dates[present_idx[-1]]).days if present_idx else n
    return {
        "days": n,
        "present": present,
        "coverage_pct": round(100.0 * present / n, 2) if n else 0.0,
        "longest_gap_days": longest_gap,
        "last_date": last_date,
        "lag_days": lag,
    }


def feed_status(stats):
    if stats["present"] == 0:
        return "missing"
    if stats["coverage_pct"] >= COV_OK and stats["lag_days"] <= LAG_OK_DAYS:
        return "ok"
    if stats["coverage_pct"] >= COV_WATCH:
        return "watch"
    return "gap"


STATUS_RANK = {"ok": 0, "watch": 1, "gap": 2, "missing": 3}


def worst_status(statuses):
    return max(statuses, key=lambda s: STATUS_RANK[s])


# ---------------------------------------------------------------- data agent
def data_agent(stations, log):
    per_station = []
    feed_totals = {}
    for sid in stations:
        d = load_json(ROOT / "chart3d" / f"{sid}.json")
        start = dt.date.fromisoformat(d["start"])
        n = int(d["n"])
        dates = [start + dt.timedelta(days=i) for i in range(n)]
        nrcs = d.get("nrcs", {})

        feeds = {}

        st = series_stats(d["flow"], dates)
        feeds["usgs_flow"] = {**st, "status": feed_status(st),
                              "source": d["station"]["columnSources"]["flow_cfs"]}

        # weather: precip + tmean must both be present for a full record
        sp = series_stats(d["precip"], dates)
        sm = series_stats(d["tmean"], dates)
        wst = dict(sp)
        wst["coverage_pct"] = min(sp["coverage_pct"], sm["coverage_pct"])
        wst["longest_gap_days"] = max(sp["longest_gap_days"],
                                      sm["longest_gap_days"])
        wst["lag_days"] = max(sp["lag_days"], sm["lag_days"])
        wst["tmean_coverage_pct"] = sm["coverage_pct"]
        wst["status"] = feed_status(wst)
        wst["source"] = d["station"]["columnSources"]["precip_mm"]
        feeds["weather"] = wst

        soil = series_stats(nrcs.get("soil2", []), dates) if nrcs else None
        if soil and soil["present"]:
            feeds["nrcs_soil"] = {
                **soil, "status": feed_status(soil),
                "source": f"NRCS SCAN {nrcs.get('soilStation')} · soil moisture 2in",
            }
        else:
            feeds["nrcs_soil"] = {"status": "not_instrumented",
                                  "source": "no NRCS SCAN soil series baked for this station"}

        swe_series = [nrcs.get(k, []) for k in ("snow1SWE", "snow2SWE", "snow3SWE")]
        if swe_series and any(v is not None for s in swe_series for v in s):
            combined = []
            for i in range(n):
                vals = [s[i] for s in swe_series if i < len(s) and s[i] is not None]
                combined.append(max(vals) if vals else None)
            sst = series_stats(combined, dates)
            feeds["snotel_swe"] = {
                **sst, "status": feed_status(sst),
                "source": "NRCS SNOTEL · snow water equivalent (max of mapped stations)",
            }
        else:
            feeds["snotel_swe"] = {"status": "not_instrumented",
                                   "source": "no SNOTEL snow station mapped for this basin"}

        core = [feeds[k]["status"] for k in ("usgs_flow", "weather", "nrcs_soil")
                if feeds[k]["status"] != "not_instrumented"]
        if feeds["snotel_swe"]["status"] != "not_instrumented":
            core.append(feeds["snotel_swe"]["status"])
        status = worst_status(core) if core else "missing"

        for k, f in feeds.items():
            t = feed_totals.setdefault(k, {"checked": 0, "ok": 0, "watch": 0,
                                           "gap": 0, "missing": 0,
                                           "not_instrumented": 0})
            t["checked"] += 1
            t[f["status"]] += 1

        per_station.append({
            "station": sid,
            "name": d["station"]["name"],
            "axis": {"start": d["start"], "end": dates[-1].isoformat(), "days": n},
            "feeds": feeds,
            "status": status,
        })

    gaps = []
    for s in per_station:
        if s["status"] in ("gap", "missing"):
            worst_feed = max(
                ((k, v) for k, v in s["feeds"].items()
                 if v["status"] != "not_instrumented"),
                key=lambda kv: STATUS_RANK[kv[1]["status"]])
            gaps.append((s["station"], s["name"], worst_feed[0],
                         worst_feed[1].get("coverage_pct")))
    log.append(("Data agent",
                f"Checked {len(per_station)} stations x 4 feeds against the baked "
                f"daily axis ({per_station[0]['axis']['start']} to "
                f"{per_station[0]['axis']['end']}, {per_station[0]['axis']['days']} days). "
                f"USGS flow ok at {feed_totals['usgs_flow']['ok']} of {len(per_station)} stations; "
                f"weather ok at {feed_totals['weather']['ok']}; NRCS soil ok at "
                f"{feed_totals['nrcs_soil']['ok']} "
                f"({feed_totals['nrcs_soil']['not_instrumented']} stations have no SCAN soil series baked); "
                f"SNOTEL snow instrumented at "
                f"{feed_totals['snotel_swe']['checked'] - feed_totals['snotel_swe']['not_instrumented']} stations."))
    if gaps:
        log.append(("Data agent",
                    "Stations whose worst core feed is gapped (worst feed, "
                    "coverage): " +
                    ", ".join(f"{sid} ({feed}, {cov}%)"
                              for sid, _name, feed, cov in gaps) +
                    ". The SCAN soil record is the gapped feed at most "
                    "stations — it does not span the full 25-year axis; "
                    "USGS flow and weather are near-complete everywhere."))
    else:
        log.append(("Data agent",
                    "No station has a gapped or missing core feed at the "
                    f"watch/gap thresholds (coverage >= {COV_WATCH}%)."))
    return per_station, feed_totals


# ------------------------------------------------------------ training agent
def repo_tree():
    try:
        out = subprocess.run(
            ["git", "-C", str(ROOT), "ls-tree", "-r", "--name-only", "HEAD"],
            capture_output=True, text=True, timeout=120)
        if out.returncode == 0 and out.stdout.strip():
            return set(out.stdout.splitlines()), "git ls-tree HEAD"
    except Exception:
        pass
    paths = set()
    for p in ROOT.rglob("*"):
        if ".git" in p.parts or not p.is_file():
            continue
        paths.add(str(p.relative_to(ROOT)))
    return paths, "filesystem walk"


def training_agent(registry, baselines, stations, chart3d_models, log):
    tree, tree_src = repo_tree()
    file_model = {"GP Matérn": "GP_Matern", "GP RBF": "GP_RBF"}

    models_out = []
    total_expected = 0
    total_found = 0
    for m in registry["models"]:
        name = m["name"]
        fname = file_model.get(name, name)
        art = m["artifacts"]
        per_station = {}
        layout = "per_station"
        if art.startswith("baked forecasts only"):
            kind = "baked"
            for sid in stations:
                ok = chart3d_models.get(sid, {}).get(name, False)
                per_station[sid] = ok
                total_expected += 1
                total_found += 1 if ok else 0
        else:
            kind = "onnx" if art.startswith("onnx") else "params"
            ext = ".onnx" if kind == "onnx" else ".json"
            # The registry names the primary dirs, but the tree carries
            # sibling families (onnx_m/, onnx_y/, params_m/ ...). Search
            # the whole family and report where files actually live.
            family = "onnx" if kind == "onnx" else "params"
            fam_dirs = sorted({p.split("/")[0] for p in tree
                               if p.split("/")[0] == family
                               or p.split("/")[0].startswith(family + "_")})
            dir_coverage = {}
            for bd in fam_dirs:
                cnt = sum(1 for sid in stations
                          if f"{bd}/{sid}/{fname}{ext}" in tree)
                if cnt:
                    dir_coverage[bd] = cnt
            for sid in stations:
                per_station[sid] = any(
                    f"{bd}/{sid}/{fname}{ext}" in tree for bd in fam_dirs)
                total_expected += 1
                total_found += 1 if per_station[sid] else 0
            if not any(per_station.values()):
                # Some models ship as one shared artifact set rather than
                # per-station files (e.g. the GCN graph model lives at
                # onnx_m/gcn/GCN.onnx). Report the layout the tree holds.
                shared = sorted(p for p in tree
                                if p.endswith(f"/{fname}{ext}"))
                if shared:
                    layout = "shared"
                    per_station = {sid: True for sid in stations}
                    total_expected -= len(stations)
                    total_found += 1
                    total_expected += 1
                    models_shared = shared
                else:
                    models_shared = []
            else:
                models_shared = []
        entry = {
            "name": name, "stage": m["stage"], "version": m["version"],
            "artifact_kind": kind,
            "artifact_layout": layout,
            "stations_with_artifacts": sum(1 for v in per_station.values() if v),
            "stations_total": len(stations),
            "per_station": per_station,
        }
        if layout == "per_station" and kind != "baked":
            entry["dir_coverage"] = dir_coverage
        if layout == "shared":
            entry["shared_artifacts"] = models_shared
        models_out.append(entry)

    # structural checks, mirroring models/gate.py
    problems = []
    reg_names = {m["name"] for m in registry["models"]}
    base_names = set(baselines["daily_rmse"]) | set(baselines["weekly_rmse"])
    if reg_names != base_names:
        problems.append("model set differs between registry and baselines")
    bw = baselines["dataset_window"]
    if registry["dataset"]["window"] != f"{bw['start']}/{bw['end']}":
        problems.append("dataset window differs between registry and baselines")

    gate = subprocess.run(
        [sys.executable, str(ROOT / "models" / "gate.py")],
        capture_output=True, text=True, timeout=120)
    gate_out = (gate.stdout + gate.stderr).strip().splitlines()

    log.append(("Training agent",
                f"Artifact inventory from {tree_src}: {total_found} of "
                f"{total_expected} model-station artifact slots filled "
                f"across {len(stations)} stations and {len(models_out)} registered models. "
                f"Heavy training runs in hydrotwin-models; this agent validates "
                f"artifacts and assembles the candidate set, it does not train."))
    shared_models = [m for m in models_out
                     if m.get("artifact_layout") == "shared"]
    for m in shared_models:
        log.append(("Training agent",
                    f"{m['name']} ships as a shared artifact set, not "
                    f"per-station files: {', '.join(m['shared_artifacts'])}. "
                    f"It covers all stations from that single set."))
    incomplete = [m["name"] for m in models_out
                  if m["stations_with_artifacts"] < m["stations_total"]]
    if incomplete:
        detail = "; ".join(
            f"{m['name']} at {m['stations_with_artifacts']}/{m['stations_total']} stations"
            for m in models_out if m["name"] in incomplete)
        log.append(("Training agent", f"Models with incomplete artifact coverage: {detail}."))
    else:
        log.append(("Training agent", "Every registered model has artifacts at every station."))
    log.append(("Training agent",
                "Registry validation gate (models/gate.py, run for real): "
                f"exit {gate.returncode}. " +
                ("; ".join(gate_out[-2:]) if gate_out else "no output")))
    if problems:
        log.append(("Training agent", "Structural problems: " + "; ".join(problems)))
    return {
        "models": models_out,
        "tree_source": tree_src,
        "artifact_files_found": total_found,
        "artifact_files_expected": total_expected,
        "structural_problems": problems,
        "gate": {"exit_code": gate.returncode, "output_tail": gate_out[-4:]},
    }


# ---------------------------------------------------------- evaluation agent
def pooled_rmse(pairs):
    """pairs: list of (rmse, n). Returns pooled RMSE."""
    num = sum((r ** 2) * n for r, n in pairs)
    den = sum(n for _, n in pairs)
    return math.sqrt(num / den) if den else None


def evaluation_agent(drift_report, registry, log):
    champ = registry["champions"]["daily"]
    stations_out = []
    accepted = 0
    for sid in sorted(drift_report["stations"]):
        cd = drift_report["stations"][sid]["concept_drift"]
        c = cd[champ]
        live, cand = c["rmse_early"], c["rmse_late"]
        pct = round(100.0 * (cand - live) / live, 2)
        verdict = "accepted" if cand < live else "rejected"
        accepted += 1 if verdict == "accepted" else 0
        # best candidate model at this station (by protocol-B RMSE)
        best = min(cd.items(), key=lambda kv: kv[1]["rmse_late"])
        stations_out.append({
            "station": sid,
            "champion": champ,
            "live_rmse": live, "candidate_rmse": cand, "pct_change": pct,
            "n_windows": c["n_late"],
            "verdict": verdict,
            "best_candidate_model": best[0],
            "best_candidate_rmse": best[1]["rmse_late"],
        })

    models_out = []
    for name in drift_report["models"]:
        e_pairs, l_pairs = [], []
        for sid in sorted(drift_report["stations"]):
            c = drift_report["stations"][sid]["concept_drift"][name]
            e_pairs.append((c["rmse_early"], c["n_early"]))
            l_pairs.append((c["rmse_late"], c["n_late"]))
        pe, pl = pooled_rmse(e_pairs), pooled_rmse(l_pairs)
        pct = round(100.0 * (pl - pe) / pe, 2)
        models_out.append({
            "name": name,
            "stage": next(m["stage"] for m in registry["models"]
                          if m["name"] == name),
            "live_rmse_pooled": round(pe, 4),
            "candidate_rmse_pooled": round(pl, 4),
            "pct_change": pct,
            "verdict": "accepted" if pl < pe else "rejected",
        })
    champ_pool = next(m for m in models_out if m["name"] == champ)
    log.append(("Evaluation agent",
                f"Gate rule: a candidate is accepted only if its held-out error "
                f"strictly improves on the live build (same WY2026 windows, "
                f"protocol B retrain vs protocol A live). Daily champion "
                f"{champ}: candidate accepted at {accepted} of "
                f"{len(stations_out)} stations; pooled RMSE "
                f"{champ_pool['live_rmse_pooled']} live vs "
                f"{champ_pool['candidate_rmse_pooled']} candidate "
                f"({champ_pool['pct_change']:+.2f}%)."))
    rej = [m["name"] for m in models_out if m["verdict"] == "rejected"]
    if rej:
        log.append(("Evaluation agent",
                   "Models whose pooled candidate error got worse and are "
                   "rejected as a set: " + ", ".join(rej) + "."))
    return {"champion": champ, "stations": stations_out, "models": models_out,
            "accepted_stations": accepted}


# ---------------------------------------------------------------- drift agent
def drift_agent(drift_report, stations, registry, log):
    champ = registry["champions"]["daily"]
    psi_rows = []
    for sid in stations:
        dd = drift_report["stations"][sid]["data_drift"]
        psi_rows.append({
            "station": sid,
            "worst_feature": dd["worst_feature"],
            "psi": dd["features"][dd["worst_feature"]]["psi"],
            "status": dd["status"],
        })
    over = [r for r in psi_rows if r["psi"] > 0.25]
    worst = max(psi_rows, key=lambda r: r["psi"])

    # monthly held-out error of the live champion, recomputed from chart3d
    test_start = dt.date(2024, 10, 1)   # registry test era WY2025-2026
    test_end = dt.date(2026, 9, 30)
    months = []
    cur = test_start
    while cur <= test_end:
        months.append((cur.year, cur.month))
        cur = dt.date(cur.year + (1 if cur.month == 12 else 0),
                      1 if cur.month == 12 else cur.month + 1, 1)
    acc = {m: [0.0, 0] for m in months}
    for sid in stations:
        d = load_json(ROOT / "chart3d" / f"{sid}.json")
        start = dt.date.fromisoformat(d["start"])
        mi = d["models"].index(champ)
        flow = d["flow"]
        for lead in range(7):
            series = d["pred"][mi][lead]
            for i, v in enumerate(series):
                if v is None:
                    continue
                day = start + dt.timedelta(days=i)
                if day < test_start or day > test_end:
                    continue
                f = flow[i]
                if f is None or f <= 0 or v <= 0:
                    continue
                key = (day.year, day.month)
                e = math.log(v) - math.log(f)
                acc[key][0] += e * e
                acc[key][1] += 1
    monthly = []
    for (y, mo) in months:
        se, cnt = acc[(y, mo)]
        monthly.append({
            "month": f"{y:04d}-{mo:02d}",
            "rmse": round(math.sqrt(se / cnt), 4) if cnt else None,
            "n": cnt,
        })
    valid = [(m["rmse"], m["n"]) for m in monthly if m["rmse"] is not None]
    overall = pooled_rmse(valid)
    trigger = round(overall * TRIGGER_MULT, 4) if overall else None
    flagged = [m["month"] for m in monthly
               if m["rmse"] is not None and trigger is not None
               and m["rmse"] > trigger]
    log.append(("Drift agent",
                f"PSI drift (baseline 2001-2026 vs recent WY2026, baked in "
                f"drift/drift_report.json): {len(over)} of {len(psi_rows)} "
                f"stations above the 0.25 drift threshold, worst "
                f"{worst['station']} at PSI {worst['psi']} on "
                f"{worst['worst_feature']}. Those stations are flagged for "
                f"early retraining."))
    log.append(("Drift agent",
                f"Live {champ} monthly held-out error recomputed from the "
                f"baked chart3d predictions vs observed flow, test era "
                f"WY2025-2026: pooled RMSE {round(overall, 4) if overall else None}, "
                f"early-retrain trigger at {trigger} (x{TRIGGER_MULT}). " +
                (f"Months above trigger: {', '.join(flagged)}."
                 if flagged else
                 "No month crossed the trigger.")))
    return {"psi": psi_rows, "stations_over_threshold": len(over),
            "monthly_error": monthly,
            "test_era_rmse": round(overall, 4) if overall else None,
            "trigger_rmse": trigger, "trigger_multiplier": TRIGGER_MULT,
            "months_over_trigger": flagged}


# --------------------------------------------------------------------- board
def build_board(stations, data_rows, training, evaluation, drift, registry):
    champ = registry["champions"]["daily"]
    champ_ver = next(m["version"] for m in registry["models"]
                     if m["name"] == champ)
    ev = {r["station"]: r for r in evaluation["stations"]}
    psi = {r["station"]: r for r in drift["psi"]}
    art_ok = {}
    for m in training["models"]:
        for sid, ok in m["per_station"].items():
            art_ok.setdefault(sid, []).append(ok)
    board = []
    for sid in stations:
        drow = next(r for r in data_rows if r["station"] == sid)
        erow = ev[sid]
        accepted = erow["verdict"] == "accepted"
        board.append({
            "station": sid,
            "name": drow["name"],
            "stages": {
                "data_check": drow["status"],
                "training": "ready" if all(art_ok.get(sid, [])) else "partial",
                "evaluation": erow["verdict"],
                "approval": "waiting" if accepted else "not_applicable",
                "live": f"{champ} {champ_ver}",
            },
            "current_stage": ("Waiting approval" if accepted
                              else "Live — candidate rejected"),
            "drift_psi": psi[sid]["psi"],
            "drift_status": psi[sid]["status"],
        })
    return board


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Run one agent-orchestrated retraining cycle.")
    ap.add_argument("--ai-dry-run", action="store_true",
                    help="run the AI agent step with its canned sample "
                         "response (no token, no network)")
    ap.add_argument("--skip-ai", action="store_true",
                    help="skip the AI agent step entirely")
    args = ap.parse_args(argv)

    registry = load_json(ROOT / "models" / "registry.json")
    baselines = load_json(ROOT / "models" / "baselines.json")
    drift_report = load_json(ROOT / "drift" / "drift_report.json")
    stations = sorted(p.stem for p in (ROOT / "chart3d").glob("*.json"))

    log = [("Orchestrator",
            f"Cycle started. Scope: {len(stations)} stations, "
            f"{len(registry['models'])} registered models, dataset "
            f"{registry['dataset']['window']} (all models trained on all "
            f"data combined — USGS + weather + NRCS soil + SNOTEL snow). "
            f"Promotion to production is a human decision; this cycle "
            f"prepares candidates only.")]

    # chart3d baked-forecast presence per station/model (for training agent)
    chart3d_models = {}
    for sid in stations:
        d = load_json(ROOT / "chart3d" / f"{sid}.json")
        chart3d_models[sid] = {}
        for mi, name in enumerate(d["models"]):
            chart3d_models[sid][name] = any(
                v is not None for lead in d["pred"][mi] for v in lead)

    data_rows, feed_totals = data_agent(stations, log)
    training = training_agent(registry, baselines, stations,
                              chart3d_models, log)
    evaluation = evaluation_agent(drift_report, registry, log)
    drift = drift_agent(drift_report, stations, registry, log)
    board = build_board(stations, data_rows, training, evaluation,
                        drift, registry)

    # ---- swap advisor (rule based): is the live champion the right
    # model at each station? Runs before the AI steps so both the AI
    # agent and the dedicated AI swap review can see its output.
    names = {r["station"]: r["name"] for r in data_rows}
    if swap_advisor is not None:
        swap = swap_advisor.analyse_swaps(drift_report, registry,
                                          stations, names, log)
    else:
        swap = {"champion": registry["champions"]["daily"],
                "stations": [], "summary": {},
                "ai_agent": None}
        log.append(("Swap advisor",
                    "Skipped: orchestration/swap_advisor.py could not "
                    "be imported."))

    waiting = [b["station"] for b in board
               if b["stages"]["approval"] == "waiting"]

    # ---- AI agent step (LLM, advisory only) — runs after the four
    # rule-based agents and reads their structured outputs. It can
    # never override the gate and never promotes anything.
    data_section = {"stations": data_rows, "feed_totals": feed_totals,
                    "thresholds": {"coverage_ok_pct": COV_OK,
                                   "coverage_watch_pct": COV_WATCH,
                                   "lag_ok_days": LAG_OK_DAYS}}
    status_so_far = {
        "cycle": {"dataset": registry["dataset"],
                  "champions": registry["champions"],
                  "stations_waiting_approval": waiting},
        "data_agent": data_section,
        "training_agent": training,
        "evaluation_agent": evaluation,
        "drift_agent": drift,
        "swap_advisor": swap,
        "board": board,
    }
    if args.skip_ai or llm_agent is None:
        reason = ("--skip-ai was passed" if args.skip_ai else
                  "orchestration/llm_agent.py could not be imported")
        ai_result = {
            "advisory_only": True, "status": "skipped",
            "backend": None, "transport": None, "generation_seconds": None,
            "model": None, "endpoint": None, "dry_run": False,
            "overall_recommendation": None, "rationale": None,
            "stations": [], "constraint_adjustments": [],
            "gate_constraint": ("The strict improvement gate result "
                                "stands; promotion requires human "
                                "approval."),
            "error": f"AI agent step skipped: {reason}.",
        }
        log.append(("AI agent", ai_result["error"]))
    else:
        ai_result = llm_agent.run_ai_agent(
            status_so_far, dry_run=args.ai_dry_run, log=log)

    # ---- AI swap review (LLM, advisory only): reviews the swap
    # advisor's candidates and returns a verdict per candidate. It
    # cannot change anything live; a swap needs human approval.
    if args.skip_ai or llm_agent is None:
        reason = ("--skip-ai was passed" if args.skip_ai else
                  "orchestration/llm_agent.py could not be imported")
        swap["ai_agent"] = {
            "advisory_only": True, "status": "skipped",
            "backend": None, "transport": None,
            "generation_seconds": None, "model": None, "endpoint": None,
            "dry_run": False, "overall_recommendation": None,
            "verdicts": [], "constraint_adjustments": [],
            "gate_constraint": (
                "A swap is only ever a suggestion; nothing changes "
                "live without human approval."),
            "error": f"AI swap review skipped: {reason}.",
        }
        log.append(("AI swap review", swap["ai_agent"]["error"]))
    else:
        swap["ai_agent"] = llm_agent.run_swap_agent(
            status_so_far, dry_run=args.ai_dry_run, log=log)

    log.append(("Orchestrator",
                f"Cycle complete. {len(waiting)} station candidate(s) passed "
                f"the evaluation gate and are listed as Waiting on you. "
                f"Nothing was promoted, no page or model on production was "
                f"touched."))

    out = {
        "schema": 1,
        "generated_at": dt.datetime.now(dt.timezone.utc)
                        .strftime("%Y-%m-%dT%H:%M:%SZ"),
        "repo": "saurabhkulkarni77/hydrotwin-site",
        "branch": "dev",
        "cycle": {
            "kind": "agent-orchestrated retraining cycle (v1)",
            "scope": ("validates data, artifacts and the protocol-B retrain "
                      "candidate baked in this repo; heavy training runs in "
                      "hydrotwin-models"),
            "dataset": registry["dataset"],
            "champions": registry["champions"],
            "stations_waiting_approval": waiting,
        },
        "data_agent": data_section,
        "training_agent": training,
        "evaluation_agent": evaluation,
        "drift_agent": drift,
        "ai_agent": ai_result,
        "swap_advisor": swap,
        "board": board,
        "log": [{"agent": a, "text": t} for a, t in log],
    }
    OUT.write_text(json.dumps(out, indent=1), encoding="utf-8")
    print(f"wrote {OUT} ({OUT.stat().st_size} bytes)")
    print(f"stations waiting approval: {waiting}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Render retraining.html from retraining-status.json.

Follows the same pattern as monitor/gen_page.py -> mlops.html: the page
is fully pre-rendered from the JSON snapshot produced by
orchestration/run_cycle.py, so what you see is exactly what the last
cycle computed. Run after run_cycle.py:

    python3 orchestration/gen_page.py
"""
import html
import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent

CSS = """
html,body{margin:0;background:#0E1A24;font-family:Arial,sans-serif;color:#E6EDF5}
a{color:#8FC1F2}
header,main,footer{max-width:1060px;margin:0 auto;padding:0 16px}
header{padding-top:20px}
.back{font-size:13px;text-decoration:none}
h1{color:#fff;font-size:24px;margin:8px 0 4px}
h2{color:#8FC1F2;font-size:17px;margin:0 0 10px}
.sub{color:#BFD9F5;font-size:14px;line-height:1.5;margin:4px 0}
.muted{color:#9FB3C8;font-size:13px;line-height:1.5}
section{background:rgba(12,18,28,.9);border:1px solid rgba(143,193,242,.25);border-radius:10px;padding:16px 18px;margin:16px 0;overflow-x:auto}
table{width:100%;border-collapse:collapse;font-size:13.5px;line-height:1.45}
th{color:#9FB3C8;text-align:left;font-weight:600;padding:6px 8px;border-bottom:1px solid rgba(143,193,242,.35);white-space:nowrap}
td{padding:6px 8px;border-bottom:1px solid rgba(140,190,240,.15);vertical-align:top}
tr:last-child td{border-bottom:none}
.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.pill{display:inline-block;padding:1px 9px;border-radius:9px;font-size:12px;font-weight:bold;white-space:nowrap}
.ok{background:#2e9e5b;color:#fff}
.warn{background:#d9930d;color:#14100a}
.bad{background:#d64545;color:#fff}
.prod{background:#2b7fd9;color:#fff}
.cand{background:#5b7186;color:#fff}
.neut{background:#3c4c5c;color:#E6EDF5}
.banner{border-radius:10px;padding:10px 14px;margin:12px 0;font-size:13.5px;line-height:1.45}
.banner.warnb{background:rgba(217,147,13,.18);border:1px solid #d9930d;color:#F5D9A0}
.banner.infob{background:rgba(43,127,217,.15);border:1px solid #2b7fd9;color:#CFE6FB}
.kv{font-size:14px;line-height:1.6;margin:2px 0}
.kv b{color:#fff}
footer{padding-bottom:26px}
code{color:#BFD9F5;font-size:12.5px}
.board{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:12px}
.card{border:1px solid rgba(143,193,242,.25);border-radius:10px;padding:12px 14px;background:rgba(20,32,46,.6)}
.card h3{margin:0 0 2px;font-size:14.5px;color:#fff}
.card .sid{color:#9FB3C8;font-size:12.5px;margin-bottom:8px}
.stages{display:flex;flex-wrap:wrap;gap:5px;align-items:center;margin:6px 0}
.stages .arr{color:#5b7186;font-size:12px}
.stage{font-size:11.5px;padding:2px 8px;border-radius:9px;background:#3c4c5c;color:#E6EDF5;white-space:nowrap}
.stage.done{background:#2e9e5b;color:#fff}
.stage.warnst{background:#d9930d;color:#14100a}
.stage.badst{background:#d64545;color:#fff}
.stage.waitst{background:#2b7fd9;color:#fff}
.card .cur{font-size:13px;margin-top:6px}
.logagent{white-space:nowrap}
svg text{fill:#9FB3C8;font-size:11px}
"""

STATUS_PILL = {
    "ok": ("ok", "ok"), "watch": ("warn", "watch"), "gap": ("bad", "gap"),
    "missing": ("bad", "missing"), "not_instrumented": ("neut", "not instrumented"),
    "drift": ("bad", "drift"), "stable": ("ok", "stable"),
    "accepted": ("ok", "accepted"), "rejected": ("bad", "rejected"),
    "ready": ("ok", "ready"), "partial": ("warn", "partial"),
    "waiting": ("waitst", "waiting"),
    "promote": ("ok", "promote"), "keep live": ("neut", "keep live"),
    "retrain": ("warn", "retrain"), "investigate": ("bad", "investigate"),
    "suggest swap": ("ok", "suggest swap"),
    "keep current": ("neut", "keep current"),
    "needs a retrain-cycle test": ("warn", "retrain-cycle test"),
    "swap candidate": ("prod", "swap candidate"),
}


def pill(status, label=None):
    cls, default = STATUS_PILL.get(status, ("neut", status))
    return f'<span class="pill {cls}">{html.escape(label or default)}</span>'


def stage_chip(label, state):
    cls = {"done": "done", "warn": "warnst", "bad": "badst",
           "wait": "waitst", "na": ""}.get(state, "")
    return f'<span class="stage {cls}">{html.escape(label)}</span>'


def fmt(x, nd=4):
    return f"{x:.{nd}f}" if isinstance(x, (int, float)) else "—"


def drift_chart(drift):
    monthly = [m for m in drift["monthly_error"] if m["rmse"] is not None]
    if not monthly:
        return '<p class="muted">No monthly error series could be computed.</p>'
    W, H = 1020, 250
    ml, mr, mt, mb = 46, 12, 14, 30
    iw, ih = W - ml - mr, H - mt - mb
    trigger = drift["trigger_rmse"] or 0
    ymax = max([m["rmse"] for m in monthly] + [trigger]) * 1.15
    n = len(monthly)

    def X(i):
        return ml + (iw * i / (n - 1) if n > 1 else iw / 2)

    def Y(v):
        return mt + ih - ih * v / ymax

    pts = " ".join(f"{X(i):.1f},{Y(m['rmse']):.1f}"
                   for i, m in enumerate(monthly))
    out = [f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" '
           f'aria-label="Monthly held-out RMSE of the live champion">']
    for frac in (0.0, 0.5, 1.0):
        v = ymax * frac
        out.append(f'<line x1="{ml}" y1="{Y(v):.1f}" x2="{W - mr}" '
                   f'y2="{Y(v):.1f}" stroke="rgba(143,193,242,.18)"/>')
        out.append(f'<text x="{ml - 6}" y="{Y(v) + 4:.1f}" '
                   f'text-anchor="end">{v:.2f}</text>')
    if trigger:
        out.append(f'<line x1="{ml}" y1="{Y(trigger):.1f}" x2="{W - mr}" '
                   f'y2="{Y(trigger):.1f}" stroke="#d9930d" '
                   f'stroke-dasharray="6 4" stroke-width="1.5"/>')
        out.append(f'<text x="{W - mr}" y="{Y(trigger) - 6:.1f}" '
                   f'text-anchor="end" fill="#F5D9A0">early-retrain trigger '
                   f'{trigger:.4f}</text>')
    out.append(f'<polyline points="{pts}" fill="none" stroke="#8FC1F2" '
               f'stroke-width="2"/>')
    flagged = set(drift["months_over_trigger"])
    for i, m in enumerate(monthly):
        color = "#d64545" if m["month"] in flagged else "#8FC1F2"
        out.append(f'<circle cx="{X(i):.1f}" cy="{Y(m["rmse"]):.1f}" r="3" '
                   f'fill="{color}"><title>{m["month"]}: RMSE '
                   f'{m["rmse"]:.4f} (n={m["n"]})</title></circle>')
        if i % 3 == 0 or i == n - 1:
            out.append(f'<text x="{X(i):.1f}" y="{H - 8}" '
                       f'text-anchor="middle">{m["month"]}</text>')
    out.append("</svg>")
    return "".join(out)


def main():
    s = json.loads((ROOT / "retraining-status.json").read_text(encoding="utf-8"))
    gen = s["generated_at"]
    cyc = s["cycle"]
    ev = s["evaluation_agent"]
    tr = s["training_agent"]
    dr = s["drift_agent"]
    da = s["data_agent"]
    champ = cyc["champions"]["daily"]
    waiting = cyc["stations_waiting_approval"]
    name_of = {b["station"]: b["name"] for b in s["board"]}

    parts = []
    parts.append(f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>HydroTwin · Agent-orchestrated retraining</title>
<style>{CSS}</style>
</head><body>
<header>
<a class="back" href="index.html">&larr; HydroTwin map</a>
<h1>Agent-orchestrated retraining</h1>
<p class="sub">One orchestrator runs a retraining cycle through four worker
steps: a <b>Data agent</b> that checks every feed for freshness and gaps, a
<b>Training agent</b> that validates model artifacts and assembles the retrain
candidate, an <b>Evaluation agent</b> that gates the candidate against the live
build on held-out data, and a <b>Drift agent</b> that watches live error and
flags early retrains. After those four, an <b>AI agent</b> — a large language
model — reads their combined evidence and adds an advisory recommendation
(see its own section below; it decides nothing). A <b>Swap advisor</b> then
checks whether the live champion is even the right model at each station,
and the AI agent reviews its swap candidates (last section below). This page is pre-rendered from
<a href="retraining-status.json"><code>retraining-status.json</code></a>,
computed by <code>orchestration/run_cycle.py</code> from this repo's own
data — every number below was recomputed by the latest cycle run.</p>
<p class="muted" id="gen" data-generated-at="{gen}">Cycle run {gen.replace('T', ' ')} UTC · branch dev · data file retraining-status.json</p>
<div class="banner warnb" id="stale" hidden></div>
<div class="banner infob"><b>What this cycle is, honestly:</b> heavy training
runs in the separate <code>hydrotwin-models</code> repo. This cycle validates
what lives here — feed coverage, artifact completeness, the registry gate —
and evaluates the retrain candidate that is baked in this repo: the
<b>protocol-B retrain</b> (trained through 2024-09-30) against the <b>live
protocol-A build</b> (trained through 2023-09-30, the registry's production
build), both scored on the same untouched WY2026 windows in
<code>drift/drift_report.json</code>. Nothing on this page promotes anything;
production changes only by a human dev &rarr; main decision.</div>
</header>
<main>
""")

    # ---- cycle summary
    parts.append(f"""<section id="sec-summary"><h2>Cycle summary</h2>
<p class="kv">Dataset <b>{html.escape(cyc['dataset']['window'])}</b> · all models trained on all data combined · test era <b>{html.escape(cyc['dataset']['test'])}</b></p>
<p class="kv">Daily champion <b>{html.escape(champ)}</b> · weekly champion <b>{html.escape(cyc['champions']['weekly'])}</b></p>
<p class="kv">Candidate accepted at <b>{ev['accepted_stations']} of {len(ev['stations'])} stations</b> · stations waiting on approval: <b>{len(waiting)}</b> · stations over the PSI drift threshold: <b>{dr['stations_over_threshold']} of {len(dr['psi'])}</b> · months over the error trigger: <b>{len(dr['months_over_trigger'])}</b></p>
</section>
""")

    # ---- pipeline board
    cards = []
    for b in s["board"]:
        st = b["stages"]
        data_cls = {"ok": "done", "watch": "warn", "gap": "bad",
                    "missing": "bad"}.get(st["data_check"], "")
        train_cls = "done" if st["training"] == "ready" else "warn"
        eval_cls = "done" if st["evaluation"] == "accepted" else "bad"
        appr_cls = "wait" if st["approval"] == "waiting" else "na"
        appr_label = ("Waiting approval" if st["approval"] == "waiting"
                      else "Approval n/a")
        chips = (stage_chip("1 · Data check", data_cls) +
                 '<span class="arr">&rarr;</span>' +
                 stage_chip("2 · Training", train_cls) +
                 '<span class="arr">&rarr;</span>' +
                 stage_chip("3 · Evaluation", eval_cls) +
                 '<span class="arr">&rarr;</span>' +
                 stage_chip("4 · " + appr_label, appr_cls) +
                 '<span class="arr">&rarr;</span>' +
                 stage_chip("Live: " + st["live"], ""))
        cards.append(f"""<div class="card"><h3>{html.escape(b['name'])}</h3>
<div class="sid">USGS {b['station']} · drift PSI {b['drift_psi']} ({html.escape(b['drift_status'])})</div>
<div class="stages">{chips}</div>
<div class="cur">Current stage: <b>{html.escape(b['current_stage'])}</b></div></div>""")
    parts.append(f"""<section id="sec-board"><h2>Pipeline board</h2>
<p class="muted">Each station's candidate moves through the four stages. A station
reaches "Waiting approval" only when its retrained candidate beat the live build
at that station; otherwise the live build stays and the candidate is rejected.</p>
<div class="board">{''.join(cards)}</div>
</section>
""")

    # ---- agent log
    rows = "".join(
        f'<tr><td class="logagent">{pill("prod" if e["agent"] == "Orchestrator" else "cand", e["agent"])}</td>'
        f'<td>{html.escape(e["text"])}</td></tr>' for e in s["log"])
    parts.append(f"""<section id="sec-log"><h2>Agent log</h2>
<table><thead><tr><th>Agent</th><th>What it did / decided</th></tr></thead>
<tbody>{rows}</tbody></table>
</section>
""")

    # ---- evaluation results
    srows = ""
    for r in ev["stations"]:
        srows += (f'<tr><td><b>{html.escape(name_of[r["station"]])}</b><br>'
                  f'<span class="muted">USGS {r["station"]}</span></td>'
                  f'<td class="num">{fmt(r["live_rmse"])}</td>'
                  f'<td class="num">{fmt(r["candidate_rmse"])}</td>'
                  f'<td class="num">{r["pct_change"]:+.2f}%</td>'
                  f'<td class="num">{r["n_windows"]}</td>'
                  f'<td>{pill(r["verdict"])}</td>'
                  f'<td>{html.escape(r["best_candidate_model"])} '
                  f'({fmt(r["best_candidate_rmse"])})</td></tr>')
    mrows = ""
    for m in ev["models"]:
        mrows += (f'<tr><td><b>{html.escape(m["name"])}</b></td>'
                  f'<td>{pill("prod" if m["stage"] == "production" else "cand", m["stage"])}</td>'
                  f'<td class="num">{fmt(m["live_rmse_pooled"])}</td>'
                  f'<td class="num">{fmt(m["candidate_rmse_pooled"])}</td>'
                  f'<td class="num">{m["pct_change"]:+.2f}%</td>'
                  f'<td>{pill(m["verdict"])}</td></tr>')
    parts.append(f"""<section id="sec-eval"><h2>Evaluation — live vs retrained candidate</h2>
<p class="muted">Held-out log-flow RMSE on the same untouched WY2026 windows
(drift/drift_report.json concept-drift bake). Live = protocol A (train &le;
2023-09-30). Candidate = protocol B retrain (train &le; 2024-09-30). The gate
accepts a candidate only when its error strictly improves.</p>
<h2 style="margin-top:14px">Daily champion {html.escape(champ)} — per station</h2>
<table><thead><tr><th>Station</th><th class="num">Live RMSE</th><th class="num">Candidate RMSE</th><th class="num">Change</th><th class="num">Windows</th><th>Verdict</th><th>Best candidate at station</th></tr></thead>
<tbody>{srows}</tbody></table>
<h2 style="margin-top:14px">All models — pooled across stations</h2>
<table><thead><tr><th>Model</th><th>Stage</th><th class="num">Live RMSE</th><th class="num">Candidate RMSE</th><th class="num">Change</th><th>Verdict</th></tr></thead>
<tbody>{mrows}</tbody></table>
</section>
""")

    # ---- drift
    prows = ""
    for r in dr["psi"]:
        flag = (' <span class="pill warn">early retrain flagged</span>'
                if r["psi"] > 0.25 else "")
        prows += (f'<tr><td><b>{html.escape(name_of[r["station"]])}</b><br>'
                  f'<span class="muted">USGS {r["station"]}</span></td>'
                  f'<td>{html.escape(r["worst_feature"])}</td>'
                  f'<td class="num">{fmt(r["psi"])}</td>'
                  f'<td>{pill(r["status"])}{flag}</td></tr>')
    parts.append(f"""<section id="sec-drift"><h2>Drift watch</h2>
<p class="kv">Live {html.escape(champ)} held-out error by month, recomputed from the baked
chart3d predictions vs observed flow (test era WY2025-2026, pooled across
stations, natural-log RMSE). Pooled test-era RMSE <b>{fmt(dr['test_era_rmse'])}</b>;
the early-retrain trigger sits at <b>{fmt(dr['trigger_rmse'])}</b>
(&times;{dr['trigger_multiplier']}).</p>
{drift_chart(dr)}
<h2 style="margin-top:14px">Data drift (PSI, recent WY2026 vs 2001-2026 baseline)</h2>
<table><thead><tr><th>Station</th><th>Worst feature</th><th class="num">PSI</th><th>Status</th></tr></thead>
<tbody>{prows}</tbody></table>
<p class="muted">Project convention: PSI &lt; 0.10 stable, 0.10-0.25 watch, &gt; 0.25 drift.</p>
</section>
""")

    # ---- data checks
    drows = ""
    feed_keys = [("usgs_flow", "USGS flow"), ("weather", "Weather"),
                 ("nrcs_soil", "NRCS soil"), ("snotel_swe", "SNOTEL SWE")]
    for r in da["stations"]:
        cells = ""
        for key, _label in feed_keys:
            f = r["feeds"][key]
            if f["status"] == "not_instrumented":
                cells += '<td class="num">—</td>'
            else:
                cells += (f'<td class="num">{f["coverage_pct"]:.2f}% '
                          f'{pill(f["status"])}</td>')
        drows += (f'<tr><td><b>{html.escape(r["name"])}</b><br>'
                  f'<span class="muted">USGS {r["station"]}</span></td>'
                  f'{cells}<td>{pill(r["status"])}</td></tr>')
    parts.append(f"""<section id="sec-data"><h2>Data checks</h2>
<p class="muted">Coverage of the baked daily axis {da['stations'][0]['axis']['start']} to
{da['stations'][0]['axis']['end']} ({da['stations'][0]['axis']['days']} days), recomputed from
chart3d/&lt;station&gt;.json. A feed is ok at &ge; {da['thresholds']['coverage_ok_pct']}%
coverage with the last observation within {da['thresholds']['lag_ok_days']} days of the axis
end; watch at &ge; {da['thresholds']['coverage_watch_pct']}%; below that, gap.</p>
<table><thead><tr><th>Station</th><th class="num">USGS flow</th><th class="num">Weather</th><th class="num">NRCS soil</th><th class="num">SNOTEL SWE</th><th>Station verdict</th></tr></thead>
<tbody>{drows}</tbody></table>
</section>
""")

    # ---- training / artifacts
    trows = ""
    for m in tr["models"]:
        if m.get("artifact_layout") == "shared":
            detail = "shared set: " + ", ".join(m["shared_artifacts"])
        elif m.get("dir_coverage"):
            detail = " · ".join(f"{d} {c}/{m['stations_total']}"
                                 for d, c in m["dir_coverage"].items())
        else:
            detail = "baked forecasts in chart3d"
        trows += (f'<tr><td><b>{html.escape(m["name"])}</b></td>'
                  f'<td>{pill("prod" if m["stage"] == "production" else "cand", m["stage"])}</td>'
                  f'<td>{html.escape(m["artifact_kind"])}</td>'
                  f'<td class="num">{m["stations_with_artifacts"]}/{m["stations_total"]}</td>'
                  f'<td class="muted">{html.escape(detail)}</td></tr>')
    gate_cls = "ok" if tr["gate"]["exit_code"] == 0 else "bad"
    gate_txt = "PASS" if tr["gate"]["exit_code"] == 0 else "FAIL"
    parts.append(f"""<section id="sec-training"><h2>Training — artifact validation &amp; registry gate</h2>
<p class="kv">Artifact slots filled: <b>{tr['artifact_files_found']} of {tr['artifact_files_expected']}</b> (inventory source: {html.escape(tr['tree_source'])}) · registry gate (models/gate.py, run by this cycle): <span class="pill {gate_cls}">{gate_txt}</span></p>
<table><thead><tr><th>Model</th><th>Stage</th><th>Artifacts</th><th class="num">Stations covered</th><th>Where the files live</th></tr></thead>
<tbody>{trows}</tbody></table>
</section>
""")

    # ---- approval
    if waiting:
        wrows = ""
        evmap = {r["station"]: r for r in ev["stations"]}
        for sid in waiting:
            r = evmap[sid]
            wrows += (f'<tr><td><b>{html.escape(name_of[sid])}</b><br>'
                      f'<span class="muted">USGS {sid}</span></td>'
                      f'<td class="num">{fmt(r["live_rmse"])}</td>'
                      f'<td class="num">{fmt(r["candidate_rmse"])}</td>'
                      f'<td class="num">{r["pct_change"]:+.2f}%</td>'
                      f'<td>{pill("waiting", "Waiting on you")}</td></tr>')
        approval_body = f"""<table><thead><tr><th>Station</th><th class="num">Live RMSE</th><th class="num">Candidate RMSE</th><th class="num">Change</th><th>State</th></tr></thead>
<tbody>{wrows}</tbody></table>"""
    else:
        approval_body = ('<p class="kv">No candidate passed the gate this '
                         'cycle, so nothing is waiting on approval.</p>')
    parts.append(f"""<section id="sec-approval"><h2>Approval — waiting on you</h2>
{approval_body}
<p class="muted">These are per-station candidates for the daily champion
{html.escape(champ)} whose retrained error improved on held-out data. Note the pooled
picture in the evaluation table: across all stations the {html.escape(champ)} candidate
is not an improvement, so a blanket promotion is not recommended by this cycle.
Either way, this page cannot promote anything — promotion is a human decision
(dev &rarr; main), taken outside this page.</p>
</section>
""")

    # ---- AI agent (LLM, advisory only) — kept separate from the
    # rule-based results above on purpose: it recommends, it never
    # decides, and it cannot override the gate.
    ai = s.get("ai_agent")
    if not ai:
        ai_body = ('<p class="kv">This snapshot predates the AI agent '
                   'step — no AI recommendation was recorded for this '
                   'cycle.</p>')
    elif ai.get("status") in ("ok", "dry_run"):
        arows = ""
        for r in ai.get("stations", []):
            arows += (f'<tr><td><b>{html.escape(r["name"])}</b><br>'
                      f'<span class="muted">USGS {r["station"]}</span></td>'
                      f'<td>{pill(r["recommendation"])}</td>'
                      f'<td>{pill(r["gate_verdict"])}</td>'
                      f'<td>{html.escape(r["reason"])}</td></tr>')
        adj = ""
        if ai.get("constraint_adjustments"):
            items = "".join(f'<li>{html.escape(a)}</li>'
                            for a in ai["constraint_adjustments"])
            adj = (f'<p class="kv"><b>Constraint adjustments applied:</b></p>'
                   f'<ul>{items}</ul>')
        dry = (' <span class="pill warn">dry run — canned sample, no model '
               'was called</span>' if ai.get("dry_run") else "")
        if ai.get("backend") == "llama-local":
            via = " run locally with llama.cpp"
        elif ai.get("backend") == "github-models":
            via = " via the GitHub Models endpoint"
        else:
            via = ""
        ai_body = f"""<p class="kv">Model <b>{html.escape(str(ai.get('model')))}</b>{via}{dry}</p>
<p class="kv">Overall recommendation: <b>{html.escape(ai.get('overall_recommendation') or '')}</b></p>
<p class="kv">{html.escape(ai.get('rationale') or '')}</p>
{adj}
<table><thead><tr><th>Station</th><th>AI recommendation</th><th>Gate verdict (stands)</th><th>AI reason</th></tr></thead>
<tbody>{arows}</tbody></table>"""
    else:
        ai_body = (f'<p class="kv">No AI recommendation this cycle '
                   f'(status: {html.escape(str(ai.get("status")))}).</p>'
                   f'<p class="muted">{html.escape(ai.get("error") or "")}</p>')
    parts.append(f"""<section id="sec-ai"><h2>AI agent — advisory recommendation</h2>
<div class="banner warnb"><b>Advisory only.</b> This section is written by a
large language model ({html.escape(str((ai or {}).get('model') or 'not run'))})
that read the four rule-based agents' evidence for this cycle. It is kept
separate from their results above because it decides nothing: the strict
improvement gate verdicts stand exactly as the Evaluation agent computed
them, the AI cannot override them, and nothing promotes without human
approval on this page.</div>
{ai_body}
</section>
""")

    # ---- model swap suggestions: rule-based swap advisor numbers
    # plus the AI agent's advisory verdict per candidate. A swap is a
    # suggestion only; nothing changes live without human approval.
    sw = s.get("swap_advisor")
    if not sw:
        swap_body = ('<p class="kv">This snapshot predates the swap '
                     'advisor — no swap analysis was recorded for '
                     'this cycle.</p>')
    else:
        sai = sw.get("ai_agent") or {}
        verdicts = {v["station"]: v for v in sai.get("verdicts", [])}
        swrows = ""
        for r in sw["stations"]:
            if r.get("data_status") != "ok":
                swrows += (
                    f'<tr><td><b>{html.escape(r["name"])}</b><br>'
                    f'<span class="muted">USGS {r["station"]}</span></td>'
                    f'<td colspan="6" class="muted">Per-model held-out '
                    f'errors are not baked for this station, so no '
                    f'swap comparison could be computed.</td></tr>')
                continue
            cand = (' ' + pill("swap candidate")
                    if r["has_candidate"] else "")
            cross = ("also beats the champion on the candidate build"
                     if r["alternative_wins_on_candidate_build"]
                     else "champion retakes the lead on the candidate build")
            v = verdicts.get(r["station"])
            if v:
                vcell = (f'{pill(v["verdict"])}<br>'
                         f'<span class="muted">{html.escape(v["reason"])}</span>')
            elif r["has_candidate"]:
                vcell = '<span class="muted">no AI verdict recorded</span>'
            else:
                vcell = '<span class="muted">—</span>'
            swrows += (
                f'<tr><td><b>{html.escape(r["name"])}</b><br>'
                f'<span class="muted">USGS {r["station"]}</span>{cand}</td>'
                f'<td>{html.escape(r["current_model"])}<br>'
                f'<span class="num">{fmt(r["champion_live_rmse"])}</span></td>'
                f'<td>{html.escape(r["best_alternative_model"])}<br>'
                f'<span class="num">{fmt(r["alternative_live_rmse"])}</span></td>'
                f'<td class="num">{r["margin_pct"]:+.2f}%</td>'
                f'<td>{html.escape(r["best_alternative_model"])} '
                f'{fmt(r["alternative_candidate_rmse"])} vs '
                f'{html.escape(r["current_model"])} '
                f'{fmt(r["champion_candidate_rmse"])}<br>'
                f'<span class="muted">{cross}</span></td>'
                f'<td>{vcell}</td></tr>')
        summ = sw.get("summary", {})
        if sai.get("status") in ("ok", "dry_run"):
            dry = (' <span class="pill warn">dry run — canned sample, '
                   'no model was called</span>' if sai.get("dry_run")
                   else "")
            adj = ""
            if sai.get("constraint_adjustments"):
                items = "".join(
                    f'<li>{html.escape(a)}</li>'
                    for a in sai["constraint_adjustments"])
                adj = ('<p class="kv"><b>Constraint adjustments '
                       f'applied:</b></p><ul>{items}</ul>')
            ai_swap = (
                f'<p class="kv">AI review by <b>'
                f'{html.escape(str(sai.get("model")))}</b>{dry}: '
                f'{html.escape(sai.get("overall_recommendation") or "")}</p>'
                f'{adj}')
        elif sai.get("status") == "no_candidates":
            ai_swap = ('<p class="kv">No swap candidates this cycle, '
                       'so the AI swap review had nothing to review.</p>')
        elif sai:
            ai_swap = (
                f'<p class="kv">No AI swap verdicts this cycle '
                f'(status: {html.escape(str(sai.get("status")))}).</p>'
                f'<p class="muted">{html.escape(sai.get("error") or "")}</p>')
        else:
            ai_swap = ('<p class="kv">No AI swap review was recorded '
                       'for this cycle.</p>')
        swap_body = f"""<p class="muted">The Evaluation agent above asks whether
retraining the SAME champion helped. The swap advisor asks whether the
champion is the right model at each station at all: it compares the live
champion {html.escape(sw['champion'])}'s held-out error on the LIVE build
(protocol A) against every other roster model's at the same station, on the
same untouched WY2026 windows (drift/drift_report.json concept-drift bake).
A station is a swap candidate when another model beats the champion there
by at least {sw['margin_threshold_pct']:.1f}%. This cycle: <b>{summ.get('swap_candidates', 0)}
candidate(s)</b> of {summ.get('stations_checked', 0)} stations; the champion is
already best at {summ.get('champion_best_on_live_build', 0)}; another model leads
inside the margin at {summ.get('within_margin', 0)}.</p>
{ai_swap}
<table><thead><tr><th>Station</th><th>Live model — live RMSE</th><th>Best alternative — live RMSE</th><th class="num">Margin</th><th>On the candidate build (protocol B)</th><th>AI verdict</th></tr></thead>
<tbody>{swrows}</tbody></table>"""
    parts.append(f"""<section id="sec-swaps"><h2>Model swap suggestions</h2>
<div class="banner warnb"><b>Suggestions only.</b> A "suggest swap" verdict
means the numbers favour a different roster model at that station — it
changes nothing. The AI may only say "suggest swap" where the suggested
model's held-out error actually beats the live champion's in the data
above (re-checked in code), and any real swap is a human decision, taken
outside this page, exactly like promotion.</div>
{swap_body}
</section>
""")

    parts.append(f"""</main>
<footer>
<p class="muted">Generated by <code>orchestration/run_cycle.py</code> +
<code>orchestration/gen_page.py</code> from models/registry.json,
models/baselines.json, drift/drift_report.json and the chart3d/ station
bakes. See <a href="mlops.html">MLOps status</a> for the wider pipeline and
<a href="https://github.com/saurabhkulkarni77/hydrotwin-site/blob/dev/orchestration/README.md">orchestration/README.md</a>
for the design.</p>
</footer>
<script>
(function(){{var el=document.getElementById('gen');var t=Date.parse(el.dataset.generatedAt);
if(!isNaN(t)&&Date.now()-t>14*864e5){{var b=document.getElementById('stale');
b.hidden=false;b.textContent='This snapshot is more than 14 days old — the cycle has not been re-run recently.';}}}})();
</script>
</body></html>
""")

    out = ROOT / "retraining.html"
    out.write_text("".join(parts), encoding="utf-8")
    print(f"wrote {out} ({out.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

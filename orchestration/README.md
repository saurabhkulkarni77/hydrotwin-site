# Agent-orchestrated retraining — v1 (dev branch)

A single orchestrator runs a retraining cycle through four worker steps
("agents") and publishes the result as a page on the dev site:
[`retraining.html`](../retraining.html), pre-rendered from
[`retraining-status.json`](../retraining-status.json) — the same
snapshot pattern as `mlops.html` / `mlops-status.json`.

## The cycle

| Step | What it actually does in this repo |
|---|---|
| **Orchestrator** | Runs the four steps in order, assembles the pipeline board, and closes the cycle. It never promotes anything. |
| **1 · Data agent** | Recomputes coverage, longest gap, last-observation date and lag for every feed baked into `chart3d/<station>.json`: USGS flow, weather (precip + tmean), NRCS SCAN soil moisture, SNOTEL snow water equivalent. Thresholds: ok ≥ 99.5% coverage and lag ≤ 7 days; watch ≥ 95%; below that, gap. |
| **2 · Training agent** | Validates that every registered model's artifacts are present in the repo tree (`onnx*/`, `params*/` per station; baked forecasts for the classical models; a shared artifact set for GCN), runs the structural registry checks and the real `models/gate.py`, and assembles the retrain candidate set. |
| **3 · Evaluation agent** | The gatekeeper. Compares the candidate against the live build per station and pooled, on held-out data. A candidate is accepted only if its error **strictly improves**; any worsening is rejected. Accepted candidates are listed as *Waiting on you* — promotion stays a human dev → main decision. |
| **4 · Drift agent** | Reads the baked PSI drift results (`drift/drift_report.json`) and flags stations above PSI 0.25 for early retraining; recomputes the live daily champion's monthly held-out error from the baked `chart3d` predictions vs observed flow over the test era and flags months above the trigger (test-era pooled RMSE × 1.25). |

## What the candidate is (honest scope)

Heavy training does **not** run in this repo — it lives in
`hydrotwin-models` (see `retrain/README.md`). The candidate this cycle
evaluates is the retrain comparison already baked into this repo by the
project's drift pipeline:

* **Live** = protocol A: trained through 2023-09-30 — the registry's
  production build (train WY2002–2023).
* **Candidate** = protocol B: retrained through 2024-09-30.
* Both are scored on the **same untouched WY2026 windows**
  (`drift/drift_report.json`, `concept_drift`), so the comparison is a
  genuine held-out retrain evaluation, recomputed and pooled by the
  Evaluation agent at cycle time — not a hand-written table.

Everything the page shows is computed by the cycle run from repo files
(`models/registry.json`, `models/baselines.json`,
`drift/drift_report.json`, `chart3d/*.json`, and the git tree). No
displayed number is hardcoded in the generator.

## Running it

```bash
python3 orchestration/run_cycle.py   # writes retraining-status.json
python3 orchestration/gen_page.py    # writes retraining.html
```

`.github/workflows/retraining-cycle.yml` does the same on pushes to
`dev` that touch the cycle's inputs and commits the refreshed snapshot
back (`[skip ci]`). Like the other dev-overlay workflows, manual
dispatch resolves workflow files from the default branch, so dispatch
arms only after this overlay is promoted to `main`; push-triggered
runs work from `dev` today.

## v1 limitations

* The Training agent validates and assembles; it does not train.
  Wiring a completed `hydrotwin-models` run back into the candidate
  slot (replacing the protocol-B bake) is the natural v2.
* The evaluation bake covers the daily models; the weekly champion is
  covered by the registry gate (`models/gate.py`) rather than a
  per-station candidate table.
* The board's "Training" stage reports artifact/candidate readiness,
  not a live training job — there is no training job in this repo to
  report.

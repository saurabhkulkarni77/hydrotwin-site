# Agent-orchestrated retraining — v1 (dev branch)

A single orchestrator runs a retraining cycle through four rule-based
worker steps ("agents") plus a fifth, LLM-based AI agent step, and
publishes the result as a page on the dev site:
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
| **5 · AI agent** | An LLM step (`orchestration/llm_agent.py`) that runs after the four rule-based agents, reads their combined evidence, and adds an **advisory** per-station recommendation with a plain-language rationale. It decides nothing — see below. |
| **6 · Swap advisor + AI swap review** | A rule-based step (`orchestration/swap_advisor.py`) that asks whether the live champion is even the right model per station: it compares the champion's held-out error on the live build (protocol A) against every other roster model's at the same station (same WY2026 windows, `drift/drift_report.json`) and records a **swap candidate** where another model wins by ≥ 2%. The AI agent then reviews each candidate (`llm_agent.run_swap_agent`) and returns an advisory verdict per candidate — `suggest swap` / `keep current` / `needs a retrain-cycle test` — rendered in the "Model swap suggestions" section of the page. |

## AI agent (LLM step)

The first four agents are deterministic rules. The fifth step is a
genuine AI model: a large language model that reads the cycle evidence
and reasons about it in plain language.

* **What it reads** — a compact JSON evidence summary assembled from
  the four agents' structured outputs: the Data agent's feed coverage
  and per-station status, the Training agent's artifact inventory and
  registry-gate result, the Evaluation agent's candidate-vs-live RMSE
  per station and pooled (with each station's gate verdict), and the
  Drift agent's PSI status, test-era RMSE, trigger and flagged months.
* **What it outputs** — a structured JSON decision, validated in code
  before it is recorded: a per-station recommendation for every
  station (`promote` / `keep live` / `retrain` / `investigate`) with a
  one-line reason, an overall recommendation, and a short rationale.
  It lands in `retraining-status.json` under `ai_agent` and is
  rendered as its own clearly separated "AI agent" section on
  `retraining.html`.
* **How it calls the model** — by default it runs the **same model
  as the site's Ask Twin bot** (`build25/helper_lambda/handler.py`):
  Meta-Llama-3.2-3B-Instruct (`Llama-3.2-3B-Instruct-Q4_K_M.gguf`),
  locally with llama.cpp. Mirroring the helper Lambda, it prefers a
  local llama-server (OpenAI-compatible `/v1/chat/completions`,
  temperature 0.2, `<|eot_id|>` stop) and falls back to a one-shot
  llama-completion call with the raw Llama 3 instruct chat template.
  The model file and binaries are located in this order:
  1. `HYDROTWIN_LLAMA_MODEL_PATH` / `HYDROTWIN_LLAMA_BIN_DIR` env vars.
  2. The cache dir `~/workspace/hydrotwin_dev_build/llama_cache/`
     (outside the git repo). If missing there, the GGUF is downloaded
     from the same Hugging Face URL the helper bot's model comes from
     (`unsloth/Llama-3.2-3B-Instruct-GGUF`) and the binaries from the
     llama.cpp **b12032** Ubuntu x64 release tarball — the same
     release the repo workflows use.

  An alternate backend — GitHub Models (the original backend) — is
  selected with `HYDROTWIN_AGENT_BACKEND=github-models`.

Configuration is environment only — no token is ever hardcoded,
committed, or printed:

| Variable | Meaning |
|---|---|
| `HYDROTWIN_AGENT_BACKEND` | `llama-local` (default) or `github-models`. |
| `HYDROTWIN_LLAMA_MODEL_PATH` | Path to the GGUF. Default: the copy in the llama cache (downloaded from Hugging Face if missing). |
| `HYDROTWIN_LLAMA_BIN_DIR` | Dir holding `llama-server` / `llama-completion`. Default: `llama-b12032/` in the llama cache (downloaded if missing). |
| `HYDROTWIN_LLAMA_THREADS` | llama.cpp threads. Default `2` (same as the helper Lambda). |
| `GITHUB_TOKEN` | Only for the `github-models` backend. If unset, that backend skips gracefully and records `status: "skipped_no_token"` in the `ai_agent` section; the rest of the cycle is unaffected. (In GitHub Actions, the workflow's built-in token can serve, with `models: read` permission.) |
| `HYDROTWIN_AGENT_MODEL` | GitHub Models model id (alternate backend only). Default `openai/gpt-4o-mini`. |

If the local model or binaries are unavailable and cannot be
downloaded, the step skips gracefully (`status:
"skipped_unavailable"`, reason recorded). Any API error, timeout,
malformed reply, or schema violation falls back to "no AI
recommendation" (`status: "failed"`, reason recorded); the local
backend retries generation once before giving up, since a 3B model
occasionally drifts from the requested JSON shape. The cycle never
breaks because of this step.

**Hard constraints — the AI can never override these:**

* The Evaluation agent's strict-improvement gate result **stands**.
  If the model recommends `promote` for a station whose candidate the
  gate rejected, the recommendation is downgraded to `keep live` in
  code and the adjustment is recorded in `constraint_adjustments`.
* The AI output is **advisory only**. Nothing promotes without human
  approval on the page; promotion remains a human dev → main decision.
* For the swap review: `suggest swap` is allowed only where the
  suggested model's held-out error on the live build actually beats
  the live champion's in the supplied data — re-checked numerically
  in code (`parse_and_validate_swaps`); anything else is downgraded
  to `keep current` with the adjustment recorded. A swap changes
  nothing live without human approval, exactly like a promotion.

**Dry run** — exercises the full pipeline with no token and no
network. A canned sample LLM response (derived from the actual gate
verdicts, so it passes the same validation) is fed through the normal
parse/validate path, and the output is marked `"dry_run": true` and
labeled as a dry run on the page:

```bash
python3 orchestration/run_cycle.py --ai-dry-run   # cycle + AI dry run
python3 orchestration/gen_page.py                 # re-render the page
# or against an existing snapshot:
python3 orchestration/llm_agent.py --dry-run --status retraining-status.json
```

`run_cycle.py --skip-ai` skips the step entirely.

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

`run_cycle.py` also runs the AI agent step (see above) — locally
with the Llama model by default, no token needed; the GitHub Models
backend needs `GITHUB_TOKEN`. Add `--ai-dry-run` to exercise the AI
step with its canned sample response, or `--skip-ai` to omit it.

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

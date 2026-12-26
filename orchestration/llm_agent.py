#!/usr/bin/env python3
"""AI agent step for the orchestration cycle — LLM-based, advisory only.

Runs AFTER the four rule-based agents in orchestration/run_cycle.py
(Data, Training, Evaluation, Drift). It collects their structured
outputs, sends a compact evidence summary to a large language model,
and records the model's structured recommendation in
retraining-status.json under the "ai_agent" key.

Default backend — the SAME model as the site's Ask Twin bot
(build25/helper_lambda/handler.py): Meta-Llama-3.2-3B-Instruct
(Llama-3.2-3B-Instruct-Q4_K_M.gguf), run LOCALLY with llama.cpp.
Mirroring the helper Lambda, inference prefers a local llama-server
(OpenAI-compatible /v1/chat/completions) and falls back to a one-shot
llama-completion call with the raw Llama 3 instruct chat template and
the <|eot_id|> stop token. The model file and the llama.cpp binaries
are located in this order:

  1. HYDROTWIN_LLAMA_MODEL_PATH / HYDROTWIN_LLAMA_BIN_DIR env vars.
  2. The cache dir ~/workspace/hydrotwin_dev_build/llama_cache/ —
     if the GGUF or the binaries are missing there, they are
     downloaded into it (the GGUF from the same Hugging Face URL the
     helper Lambda's model comes from; the binaries from the
     llama.cpp b12032 Ubuntu x64 release tarball — the same release
     the repo workflows use). Downloads never land in the git repo.

Optional alternate backend — GitHub Models (the original backend):
set HYDROTWIN_AGENT_BACKEND=github-models. It calls the GitHub
Models inference endpoint with GITHUB_TOKEN and the model id in
HYDROTWIN_AGENT_MODEL (default "openai/gpt-4o-mini").

This module also hosts a second, separate AI step, run_swap_agent():
the model-swap review. It reads the rule-based swap advisor's
candidates (orchestration/swap_advisor.py — stations where another
roster model beats the live champion on the live build by a clear
margin) and returns an advisory verdict per candidate ("suggest
swap" / "keep current" / "needs a retrain-cycle test"), validated
numerically against the supplied errors. Same backends, same
failure handling, same advisory-only rule.

Hard constraints (enforced in code, not just in the prompt):

  * The strict-improvement gate result from the Evaluation agent
    STANDS. A station whose candidate the gate rejected can never be
    recommended "promote" by the AI — such a recommendation is
    downgraded to "keep live" and the adjustment is recorded.
  * The AI output is ADVISORY ONLY. Nothing in this module promotes
    anything; promotion remains a human decision on the page
    (dev -> main), exactly as in the rule-based cycle.

Failure handling: if the local model/binaries are unavailable and
cannot be downloaded, the step records status "skipped_unavailable"
with the reason (the GitHub backend likewise records
"skipped_no_token" when GITHUB_TOKEN is unset). Any API error,
timeout, malformed response or schema violation falls back to "no AI
recommendation" (status "failed") with the reason recorded. The cycle
itself never breaks because of this step. The local backend retries
generation once if the first reply fails validation, since a 3B model
occasionally drifts from the requested JSON shape.

Dry run: `--dry-run` (or run_ai_agent(..., dry_run=True)) skips
inference entirely and feeds a canned sample LLM response — built
from the actual gate verdicts so it is schema-valid — through the
same parse/validate path. The output is marked "dry_run": true.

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
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request

# ------------------------------------------------------------- backends
BACKEND_LLAMA = "llama-local"
BACKEND_GITHUB = "github-models"

GITHUB_ENDPOINT = "https://models.github.ai/inference"
GITHUB_DEFAULT_MODEL = "openai/gpt-4o-mini"
GITHUB_TIMEOUT_S = 60

# The Ask Twin bot's model (build25/helper_lambda/handler.py): the
# same GGUF file, served locally by llama.cpp there and here.
LLAMA_MODEL_FILE = "Llama-3.2-3B-Instruct-Q4_K_M.gguf"
LLAMA_MODEL_URL = ("https://huggingface.co/unsloth/"
                   "Llama-3.2-3B-Instruct-GGUF/resolve/main/"
                   "Llama-3.2-3B-Instruct-Q4_K_M.gguf")
LLAMA_MODEL_DISPLAY = ("Meta-Llama-3.2-3B-Instruct (local, llama.cpp) "
                       "— same model as the Ask Twin bot")
LLAMA_TARBALL_NAME = "llama-b12032-bin-ubuntu-x64.tar.gz"
LLAMA_TARBALL_URL = ("https://github.com/ggml-org/llama.cpp/releases/"
                     "download/b12032/" + LLAMA_TARBALL_NAME)
LLAMA_BIN_DIR_NAME = "llama-b12032"
# The cache lives OUTSIDE the git repo: repo/ is
# ~/workspace/hydrotwin_dev_build/repo, so the cache is its sibling.
CACHE_DIR = (pathlib.Path(__file__).resolve().parent.parent.parent
             / "llama_cache")
LLAMA_PORT = 18099
LLAMA_CTX = 6144
LLAMA_MAX_TOKENS = 1200
LLAMA_TEMPERATURE = 0.2
LLAMA_THREADS = os.environ.get("HYDROTWIN_LLAMA_THREADS", "2")
LLAMA_SERVER_START_DEADLINE_S = 300
LLAMA_GEN_TIMEOUT_S = 1500
LLAMA_STOPS = ["<|eot_id|>", "<|end_of_text|>"]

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


def build_messages(evidence, compact=False):
    """Chat messages for the model. `compact` drops the pretty-print
    indent — the local 3B backend uses it to keep prompt processing
    short on a small CPU."""
    if compact:
        evidence_json = json.dumps(evidence, separators=(",", ":"))
    else:
        evidence_json = json.dumps(evidence, indent=1)
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content":
            "Evidence from this retraining cycle (JSON):\n"
            + evidence_json
            + "\n\nReturn the JSON decision object now."},
    ]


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


# ------------------------------------------------- backend: GitHub Models
def call_github_models(messages, model, token):
    """One chat-completions call to the GitHub Models endpoint.
    Returns the message content string. Raises on any failure; the
    caller converts that into the recorded fallback."""
    body = json.dumps({
        "model": model,
        "messages": messages,
        "temperature": 0.2,
    }).encode("utf-8")
    req = urllib.request.Request(
        GITHUB_ENDPOINT + "/chat/completions",
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=GITHUB_TIMEOUT_S) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    return payload["choices"][0]["message"]["content"]


# Backwards-compatible alias (the original single-backend name).
call_llm = call_github_models


# ------------------------------------------------ backend: local Llama
class LlamaUnavailable(Exception):
    """The local model or llama.cpp binaries are missing and could
    not be downloaded. The step records a graceful skip."""


def _download(url, dest, timeout=120):
    """Download `url` to `dest` via a .part file + atomic replace.
    The socket timeout is per-read; the 2 GB GGUF streams in chunks."""
    tmp = dest.parent / (dest.name + ".part")
    req = urllib.request.Request(
        url, headers={"User-Agent": "hydrotwin-orchestration"})
    with urllib.request.urlopen(req, timeout=timeout) as resp, \
            open(tmp, "wb") as fh:
        shutil.copyfileobj(resp, fh, length=1024 * 1024)
    os.replace(tmp, dest)


def ensure_llama_assets():
    """Locate (downloading if needed) the Llama GGUF and the llama.cpp
    binaries. Returns a dict with model_path / bin_dir / server_bin /
    completion_bin. Raises LlamaUnavailable with a plain reason when
    something is missing and cannot be fetched."""
    # --- model file
    model_path = None
    env_model = os.environ.get("HYDROTWIN_LLAMA_MODEL_PATH")
    if env_model and pathlib.Path(env_model).is_file():
        model_path = pathlib.Path(env_model)
    else:
        cand = CACHE_DIR / LLAMA_MODEL_FILE
        if cand.is_file() and cand.stat().st_size > 1_000_000:
            model_path = cand
        else:
            try:
                CACHE_DIR.mkdir(parents=True, exist_ok=True)
                _download(LLAMA_MODEL_URL, cand)
                model_path = cand
            except Exception as exc:
                raise LlamaUnavailable(
                    f"the Llama model file {LLAMA_MODEL_FILE} was not "
                    f"found in {CACHE_DIR} and downloading it from "
                    f"Hugging Face failed ({type(exc).__name__}: {exc})")

    # --- llama.cpp binaries
    def _bins(d):
        if d is None:
            return None
        server = d / "llama-server"
        completion = d / "llama-completion"
        if server.is_file() and completion.is_file():
            return {"bin_dir": d, "server_bin": server,
                    "completion_bin": completion}
        return None

    found = None
    env_bin = os.environ.get("HYDROTWIN_LLAMA_BIN_DIR")
    if env_bin:
        found = _bins(pathlib.Path(env_bin))
    if found is None:
        found = _bins(CACHE_DIR / LLAMA_BIN_DIR_NAME)
    if found is None:
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            tarball = CACHE_DIR / LLAMA_TARBALL_NAME
            if not tarball.is_file():
                _download(LLAMA_TARBALL_URL, tarball)
            with tarfile.open(tarball) as tf:
                tf.extractall(CACHE_DIR, filter="data")
            for name in ("llama-server", "llama-completion"):
                binary = CACHE_DIR / LLAMA_BIN_DIR_NAME / name
                if binary.is_file():
                    binary.chmod(0o755)
            found = _bins(CACHE_DIR / LLAMA_BIN_DIR_NAME)
        except Exception as exc:
            raise LlamaUnavailable(
                f"the llama.cpp binaries were not found in {CACHE_DIR} "
                f"and downloading/extracting the {LLAMA_BIN_DIR_NAME} "
                f"release failed ({type(exc).__name__}: {exc})")
    if found is None:
        raise LlamaUnavailable(
            f"llama-server / llama-completion not present in "
            f"{CACHE_DIR / LLAMA_BIN_DIR_NAME} after extraction")
    found["model_path"] = model_path
    return found


def _llama_env(bin_dir):
    env = dict(os.environ)
    env["LD_LIBRARY_PATH"] = str(bin_dir) + ":" + env.get("LD_LIBRARY_PATH", "")
    return env


def _server_healthy(url):
    try:
        with urllib.request.urlopen(url + "/health", timeout=3) as r:
            return r.status == 200
    except Exception:
        return False


def _llama_server_generate(messages, assets):
    """Mirror of the helper Lambda's primary path: a local
    llama-server, POSTed an OpenAI-compatible chat-completions
    request. Returns (content, seconds). The server is started for
    this one call and stopped again — the cycle is a batch job, not
    a long-lived service. Raises on any failure."""
    url = f"http://127.0.0.1:{LLAMA_PORT}"
    log_path = CACHE_DIR / "llama-agent-server.log"
    log_fh = open(log_path, "ab")
    proc = subprocess.Popen(
        [str(assets["server_bin"]),
         "-m", str(assets["model_path"]),
         "-c", str(LLAMA_CTX),
         "-t", LLAMA_THREADS,
         "--host", "127.0.0.1",
         "--port", str(LLAMA_PORT)],
        stdin=subprocess.DEVNULL, stdout=log_fh,
        stderr=subprocess.STDOUT, env=_llama_env(assets["bin_dir"]))
    try:
        deadline = time.time() + LLAMA_SERVER_START_DEADLINE_S
        healthy = False
        while time.time() < deadline:
            if proc.poll() is not None:
                break  # died during load; caller falls back to the CLI
            if _server_healthy(url):
                healthy = True
                break
            time.sleep(1.0)
        if not healthy:
            raise RuntimeError(
                f"llama-server did not become healthy within "
                f"{LLAMA_SERVER_START_DEADLINE_S}s (see {log_path})")
        body = json.dumps({
            "model": "llama-3.2-3b-instruct",
            "messages": messages,
            "temperature": LLAMA_TEMPERATURE,
            "max_tokens": LLAMA_MAX_TOKENS,
            "seed": 42,
            "stop": LLAMA_STOPS,
        }).encode("utf-8")
        req = urllib.request.Request(
            url + "/v1/chat/completions", data=body,
            headers={"Content-Type": "application/json"}, method="POST")
        t0 = time.time()
        with urllib.request.urlopen(req, timeout=LLAMA_GEN_TIMEOUT_S) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return payload["choices"][0]["message"]["content"], time.time() - t0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except Exception:
            proc.kill()
        log_fh.close()


def _llama_template_prompt(messages):
    """The raw Llama 3 instruct chat template, exactly as the helper
    Lambda builds it for its llama-completion fallback."""
    system = next((m["content"] for m in messages
                   if m.get("role") == "system"), "")
    user = next((m["content"] for m in messages
                 if m.get("role") == "user"), "")
    return (
        "<|begin_of_text|><|start_header_id|>system<|end_header_id|>\n\n"
        + system + "<|eot_id|>"
        "<|start_header_id|>user<|end_header_id|>\n\n"
        + user + "<|eot_id|>"
        "<|start_header_id|>assistant<|end_header_id|>\n\n"
    )


def _clean_cli(out):
    # Same defensive cleanup as the helper Lambda: cut at any
    # chat-token remnant, then strip llama-completion's console
    # marker ("> EOF by user").
    out = (out or "").split("<|")[0].strip()
    marker = out.rfind("EOF by user")
    if marker != -1:
        out = out[:marker].rstrip().rstrip(">").strip()
    return out


def _llama_cli_generate(messages, assets):
    """One-shot llama-completion fallback (the helper Lambda's
    fallback path). Returns (content, seconds). Raises on failure."""
    prompt = _llama_template_prompt(messages)
    t0 = time.time()
    proc = subprocess.run(
        [str(assets["completion_bin"]),
         "-m", str(assets["model_path"]),
         "-p", prompt,
         "-n", str(LLAMA_MAX_TOKENS),
         "-c", str(LLAMA_CTX),
         "-t", LLAMA_THREADS,
         "--temp", str(LLAMA_TEMPERATURE),
         "--seed", "42",
         "--no-display-prompt",
         "-r", "<|eot_id|>"],
        capture_output=True, text=True,
        timeout=LLAMA_GEN_TIMEOUT_S, env=_llama_env(assets["bin_dir"]))
    out = _clean_cli(proc.stdout or "")
    if not out:
        raise RuntimeError(
            f"llama-completion produced no output "
            f"(exit {proc.returncode}): {(proc.stderr or '')[-300:]}")
    return out, time.time() - t0


def call_llama_local(messages):
    """Run the local Llama backend. Prefers llama-server, falls back
    to llama-completion. Returns (content, transport, seconds).
    Raises LlamaUnavailable when the assets cannot be located, and
    RuntimeError when both inference paths fail."""
    assets = ensure_llama_assets()
    try:
        content, secs = _llama_server_generate(messages, assets)
        return content, "llama-server", secs
    except Exception:
        content, secs = _llama_cli_generate(messages, assets)
        return content, "llama-completion", secs


# -------------------------------------------------------------------- step
def _selected_backend():
    raw = (os.environ.get("HYDROTWIN_AGENT_BACKEND")
           or BACKEND_LLAMA).strip().lower()
    if raw in ("github", "github-models", "github_models"):
        return BACKEND_GITHUB
    return BACKEND_LLAMA


def run_ai_agent(status, dry_run=False, log=None):
    """Run the AI agent step over the assembled cycle outputs.

    `status` is the dict run_cycle is about to write (it must already
    carry data_agent / training_agent / evaluation_agent / drift_agent
    / cycle / board). Returns the "ai_agent" section dict. Never
    raises: every failure mode is recorded in the returned dict."""
    backend = _selected_backend()
    if backend == BACKEND_GITHUB:
        model = os.environ.get("HYDROTWIN_AGENT_MODEL", GITHUB_DEFAULT_MODEL)
        endpoint = GITHUB_ENDPOINT
    else:
        model = LLAMA_MODEL_DISPLAY
        endpoint = "local llama.cpp"
    base = {
        "advisory_only": True,
        "backend": backend,
        "model": model,
        "endpoint": endpoint,
        "transport": None,
        "generation_seconds": None,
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

    if backend == BACKEND_GITHUB:
        token = os.environ.get("GITHUB_TOKEN")
        if not token:
            base["status"] = "skipped_no_token"
            base["error"] = ("GITHUB_TOKEN is not set, so the AI agent "
                             "step was skipped and no model was called.")
            _log(log, base)
            return base
        try:
            content = call_github_models(build_messages(evidence),
                                         model, token)
            decision, adjustments = parse_and_validate(content, evidence)
        except urllib.error.HTTPError as exc:
            base["status"] = "failed"
            base["error"] = (f"GitHub Models API returned HTTP {exc.code}; "
                             f"no AI recommendation recorded.")
        except Exception as exc:
            base["status"] = "failed"
            base["error"] = (f"AI agent call/parse failed "
                             f"({type(exc).__name__}: {exc}); no AI "
                             f"recommendation recorded.")
        else:
            base["status"] = "ok"
            base.update(decision)
            base["constraint_adjustments"] = adjustments
        _log(log, base)
        return base

    # --- default backend: the local Llama (same model as Ask Twin).
    # Compact evidence JSON keeps prompt processing short on a small
    # CPU. One retry if the first reply fails validation — a 3B model
    # occasionally drifts from the requested JSON shape.
    messages = build_messages(evidence, compact=True)
    last_exc = None
    for attempt in (1, 2):
        try:
            content, transport, secs = call_llama_local(messages)
            decision, adjustments = parse_and_validate(content, evidence)
        except LlamaUnavailable as exc:
            base["status"] = "skipped_unavailable"
            base["error"] = (f"AI agent step skipped: {exc} No model "
                             f"was called.")
            _log(log, base)
            return base
        except Exception as exc:
            last_exc = exc
            if attempt == 1:
                messages = messages + [{
                    "role": "user",
                    "content": ("Your previous reply was not valid. "
                                "Reply with ONLY the JSON decision "
                                "object, exactly the shape requested, "
                                "one entry per station, no other text."),
                }]
                continue
            base["status"] = "failed"
            base["error"] = (f"AI agent call/parse failed after a retry "
                             f"({type(exc).__name__}: {exc}); no AI "
                             f"recommendation recorded.")
        else:
            base["status"] = "ok"
            base["transport"] = transport
            base["generation_seconds"] = round(secs, 1)
            base["endpoint"] = f"local llama.cpp ({transport})"
            base.update(decision)
            base["constraint_adjustments"] = adjustments
            break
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
        how = ""
        if result["status"] == "ok" and result.get("backend") == BACKEND_LLAMA:
            how = (f" via {result.get('transport')} in "
                   f"{result.get('generation_seconds')}s")
        log.append(("AI agent",
                    f"LLM {result['model']} read the four agents' evidence "
                    f"and gave an advisory recommendation{tag}{how}. "
                    f"Per station: {summary}. Overall: "
                    f"{result['overall_recommendation']} Advisory only — "
                    f"the gate stands and promotion still needs human "
                    f"approval."))
        for adj in result["constraint_adjustments"]:
            log.append(("AI agent", "Constraint enforced: " + adj))
    elif result["status"] in ("skipped_no_token", "skipped_unavailable"):
        log.append(("AI agent",
                    f"Skipped: {result['error']} The rule-based results "
                    f"above stand on their own."))
    else:
        log.append(("AI agent",
                    f"No AI recommendation this cycle. {result['error']} "
                    f"The rule-based results above stand on their own."))


# ------------------------------------------------------- swap advisor AI
# A second, separate AI step: the model-swap review. The rule-based
# swap advisor (orchestration/swap_advisor.py) has already computed,
# per station, whether another roster model beats the live champion
# on the live build by a clear margin. This step asks the LLM to
# review each swap CANDIDATE and return an advisory verdict. It is
# kept separate from the main AI step above (own prompt, own
# validation) so neither can contaminate the other.
SWAP_VALID_VERDICTS = ("suggest swap", "keep current",
                       "needs a retrain-cycle test")

SWAP_GATE_CONSTRAINT = (
    "A swap is only ever a suggestion. 'suggest swap' is allowed only "
    "where the suggested model's held-out error on the live build "
    "actually beats the live champion's in the supplied data; that is "
    "re-checked in code. Nothing changes live without human approval."
)

SWAP_SYSTEM_PROMPT = """You are the AI agent reviewing model-swap candidates in the HydroTwin river digital twin's retraining orchestration. A rule-based swap advisor compared the live daily champion model against every other roster model at each station, using held-out log-flow RMSE from the SAME live build (protocol A) scored on the same untouched WY2026 windows. You are given only the stations where another model beat the champion by a clear margin (the swap candidates), with both models' errors on the live build and on the newer candidate build (protocol B).

For each candidate give ONE advisory verdict:
- "suggest swap": the suggested model beats the champion on the live build AND also beats it on the candidate build, so the swap looks supported by both builds.
- "needs a retrain-cycle test": the suggested model beats the champion on the live build but NOT on the candidate build, so the evidence conflicts and a fresh retrain-cycle test should settle it before anyone swaps.
- "keep current": despite the margin, the numbers do not justify suggesting a swap.

Hard rules: base every verdict only on the numbers given; do not invent numbers; you cannot change anything live — a human decides. Reply with ONLY a JSON object, no markdown fences, of exactly this shape:
{"overall_recommendation": "<one short sentence>",
 "swaps": [{"station": "<USGS id>", "verdict": "suggest swap|keep current|needs a retrain-cycle test", "reason": "<one short sentence>"}, ...]}
Include one entry for every candidate station in the evidence."""


def build_swap_evidence(status):
    """Compact evidence for the swap review: the swap candidates the
    rule-based advisor found, with the exact numbers the verdicts
    must be grounded in (plus PSI drift as context)."""
    sw = status.get("swap_advisor", {}) or {}
    dr = status.get("drift_agent", {})
    psi_by = {r["station"]: r for r in dr.get("psi", [])}
    candidates = []
    for r in sw.get("stations", []):
        if not r.get("has_candidate"):
            continue
        candidates.append({
            "station": r["station"],
            "name": r["name"],
            "current_model": r["current_model"],
            "champion_live_rmse": r["champion_live_rmse"],
            "suggested_model": r["best_alternative_model"],
            "suggested_live_rmse": r["alternative_live_rmse"],
            "margin_pct": r["margin_pct"],
            "champion_candidate_rmse": r["champion_candidate_rmse"],
            "suggested_candidate_rmse": r["alternative_candidate_rmse"],
            "suggested_wins_on_candidate_build":
                r["alternative_wins_on_candidate_build"],
            "n_windows": r["n_windows"],
            "drift_psi": psi_by.get(r["station"], {}).get("psi"),
        })
    return {
        "champion": sw.get("champion"),
        "margin_threshold_pct": sw.get("margin_threshold_pct"),
        "basis": sw.get("basis"),
        "summary": sw.get("summary", {}),
        "candidates": candidates,
    }


def build_swap_messages(evidence, compact=False):
    if compact:
        evidence_json = json.dumps(evidence, separators=(",", ":"))
    else:
        evidence_json = json.dumps(evidence, indent=1)
    return [
        {"role": "system", "content": SWAP_SYSTEM_PROMPT},
        {"role": "user", "content":
            "Model-swap candidates from this cycle (JSON):\n"
            + evidence_json
            + "\n\nReturn the JSON decision object now."},
    ]


def canned_swap_response(evidence):
    """Sample swap response for --dry-run, derived from the actual
    candidate numbers so it passes the same validation."""
    swaps = []
    for c in evidence["candidates"]:
        if c["suggested_wins_on_candidate_build"]:
            verdict = "suggest swap"
            reason = ("DRY RUN sample: the suggested model beats the "
                      "champion on both the live and the candidate "
                      "build at this station.")
        else:
            verdict = "needs a retrain-cycle test"
            reason = ("DRY RUN sample: the suggested model wins on "
                      "the live build but not on the candidate build, "
                      "so a retrain-cycle test should settle it.")
        swaps.append({"station": c["station"], "verdict": verdict,
                      "reason": reason})
    return json.dumps({
        "overall_recommendation":
            "DRY RUN sample: review the per-station swap verdicts; "
            "nothing changes live without human approval.",
        "swaps": swaps,
    })


def parse_and_validate_swaps(content, evidence):
    """Parse the LLM's swap reply and validate it against the swap
    evidence. Enforces the hard swap constraint numerically. Returns
    (decision, adjustments). Raises ValueError on schema problems."""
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
    rows = obj.get("swaps")
    if not isinstance(overall, str) or not overall.strip():
        raise ValueError("overall_recommendation missing or not a string")
    if not isinstance(rows, list) or not rows:
        raise ValueError("swaps missing or not a non-empty list")

    by_id = {c["station"]: c for c in evidence["candidates"]}
    adjustments = []
    out_rows = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("swap entry is not an object")
        sid = row.get("station")
        verdict = row.get("verdict")
        reason = row.get("reason", "")
        if sid not in by_id:
            raise ValueError(f"station in response is not a swap "
                             f"candidate: {sid!r}")
        if verdict not in SWAP_VALID_VERDICTS:
            raise ValueError(f"invalid swap verdict for {sid}: {verdict!r}")
        if sid in seen:
            raise ValueError(f"duplicate station in response: {sid}")
        seen.add(sid)
        cand = by_id[sid]
        # HARD CONSTRAINT, checked numerically against the supplied
        # data: "suggest swap" is allowed only when the suggested
        # model's live-build held-out error actually beats the live
        # champion's at this station.
        if verdict == "suggest swap" and not (
                cand["suggested_live_rmse"] is not None
                and cand["champion_live_rmse"] is not None
                and cand["suggested_live_rmse"] < cand["champion_live_rmse"]):
            adjustments.append(
                f"{sid}: AI said 'suggest swap' but the supplied data "
                f"does not show {cand['suggested_model']} beating "
                f"{cand['current_model']} on the live build "
                f"({cand['suggested_live_rmse']} vs "
                f"{cand['champion_live_rmse']}); downgraded to "
                f"'keep current'.")
            verdict = "keep current"
        out_rows.append({
            "station": sid,
            "name": cand["name"],
            "current_model": cand["current_model"],
            "suggested_model": cand["suggested_model"],
            "champion_live_rmse": cand["champion_live_rmse"],
            "suggested_live_rmse": cand["suggested_live_rmse"],
            "margin_pct": cand["margin_pct"],
            "verdict": verdict,
            "reason": str(reason).strip(),
        })
    missing = [sid for sid in by_id if sid not in seen]
    if missing:
        raise ValueError("response is missing candidate stations: "
                         + ", ".join(sorted(missing)))
    out_rows.sort(key=lambda r: r["station"])
    return {
        "overall_recommendation": overall.strip(),
        "verdicts": out_rows,
    }, adjustments


def run_swap_agent(status, dry_run=False, log=None):
    """Run the AI model-swap review over the swap advisor's analysis.

    `status` must already carry "swap_advisor" (the rule-based
    analysis from orchestration/swap_advisor.py). Returns the swap
    "ai_agent" dict. Never raises: every failure mode is recorded.
    When the analysis found no swap candidates there is nothing to
    review, so no model is called (status "no_candidates")."""
    backend = _selected_backend()
    if backend == BACKEND_GITHUB:
        model = os.environ.get("HYDROTWIN_AGENT_MODEL", GITHUB_DEFAULT_MODEL)
        endpoint = GITHUB_ENDPOINT
    else:
        model = LLAMA_MODEL_DISPLAY
        endpoint = "local llama.cpp"
    base = {
        "advisory_only": True,
        "backend": backend,
        "model": model,
        "endpoint": endpoint,
        "transport": None,
        "generation_seconds": None,
        "dry_run": bool(dry_run),
        "generated_at": dt.datetime.now(dt.timezone.utc)
                        .strftime("%Y-%m-%dT%H:%M:%SZ"),
        "gate_constraint": SWAP_GATE_CONSTRAINT,
        "overall_recommendation": None,
        "verdicts": [],
        "constraint_adjustments": [],
        "error": None,
    }

    evidence = build_swap_evidence(status)
    if not evidence["candidates"]:
        base["status"] = "no_candidates"
        base["error"] = ("The swap advisor found no swap candidates "
                         "this cycle, so there was nothing for the AI "
                         "to review and no model was called.")
        _log_swap(log, base)
        return base

    if dry_run:
        base["status"] = "dry_run"
        raw = canned_swap_response(evidence)
        try:
            decision, adjustments = parse_and_validate_swaps(raw, evidence)
        except Exception as exc:
            base["status"] = "failed"
            base["error"] = f"dry-run sample failed validation: {exc}"
            _log_swap(log, base)
            return base
        base.update(decision)
        base["constraint_adjustments"] = adjustments
        _log_swap(log, base)
        return base

    if backend == BACKEND_GITHUB:
        token = os.environ.get("GITHUB_TOKEN")
        if not token:
            base["status"] = "skipped_no_token"
            base["error"] = ("GITHUB_TOKEN is not set, so the AI swap "
                             "review was skipped and no model was "
                             "called.")
            _log_swap(log, base)
            return base
        try:
            content = call_github_models(build_swap_messages(evidence),
                                         model, token)
            decision, adjustments = parse_and_validate_swaps(content,
                                                             evidence)
        except urllib.error.HTTPError as exc:
            base["status"] = "failed"
            base["error"] = (f"GitHub Models API returned HTTP "
                             f"{exc.code}; no AI swap verdicts "
                             f"recorded.")
        except Exception as exc:
            base["status"] = "failed"
            base["error"] = (f"AI swap call/parse failed "
                             f"({type(exc).__name__}: {exc}); no AI "
                             f"swap verdicts recorded.")
        else:
            base["status"] = "ok"
            base.update(decision)
            base["constraint_adjustments"] = adjustments
        _log_swap(log, base)
        return base

    # --- default backend: the local Llama (same model as Ask Twin).
    messages = build_swap_messages(evidence, compact=True)
    last_exc = None
    for attempt in (1, 2):
        try:
            content, transport, secs = call_llama_local(messages)
            decision, adjustments = parse_and_validate_swaps(content,
                                                             evidence)
        except LlamaUnavailable as exc:
            base["status"] = "skipped_unavailable"
            base["error"] = (f"AI swap review skipped: {exc} No model "
                             f"was called.")
            _log_swap(log, base)
            return base
        except Exception as exc:
            last_exc = exc
            if attempt == 1:
                messages = messages + [{
                    "role": "user",
                    "content": ("Your previous reply was not valid. "
                                "Reply with ONLY the JSON decision "
                                "object, exactly the shape requested, "
                                "one entry per candidate station, no "
                                "other text."),
                }]
                continue
            base["status"] = "failed"
            base["error"] = (f"AI swap call/parse failed after a retry "
                             f"({type(exc).__name__}: {exc}); no AI "
                             f"swap verdicts recorded.")
        else:
            base["status"] = "ok"
            base["transport"] = transport
            base["generation_seconds"] = round(secs, 1)
            base["endpoint"] = f"local llama.cpp ({transport})"
            base.update(decision)
            base["constraint_adjustments"] = adjustments
            break
    _log_swap(log, base)
    return base


def _log_swap(log, result):
    if log is None:
        return
    if result["status"] in ("ok", "dry_run"):
        tag = " (dry run — canned sample, no model called)" \
            if result["status"] == "dry_run" else ""
        counts = {}
        for r in result["verdicts"]:
            counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
        summary = ", ".join(f"{k}: {v}" for k, v in sorted(counts.items()))
        how = ""
        if result["status"] == "ok" and result.get("backend") == BACKEND_LLAMA:
            how = (f" via {result.get('transport')} in "
                   f"{result.get('generation_seconds')}s")
        log.append(("AI swap review",
                    f"LLM {result['model']} reviewed the swap "
                    f"candidates and gave advisory verdicts{tag}{how}. "
                    f"Per candidate: {summary}. Overall: "
                    f"{result['overall_recommendation']} Advisory "
                    f"only — nothing changes live without human "
                    f"approval."))
        for adj in result["constraint_adjustments"]:
            log.append(("AI swap review", "Constraint enforced: " + adj))
    elif result["status"] == "no_candidates":
        log.append(("AI swap review",
                    "No swap candidates this cycle, so the AI swap "
                    "review had nothing to review; no model was "
                    "called."))
    elif result["status"] in ("skipped_no_token", "skipped_unavailable"):
        log.append(("AI swap review",
                    f"Skipped: {result['error']} The rule-based swap "
                    f"candidates above stand on their own."))
    else:
        log.append(("AI swap review",
                    f"No AI swap verdicts this cycle. {result['error']} "
                    f"The rule-based swap candidates above stand on "
                    f"their own."))


# --------------------------------------------------------------------- CLI
def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Run the AI agent step against an existing "
                    "retraining-status.json and write the ai_agent "
                    "section back into it.")
    ap.add_argument("--dry-run", action="store_true",
                    help="use the canned sample response; no model, "
                         "no inference")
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
          f"(backend {result['backend']}, model {result['model']}, "
          f"dry_run={result['dry_run']})")
    if result["error"]:
        print(f"note: {result['error']}")
    if result["overall_recommendation"]:
        print(f"overall: {result['overall_recommendation']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

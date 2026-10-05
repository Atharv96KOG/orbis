"""
The quality check: an eval of a candidate open model on the customer's own prompts, with their consent.

The public-preference prior (orbis.catalog.quality) says how a model fares on other people's prompts. This is
the measurement that replaces it for one workload:

  1. The customer shares sample prompts as an `eval_samples` evidence file (JSONL: {"prompt": "..."} or
     {"messages": [...]}, optionally with "reference": the answer their current model gave). Sharing them is
     the consent; nothing is sampled from their traffic without it.
  2. Their OpenRouter key (credential kind `openrouter_api_key`) runs each prompt through the candidate model,
     and through their current model where no reference was given. OpenRouter serves both, so one key covers
     it; the customer's data terms with OpenRouter and the serving providers apply (Stage 4 shows them).
  3. A judge compares the two answers blind against a fixed rubric (helpfulness, correctness, following the
     instructions, format), designed against the biases LLM judges are known to have (Zheng et al., "Judging
     LLM-as-a-Judge with MT-Bench and Chatbot Arena", NeurIPS 2023):
       - self-preference: the judge is from a different vendor than both the current model and the candidate
         (unless the customer names one), so neither side is judged by its own maker
       - position bias: every pair is judged twice, in both orders; a win or a loss counts only when the two
         verdicts agree, and a disagreement is a tie
       - length bias: the rubric tells the judge to ignore length unless the request makes it matter
  4. Win / tie / loss become a preference rate (ties count half) with a 95% Wilson interval, the same scale as
     the public prior: 50% is parity.

Only verdicts, answer lengths and the judge's one-line reasons are stored, never prompt or answer text. Every
use of the key is audit-logged. The result attaches to the shortlist's options for that model, marked
"measured on your prompts", ahead of the prior.

  POST /api/projects/{id}/quality-checks   {model, max_samples?, judge_model?}  -> {job_id}
  GET  /api/projects/{id}/quality-checks   the latest result per model, and any running
"""
# No `from __future__ import annotations` here: FastAPI resolves the app's dependency aliases (DB, CurrentUser) in
# register_routes from live annotations.
import hashlib
import json
import math
import re
import urllib.request
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from orbis.catalog.names import normalize_model
from orbis.catalog.sources.openrouter import OPENROUTER_IDS
from orbis.platform import credentials, evidence, jobs
from orbis.platform.models import Credential, EvidenceKind, Job, JobStatus, Project
from orbis.platform.objectstore import ObjectStore, object_store
from orbis.platform.settings import Settings

JOB = "quality_check"
CREDENTIAL_KIND = "openrouter_api_key"
OPENROUTER = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_SAMPLES, MAX_SAMPLES = 40, 200
MAX_TOKENS = 1024
# Neutral judges, in order of preference: the first whose vendor is neither the current model's nor the candidate's.
JUDGES = ("anthropic/claude-sonnet-4.5", "openai/gpt-4.1", "google/gemini-2.5-pro")
JUDGE_CITATION = {"title": "Judging LLM-as-a-Judge with MT-Bench and Chatbot Arena", "by": "Zheng et al., NeurIPS",
                  "year": "2023", "url": "https://arxiv.org/abs/2306.05685"}


def neutral_judge(current_id: str, candidate_id: str) -> str:
    vendors = {current_id.split("/", 1)[0], candidate_id.split("/", 1)[0]}
    return next((j for j in JUDGES if j.split("/", 1)[0] not in vendors), JUDGES[0])


RUBRIC = (
    "You are judging two answers to the same request. Judge only quality: is it helpful, correct, does it follow "
    "every instruction in the request, and is its format what was asked for. Ignore which answer is longer unless "
    "length itself matters to the request. Reply with JSON only: {\"winner\": \"A\" | \"B\" | \"tie\", "
    "\"reason\": \"one short sentence\"}."
)

Fetch = Callable[[str, dict, bytes], bytes]


def _fetch(url: str, headers: dict, body: bytes) -> bytes:
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=120) as response:
        return response.read()


_config: dict[str, Any] = {"keys": None, "store": None, "fetch": _fetch}


def configure(settings: Settings) -> None:
    _config.update(keys=credentials.KeyRing(settings.credential_keys), store=object_store(settings.object_store))


class QualityCheckError(ValueError):
    pass


# --- inputs -----------------------------------------------------------------------------

def parse_samples(data: bytes) -> list[dict[str, Any]]:
    """[{messages, reference}] from JSONL or a JSON array. A line that isn't a usable sample is skipped."""
    text = data.decode("utf-8", errors="replace").strip()
    try:
        items = json.loads(text) if text.startswith("[") else [json.loads(line) for line in text.splitlines()
                                                                 if line.strip()]
    except json.JSONDecodeError as e:
        raise QualityCheckError(f"the samples aren't JSON lines: {e}") from None
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        messages = item.get("messages")
        if not (isinstance(messages, list) and messages and all(isinstance(m, dict) and "content" in m for m in messages)):
            prompt = item.get("prompt") or item.get("input")
            if not isinstance(prompt, str) or not prompt.strip():
                continue
            messages = [{"role": "user", "content": prompt}]
        reference = item.get("reference") or item.get("response") or item.get("output")
        out.append({"messages": messages, "reference": reference if isinstance(reference, str) and reference else None})
    if not out:
        raise QualityCheckError("no usable samples: each line needs a \"prompt\" or \"messages\"")
    return out


# OpenRouter keeps a snapshot suffix on these (normalize_model drops it)
OPENROUTER_FRONTIER = {"gemini-2.0-flash": "google/gemini-2.0-flash-001",
                       "gemini-2.0-flash-lite": "google/gemini-2.0-flash-lite-001"}


def frontier_openrouter_id(provider: str, model: str) -> str:
    """OpenRouter's name for a frontier model: openai/gpt-4.1, anthropic/claude-sonnet-4.5, anthropic/claude-3.5-sonnet,
    google/gemini-2.5-pro, amazon/nova-pro-v1, meta-llama/llama-3.1-70b-instruct (Bedrock's Llama)."""
    name = normalize_model(model)
    if name in OPENROUTER_FRONTIER:
        return OPENROUTER_FRONTIER[name]
    vendor = {"openai": "openai", "azure_openai": "openai", "anthropic": "anthropic", "google": "google"}.get(provider)
    if provider == "bedrock":
        vendor = "anthropic" if name.startswith("claude") else "meta-llama" if name.startswith("llama") else "amazon"
    if vendor == "anthropic":
        name = re.sub(r"-(\d)-(\d)\b", r"-\1.\2", name)  # claude-3-5-sonnet, claude-sonnet-4-5: dotted versions
    elif vendor == "amazon" and name.startswith("nova-"):
        name += "-v1"  # amazon.nova-pro-v1:0 -> nova-pro-v1
    elif vendor == "meta-llama":
        name = re.sub(r"^llama(\d)-(\d)", r"llama-\1.\2", name)  # llama3-1-70b-instruct -> llama-3.1-70b-instruct
    return f"{vendor or provider}/{name}"


def wilson(p: float, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return 0.0, 1.0
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return max(0.0, centre - half), min(1.0, centre + half)


# --- the run ----------------------------------------------------------------------------

def _chat(secret: str, model: str, messages: list[dict], *, max_tokens: int = MAX_TOKENS) -> str:
    body = json.dumps({"model": model, "messages": messages, "max_tokens": max_tokens, "temperature": 0}).encode()
    raw = _config["fetch"](OPENROUTER, {"Authorization": f"Bearer {secret}", "Content-Type": "application/json",
                                        "X-Title": "Orbis quality check"}, body)
    data = json.loads(raw)
    if "error" in data:
        raise QualityCheckError(str(data["error"].get("message") if isinstance(data["error"], dict) else data["error"]))
    return data["choices"][0]["message"]["content"] or ""


def _judge(secret: str, judge: str, messages: list[dict], a: str, b: str) -> str:
    request = "\n\n".join(f"[{m.get('role', 'user')}]\n{m['content']}" for m in messages)
    prompt = f"{RUBRIC}\n\n=== Request ===\n{request}\n\n=== Answer A ===\n{a}\n\n=== Answer B ===\n{b}"
    text = _chat(secret, judge, [{"role": "user", "content": prompt}], max_tokens=200)
    found = re.search(r"\{.*\}", text, re.DOTALL)
    try:
        verdict = json.loads(found.group(0)) if found else {}
    except json.JSONDecodeError:
        verdict = {}
    winner = str(verdict.get("winner", "")).strip().upper()
    if winner not in ("A", "B", "TIE"):
        raise QualityCheckError("the judge's reply had no verdict")
    return winner  # the judge's free-text reason is discarded: judges quote the request, and prompts are never kept


@jobs.handler(JOB)
def _run(ctx: jobs.JobContext, payload: dict) -> dict:
    session, store = ctx.session, ctx.store or _config["store"]
    project = session.get(Project, uuid.UUID(payload["project_id"]))
    row = session.get(evidence.Evidence, uuid.UUID(payload["evidence_id"]))
    if row is None or row.removed_at is not None:
        raise QualityCheckError("the sample prompts were withdrawn: nothing was sent")
    data = store.get(row.key)
    if hashlib.sha256(data).hexdigest() != row.sha256:
        raise QualityCheckError("the samples changed in the object store")
    samples = parse_samples(data)[: int(payload["max_samples"])]
    with Session(session.get_bind()) as audit_session:  # use() commits its audit row on its own
        secret = credentials.use(audit_session, _config["keys"], uuid.UUID(payload["credential_id"]),
                                 org_id=project.org_id, actor=f"worker:{ctx.worker_id}",
                                 purpose=f"quality check of {payload['model']} on {len(samples)} sample prompts")
    candidate, current, judge = payload["candidate_id"], payload["current_id"], payload["judge_model"]
    wins = ties = losses = 0
    rows, failures = [], []
    for i, sample in enumerate(samples):
        session.refresh(row)
        if row.removed_at is not None:  # consent withdrawn mid-check: stop sending, keep nothing
            raise QualityCheckError(f"the sample prompts were withdrawn after {i} of {len(samples)} samples; "
                                    "no result is kept")
        try:
            reference = sample["reference"] or _chat(secret, current, sample["messages"])
            answer = _chat(secret, candidate, sample["messages"])
            first = _judge(secret, judge, sample["messages"], answer, reference)    # candidate shown as A
            second = _judge(secret, judge, sample["messages"], reference, answer)   # candidate shown as B
        except (QualityCheckError, OSError, KeyError, ValueError, IndexError, TypeError) as e:
            failures.append(f"sample {i + 1}: {type(e).__name__}: {str(e)[:160]}")
            continue
        as_a = "win" if first == "A" else "loss" if first == "B" else "tie"
        as_b = "win" if second == "B" else "loss" if second == "A" else "tie"
        outcome = as_a if as_a == as_b else "tie"  # only a verdict that survives swapping the order counts
        wins, ties, losses = wins + (outcome == "win"), ties + (outcome == "tie"), losses + (outcome == "loss")
        rows.append({"sample": i + 1, "outcome": outcome, "verdicts": [as_a, as_b], "consistent": as_a == as_b,
                     "candidate_chars": len(answer), "reference_chars": len(reference),
                     "reference_given": sample["reference"] is not None})
        ctx.event(f"sample {i + 1}/{len(samples)}: {outcome}")
    n = wins + ties + losses
    if n == 0:
        raise QualityCheckError("no sample could be judged: " + "; ".join(failures[:3]))
    rate = (wins + ties / 2) / n
    neutral = judge.split("/", 1)[0] not in {current.split("/", 1)[0], candidate.split("/", 1)[0]}
    low, high = wilson(rate, n)
    now = datetime.now(UTC)
    result = {"model": payload["model"], "frontier_model": payload.get("frontier_model", ""), "candidate_id": candidate, "current_id": current, "judge_model": judge,
              "n": n, "wins": wins, "ties": ties, "losses": losses, "win_rate": round(rate, 3),
              "low": round(low, 3), "high": round(high, 3), "failed": len(failures), "failures": failures[:10],
              "evidence_id": str(row.id), "finished_at": now.isoformat(), "method": "measured on your prompts",
              "tier": "T1_profiled" if n >= 30 else "T0_prior",
              "judging": "both orders per pair; a verdict counts only if it survives the swap, else a tie",
              "judge_citation": JUDGE_CITATION,
              "judge_neutral": neutral,
              "note": (f"blind pairwise judging by {judge} "
                       + ("(neither model's vendor)" if neutral else "(chosen by you; it shares a vendor with one of the "
                          "models, so self-preference isn't ruled out)")
                       + " with a fixed rubric, both orders per pair; ties count half"
                       + ("" if n >= 30 else f"; only {n} samples judged, so read the interval, not the point"))}
    key = f"projects/{project.id}/quality_checks/{ctx.job_id}.json"
    store.put(key, json.dumps(result | {"samples": rows}, indent=2).encode())
    return result | {"artifact": key}


# --- reading results ----------------------------------------------------------------------

def result_key(model: str, frontier_model: str | None) -> str:
    """Results are per (candidate, the frontier model it was compared against): a check of llama against gpt-4.1
    says nothing about llama against claude."""
    return f"{model}|{normalize_model(frontier_model or '')}"


def latest(session: Session, project_id: uuid.UUID) -> dict[str, Any]:
    """{"results": {result_key: newest successful result, else the newest failure}, "running": [result_keys]}.
    A failed re-check never hides an earlier measurement: it rides along on it as last_error."""
    rows = session.scalars(select(Job).where(Job.project_id == project_id, Job.kind == JOB)
                           .order_by(Job.created_at.desc())).all()
    results: dict[str, Any] = {}
    running = []
    for job in rows:
        payload = job.payload or {}
        model, key = payload.get("model"), result_key(payload.get("model", ""), payload.get("frontier_model"))
        if job.status in (JobStatus.QUEUED, JobStatus.RUNNING):
            running.append(key)
        elif job.status is JobStatus.SUCCEEDED and job.result and "win_rate" not in results.get(key, {}):
            failed = results.get(key)  # a newer failure, if any
            results[key] = job.result | ({"last_error": failed["error"]} if failed else {})
        elif job.status is JobStatus.FAILED and key not in results:
            results[key] = {"model": model, "frontier_model": payload.get("frontier_model"), "error": job.error,
                            "finished_at": job.finished_at.isoformat() if job.finished_at else None}
    return {"results": results, "running": running}


# --- the API --------------------------------------------------------------------------------

class QualityCheckIn(BaseModel):
    model: str = Field(min_length=1, max_length=100)        # a catalog open-model id from the shortlist
    max_samples: int = Field(default=DEFAULT_SAMPLES, ge=5, le=MAX_SAMPLES)
    judge_model: str | None = Field(default=None, max_length=200)  # an OpenRouter id; default: a neutral vendor's
    frontier_model: str | None = Field(default=None, max_length=200)  # the model it would replace; default: the
    #                                                                    busiest frontier route


def register_routes(app: FastAPI, *, DB, CurrentUser, own_project, store: ObjectStore, **_: Any) -> None:
    from orbis.platform import roi
    from orbis.platform.models import Stage

    @app.get("/api/projects/{project_id}/quality-checks")
    def get_checks(project_id: uuid.UUID, user: CurrentUser, session: DB):
        project = own_project(session, user, project_id)
        samples = evidence.live(session, project.id, [EvidenceKind.EVAL_SAMPLES])
        key = session.scalars(select(Credential).where(Credential.org_id == project.org_id,
                                                       Credential.kind == CREDENTIAL_KIND,
                                                       Credential.revoked_at.is_(None))).first()
        return latest(session, project.id) | {
            "samples": [evidence.evidence_json(r) for r in samples], "has_key": key is not None,
            "supported_models": sorted(OPENROUTER_IDS)}

    @app.post("/api/projects/{project_id}/quality-checks", status_code=202)
    def start_check(project_id: uuid.UUID, body: QualityCheckIn, user: CurrentUser, session: DB):
        project = own_project(session, user, project_id)
        if body.model not in OPENROUTER_IDS:
            raise HTTPException(422, f"{body.model} can't be checked yet: no hosted version is known")
        samples = evidence.live(session, project.id, [EvidenceKind.EVAL_SAMPLES])
        if not samples:
            raise HTTPException(422, "share sample prompts first: upload an eval_samples file (JSON lines)")
        row = samples[-1]
        try:
            parse_samples(store.get(row.key))
        except QualityCheckError as e:
            raise HTTPException(422, str(e)) from None
        key = session.scalars(select(Credential).where(
            Credential.org_id == project.org_id, Credential.kind == CREDENTIAL_KIND, Credential.revoked_at.is_(None))
            .order_by(Credential.created_at.desc())).first()
        if key is None:
            raise HTTPException(422, f"store an OpenRouter key first (credential kind {CREDENTIAL_KIND})")
        from orbis.platform import stages
        fingerprints = roi.artifact(store, stages.shown_run(session, project.id, Stage.PROFILED), "fingerprints.json") \
            or {"routes": []}
        frontier = [r for r in fingerprints["routes"]
                    if r["provider"] in ("openai", "anthropic", "google", "azure_openai", "bedrock")]
        if body.frontier_model:
            wanted = normalize_model(body.frontier_model)
            current = next((r for r in frontier if normalize_model(r["model"]) == wanted), None)
            if current is None:
                raise HTTPException(422, f"no traffic route for {body.frontier_model} in the fingerprint")
        else:
            current = max(frontier, key=lambda r: (r.get("requests_per_month") or {}).get("amount", 0), default=None)
        if current is None:
            raise HTTPException(422, "run Profiled first: the check compares against the model you run today")
        current_id = frontier_openrouter_id(current["provider"], current["model"])
        job = jobs.enqueue(session, JOB, {
            "project_id": str(project.id), "model": body.model, "frontier_model": normalize_model(current["model"]),
            "candidate_id": OPENROUTER_IDS[body.model],
            "current_id": current_id, "judge_model": body.judge_model or neutral_judge(current_id, OPENROUTER_IDS[body.model]),
            "evidence_id": str(row.id),
            "credential_id": str(key.id), "max_samples": body.max_samples},
            project_id=project.id, max_attempts=1)
        session.commit()
        return {"job_id": str(job.id), "model": body.model, "frontier_model": normalize_model(current["model"]),
                "current": current_id,
                "judge": body.judge_model or neutral_judge(current_id, OPENROUTER_IDS[body.model]), "samples": row.name}

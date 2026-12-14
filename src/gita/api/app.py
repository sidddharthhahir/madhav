"""FastAPI surface over the pipeline.

The index and SQLite connection are built once at startup, not per request --
rebuilding BM25 on every call would dominate latency and defeat the point of an
in-process index.
"""

import hmac
import json
import os
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ..env import load_env
from ..pipeline import Pipeline

# Before anything below constructs an Anthropic client (the lifespan's
# Pipeline(), below). Module-level, not inside lifespan(): uvicorn imports
# this module once at startup, so this is the earliest point that runs, and
# it must run before ANY code path in this file or its dependents does.
load_env()

WEB_ROOT = Path(__file__).resolve().parents[3] / "frontend" / "web"

# Read at import, not per request: this decides how the pipeline is built.
RERANK_ENABLED = os.environ.get("MADHAV_RERANK", "").strip() in ("1", "true", "yes")

# Public-demo mode closes two gaps that don't matter for a single-user
# desktop app but do matter the moment this listens on the public internet:
#   1. History and saved verses are one shared SQLite table with no
#      per-visitor isolation -- fine for one person on localhost, a privacy
#      and integrity problem for a public demo where any visitor could read
#      or delete another visitor's (or your own) saved notes.
#   2. The free retrieval endpoints (/search, /preview, /counterpoint,
#      /dilemma, /read, /chapters, /verse) have no rate limit at all --
#      harmless locally, an open door for a scraper or a broken client to
#      peg the process once this is reachable by anyone.
# Off by default: setting nothing changes how the app behaves for you
# locally. MADHAV_TOKEN becomes mandatory the moment this is on -- see the
# check right after ASK_TOKEN is read, below -- because a public demo with
# an unguarded /ask means anyone who finds the URL can spend your API key.
PUBLIC_DEMO = os.environ.get("MADHAV_PUBLIC_DEMO", "").strip() in ("1", "true", "yes")
FREE_RATE_LIMIT = int(os.environ.get("MADHAV_FREE_PER_MIN", "30"))

_state: dict = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    # threaded=True because FastAPI dispatches these sync endpoints to a worker
    # threadpool, so the connection opened here is used from other threads.
    # Nothing on the request path actually queries SQLite -- the pipeline holds
    # the index, records, valid ids and language list in memory -- but the flag
    # keeps a stray query from raising instead of silently working.
    # use_dense=True fuses in local Ollama embeddings via RRF; it degrades to
    # BM25 alone if Ollama isn't running or embeddings haven't been built, so
    # this is safe to leave on even where that setup step was skipped.
    # Reranking is the opposite case and so defaults OFF: it is the only
    # retrieval step that spends money, and its benefit has not been measured
    # (see retrieval/rerank.py). MADHAV_RERANK=1 turns it on.
    _state["pipeline"] = _build_pipeline()
    yield
    pipeline = _state.pop("pipeline", None)
    if pipeline is not None:
        pipeline.close()


_pipeline_lock = threading.Lock()


def _build_pipeline() -> Pipeline:
    kw = {"model": MODEL_OVERRIDE} if MODEL_OVERRIDE else {}
    return Pipeline(threaded=True, use_dense=True, use_rerank=RERANK_ENABLED, **kw)


def get_pipeline() -> Pipeline:
    # Normally built in lifespan(). Serverless hosts (Vercel) may not run
    # lifespan events, so build it on first use there instead.
    pipeline = _state.get("pipeline")
    if pipeline is None:
        with _pipeline_lock:
            pipeline = _state.get("pipeline")
            if pipeline is None:
                pipeline = _state["pipeline"] = _build_pipeline()
    return pipeline


def _client_ip(request: Request) -> str:
    """The visitor's address. Behind Vercel's proxy, request.client is the
    proxy, so take the first X-Forwarded-For hop there (Render is handled by
    uvicorn --proxy-headers instead)."""
    if os.environ.get("VERCEL"):
        fwd = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        if fwd:
            return fwd
        real = request.headers.get("x-real-ip", "").strip()
        if real:
            return real
    return request.client.host if request.client else "unknown"


app = FastAPI(
    title="Gita Wisdom API",
    version="0.1.0",
    description=(
        "Cited retrieval over the Bhagavad Gita. Every answer cites verses "
        "that were actually retrieved for the question; citations are "
        "validated before the answer is returned."
    ),
    lifespan=lifespan,
)


class AskRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=2000,
                          examples=["why do I resent people I have never met online"])
    k: int | None = Field(None, ge=1, le=20,
                          description="how many verses to ground on")


class AskResponse(BaseModel):
    ok: bool
    cached: bool = False
    status: str
    question: str
    answer: str
    language: str
    citations: list[str]
    retrieved: list[dict]
    attempts: int
    detail: str = ""
    usage: dict = Field(default_factory=dict)
    timings: dict = Field(default_factory=dict)
    rerank: dict = Field(default_factory=dict)


@app.get("/health")
def health():
    return get_pipeline().health()


# /ask is the only endpoint that spends money -- two model calls per request,
# a few cents each. Everything else reads local data and is free. Left
# unguarded, anyone who can reach the port can drain the account attached to
# the key, and a runaway client can do it by accident.
#
# A fixed window per client, in memory: this is a single-process, single-user
# desktop app, so a shared counter is the right size of solution. It is a
# spend guard, not a security control -- it will not stop someone determined,
# and it is no substitute for authentication if this is ever exposed beyond
# localhost.
# Optional shared secret. Unset (the default) means no auth, which is right
# for a single-user app bound to localhost -- demanding a token to talk to
# your own machine is friction with no threat model behind it. Set it the
# moment this listens on anything else: the rate limiter is a spend guard and
# says so, it is not access control.
#
# Compared with compare_digest so a wrong token cannot be recovered by timing
# how long the rejection takes.
ASK_TOKEN = os.environ.get("MADHAV_TOKEN", "").strip()

if PUBLIC_DEMO and not ASK_TOKEN:
    raise RuntimeError(
        "MADHAV_PUBLIC_DEMO is set but MADHAV_TOKEN is not -- refusing to "
        "start. Public demo mode requires /ask to be gated behind a token "
        "only you hold, or anyone who finds this URL can spend your "
        "Anthropic API key."
    )

ASK_RATE_LIMIT = int(os.environ.get("MADHAV_ASK_PER_HOUR", "60"))

# Free demo questions on the server's key. Off (0) by default: without it the
# public demo is bring-your-own-key only, exactly as before. When set, a
# visitor with no token and no key of their own may ask this many questions
# per rolling 24h on the server key, and the whole demo stops spending after
# MADHAV_DEMO_DAILY_CAP free answers in 24h across all visitors. Both are
# spend guards layered under the Anthropic workspace's own monthly spend
# limit, which is the real ceiling -- set that too.
DEMO_FREE_PER_DAY = int(os.environ.get("MADHAV_DEMO_FREE_PER_DAY", "0"))
DEMO_DAILY_CAP = int(os.environ.get("MADHAV_DEMO_DAILY_CAP", "40"))
_demo_calls: dict[str, deque] = {}
_demo_all: deque = deque()
_demo_lock = threading.Lock()

# Optional model override, e.g. a cheaper model for a public demo.
MODEL_OVERRIDE = os.environ.get("MADHAV_MODEL", "").strip()
_ask_calls: dict[str, deque] = {}
_ask_lock = threading.Lock()

_free_calls: dict[str, deque] = {}
_free_lock = threading.Lock()


def _rate_limit_free(request: Request) -> None:
    """Per-IP rate limit for the free retrieval endpoints.

    Only active in public-demo mode (see PUBLIC_DEMO above) -- local and
    self-hosted use stays intentionally unlimited, same as it always was.
    """
    if not PUBLIC_DEMO or FREE_RATE_LIMIT <= 0:
        return
    who = _client_ip(request)
    now = time.monotonic()
    with _free_lock:
        for addr in [a for a, d in _free_calls.items()
                     if a != who and (not d or now - d[-1] > 60)]:
            del _free_calls[addr]
        seen = _free_calls.setdefault(who, deque())
        while seen and now - seen[0] > 60:
            seen.popleft()
        if len(seen) >= FREE_RATE_LIMIT:
            retry = int(60 - (now - seen[0])) + 1
            raise HTTPException(
                status_code=429,
                detail=("Rate limit reached: %d requests per minute on this "
                        "public demo." % FREE_RATE_LIMIT),
                headers={"Retry-After": str(retry)},
            )
        seen.append(now)


def _block_in_public_demo() -> None:
    """History and saved verses are shared, unisolated state -- see
    PUBLIC_DEMO above for why that's not safe to expose to visitors."""
    if PUBLIC_DEMO:
        raise HTTPException(
            status_code=404,
            detail=("History and saved verses are disabled on this public "
                     "demo (shared state, no per-visitor isolation). Run "
                     "Madhav locally for personal use."),
        )


def _byok_client(request: Request):
    """Build a per-request Anthropic client from a visitor-supplied key.

    Bring-your-own-key: a visitor's own key funds their own question,
    never touches ANTHROPIC_API_KEY, and is never logged or persisted --
    read once off the request, handed to the SDK, discarded when the
    request ends. Returns None (fall back to the server key, if any) when
    no key was supplied.
    """
    key = request.headers.get("x-anthropic-key", "").strip()
    if not key:
        return None
    import anthropic
    return anthropic.Anthropic(api_key=key)


def _require_token(request: Request, *, byok: bool = False) -> str:
    """Returns who pays: "byok", "owner", or "demo" (a capped free question)."""
    if byok:
        # A visitor who brought their own key has nothing of yours at risk,
        # so there's nothing here for the token to protect.
        return "byok"
    if not ASK_TOKEN:
        return "owner"
    sent = request.headers.get("x-madhav-token", "")
    if sent and hmac.compare_digest(sent, ASK_TOKEN):
        return "owner"
    if PUBLIC_DEMO and DEMO_FREE_PER_DAY > 0 and not sent:
        return "demo"
    raise HTTPException(status_code=401,
                        detail="missing or invalid X-Madhav-Token")


# What a visitor sees when a free demo question can't be paid for (credit
# balance used up, workspace spend limit reached, provider down): a calm
# message instead of a raw API error.
_DEMO_RESTING = {"ok": False, "status": "demo_resting", "answer": "", "attempts": 0,
                 "language": "en", "citations": [], "retrieved": [], "detail": ""}


def _provider_error(exc: Exception) -> bool:
    try:
        import anthropic
    except ImportError:
        return False
    return isinstance(exc, anthropic.APIError)


def _demo_quota(request: Request) -> None:
    """Spend one free demo question, or refuse with 429."""
    who = _client_ip(request)
    now = time.monotonic()
    day = 24 * 3600
    with _demo_lock:
        for addr in [a for a, d in _demo_calls.items()
                     if a != who and (not d or now - d[-1] > day)]:
            del _demo_calls[addr]
        while _demo_all and now - _demo_all[0] > day:
            _demo_all.popleft()
        seen = _demo_calls.setdefault(who, deque())
        while seen and now - seen[0] > day:
            seen.popleft()
        if len(_demo_all) >= DEMO_DAILY_CAP:
            raise HTTPException(
                status_code=429,
                detail=("Today's free questions on this demo are used up. "
                        "Try again tomorrow, or add your own Anthropic key."),
                headers={"Retry-After": str(int(day - (now - _demo_all[0])) + 1)})
        if len(seen) >= DEMO_FREE_PER_DAY:
            raise HTTPException(
                status_code=429,
                detail=("You've used your %d free questions for today. "
                        "Try again tomorrow, or add your own Anthropic key."
                        % DEMO_FREE_PER_DAY),
                headers={"Retry-After": str(int(day - (now - seen[0])) + 1)})
        seen.append(now)
        _demo_all.append(now)


def _rate_limit_ask(request: Request) -> None:
    if ASK_RATE_LIMIT <= 0:            # 0 disables the guard entirely
        return
    who = _client_ip(request)
    now = time.monotonic()
    with _ask_lock:
        # Drop clients whose window has fully expired. Without this the dict
        # keeps one entry per address seen since start-up forever -- invisible
        # for one person on localhost, an unbounded leak for anything exposed.
        for addr in [a for a, d in _ask_calls.items()
                     if a != who and (not d or now - d[-1] > 3600)]:
            del _ask_calls[addr]

        seen = _ask_calls.setdefault(who, deque())
        while seen and now - seen[0] > 3600:
            seen.popleft()
        if len(seen) >= ASK_RATE_LIMIT:
            retry = int(3600 - (now - seen[0])) + 1
            raise HTTPException(
                status_code=429,
                detail=("Rate limit reached: %d answers per hour. Retrieval and "
                        "/preview are free and unaffected. Set "
                        "MADHAV_ASK_PER_HOUR to change this." % ASK_RATE_LIMIT),
                headers={"Retry-After": str(retry)},
            )
        seen.append(now)


@app.post("/ask", response_model=AskResponse)
def ask(req: AskRequest, request: Request):
    user_client = _byok_client(request)
    payer = _require_token(request, byok=user_client is not None)
    _rate_limit_ask(request)
    pipeline = get_pipeline()

    # A repeat of the same question under the same model, prompt and k cannot
    # produce a differently-validated answer, so serve the stored one rather
    # than paying twice -- true regardless of whose key funded the original
    # answer, so this cache is shared across server-funded and BYOK callers.
    # Cache-served answers are not re-logged to history -- the original ask
    # is already there.
    hit = pipeline.cached_answer(req.question, req.k or pipeline.max_verses)
    if hit is not None:
        hit["cached"] = True
        return hit
    if payer == "demo":
        _demo_quota(request)

    try:
        result = pipeline.ask(req.question, k=req.k, client=user_client)
    except Exception as exc:                          # noqa: BLE001
        if payer == "demo" and _provider_error(exc):
            return _DEMO_RESTING | {"question": req.question}
        raise
    pipeline.store_answer(req.question, req.k or pipeline.max_verses, result)
    # Recorded regardless of ok/failed -- the frontend's history row already
    # renders a status dot for both cases, so both were always meant to be
    # logged. This was previously never called at all: the history table,
    # GET /history, and the sidebar UI all existed with nothing writing to
    # them, so a page reload had no conversation to restore.
    pipeline.record_history(result)
    out = result.to_dict()
    out.pop("plan", None)             # internal; not part of the contract
    return out


@app.post("/ask/stream")
def ask_stream(req: AskRequest, request: Request):
    """Server-sent events version of /ask.

    Same cost and the same rate limit -- this is the identical pipeline, just
    reported as it goes. `delta` frames are PROVISIONAL: citations cannot be
    validated until an answer is complete, so a client must render them as
    unverified, must clear everything on `reset`, and must only treat the
    payload of `done` as a checked answer. /ask remains for callers that want
    the simple all-or-nothing contract.
    """
    user_client = _byok_client(request)
    payer = _require_token(request, byok=user_client is not None)
    _rate_limit_ask(request)
    pipeline = get_pipeline()
    k = req.k or pipeline.max_verses
    # Same answer cache as /ask: a repeat question is served instantly and
    # costs nothing (and spends no free demo question).
    hit = pipeline.cached_answer(req.question, k)
    if hit is None and payer == "demo":
        _demo_quota(request)

    def frames():
        if hit is not None:
            hit["cached"] = True
            hit.pop("plan", None)
            yield "event: done\ndata: %s\n\n" % json.dumps(hit)
            return
        try:
            for kind, payload in pipeline.ask_stream(req.question, k=req.k, client=user_client):
                if kind in ("done", "failed"):
                    if kind == "done":
                        pipeline.store_answer(req.question, k, payload)
                    body = payload.to_dict()
                    body.pop("plan", None)
                else:
                    body = payload
                yield "event: %s\ndata: %s\n\n" % (kind, json.dumps(body))
        except Exception as exc:                      # noqa: BLE001
            # The response has already begun, so a raised exception would just
            # truncate the stream with no explanation. Report it in-band.
            if payer == "demo" and _provider_error(exc):
                body = _DEMO_RESTING | {"question": req.question}
            else:
                body = {"ok": False, "status": "error", "detail": str(exc)}
            yield "event: failed\ndata: %s\n\n" % json.dumps(body)

    return StreamingResponse(
        frames(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/preview", dependencies=[Depends(_rate_limit_free)])
def preview(req: AskRequest):
    """Retrieval + grounding context with no model calls. Costs nothing."""
    return get_pipeline().preview(req.question, k=req.k)


class CounterpointRequest(BaseModel):
    verse_ids: list[str] = Field(..., min_length=1, max_length=40,
                                 description="the verses an answer was grounded on")
    k: int = Field(5, ge=1, le=12)


@app.post("/counterpoint", dependencies=[Depends(_rate_limit_free)])
def counterpoint(req: CounterpointRequest):
    """The verses that face the other way from a given set.

    No model call, so it's outside the /ask spend guard -- but it does sit
    behind the free-endpoint rate limiter in public-demo mode, same as the
    other retrieval-only routes. It is one more local retrieval against a
    query built from the corpus's own stance text -- see
    retrieval/counterpoint.py.
    """
    return get_pipeline().counterpoint(req.verse_ids, k=req.k)


class DilemmaRequest(BaseModel):
    option_a: str = Field(..., min_length=1, max_length=400,
                          examples=["take the job in another city"])
    option_b: str = Field(..., min_length=1, max_length=400,
                          examples=["stay near my parents as they age"])
    k: int = Field(5, ge=1, le=10)


@app.post("/dilemma", dependencies=[Depends(_rate_limit_free)])
def dilemma(req: DilemmaRequest):
    """Dharma-sankata: verses for each side of a choice, and for both.

    Free, like /counterpoint and /preview -- two local retrievals, no model
    call, so it sits outside the /ask spend guard (the free-endpoint rate
    limiter still applies in public-demo mode).
    """
    return get_pipeline().dilemma(req.option_a, req.option_b, k=req.k)


@app.get("/verse/{verse_id}", dependencies=[Depends(_rate_limit_free)])
def verse(verse_id: str):
    record = get_pipeline().verse(verse_id)
    if record is None:
        raise HTTPException(status_code=404, detail="no such verse: %s" % verse_id)
    return record


@app.get("/search", dependencies=[Depends(_rate_limit_free)])
def search(q: str, k: int = 8):
    """Raw lexical search. Diagnostic surface, no model calls."""
    pipeline = get_pipeline()
    return {
        "query": q,
        "hits": [
            {"verse_id": h.doc_id, "rank": h.rank, "score": round(h.score, 3),
             "enriched": h.meta.get("enriched", False),
             "terms": [t for t, _ in pipeline.index.explain(q, h.doc_id)[:6]]}
            for h in pipeline.retrieve(q, k)
        ],
    }


# -- sidebar state ---------------------------------------------------------

@app.get("/chapters", dependencies=[Depends(_rate_limit_free)])
def chapters():
    return get_pipeline().chapters()


@app.get("/chapters/{chapter}", dependencies=[Depends(_rate_limit_free)])
def chapter_verses(chapter: int):
    if not 1 <= chapter <= 18:
        raise HTTPException(status_code=404, detail="chapters run 1-18")
    return get_pipeline().chapter_verses(chapter)


@app.get("/read/{chapter}", dependencies=[Depends(_rate_limit_free)])
def read_chapter(chapter: int):
    """One chapter with everything the immersive reader needs. Free."""
    if not 1 <= chapter <= 18:
        raise HTTPException(status_code=404, detail="chapters run 1-18")
    return get_pipeline().read_chapter(chapter)


@app.get("/history", dependencies=[Depends(_block_in_public_demo)])
def history(limit: int = 30):
    return get_pipeline().history(limit)


@app.delete("/history/{entry_id}", dependencies=[Depends(_block_in_public_demo)])
def delete_history(entry_id: int):
    if not get_pipeline().delete_history(entry_id):
        raise HTTPException(status_code=404, detail="no such history entry")
    return {"deleted": entry_id}


@app.delete("/history", dependencies=[Depends(_block_in_public_demo)])
def clear_history():
    return {"cleared": get_pipeline().clear_history()}


@app.get("/saved", dependencies=[Depends(_block_in_public_demo)])
def saved():
    return get_pipeline().saved()


class SaveRequest(BaseModel):
    verse_id: str
    note: str | None = None


@app.post("/saved", dependencies=[Depends(_block_in_public_demo)])
def save_verse(req: SaveRequest):
    if not get_pipeline().save_verse(req.verse_id, req.note):
        raise HTTPException(status_code=404, detail="no such verse: %s" % req.verse_id)
    return {"saved": req.verse_id}


@app.delete("/saved/{verse_id}", dependencies=[Depends(_block_in_public_demo)])
def unsave_verse(verse_id: str):
    get_pipeline().unsave_verse(verse_id)
    return {"removed": verse_id}


# -- static UI -------------------------------------------------------------
# The app is served from the same origin as the API, so there is no CORS
# preflight on the normal path. The middleware below exists only for the case
# where the UI is served separately during development.

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173",
                   "http://localhost:8000", "http://127.0.0.1:8000"],
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["*"],
)

if WEB_ROOT.is_dir():
    # StaticFiles sends ETag/Last-Modified, but browsers apply heuristic
    # caching to HTML and JS when no explicit policy is given -- which meant
    # a returning visitor could keep running yesterday's app.js against
    # today's markup, with no error to explain the mismatch. There is no
    # build step here to hash filenames, so the frontend is served
    # must-revalidate instead: the conditional request still 304s when
    # nothing changed, so this costs a round trip, not bandwidth.
    class NoCacheStatic(StaticFiles):
        def file_response(self, *args, **kwargs):
            resp = super().file_response(*args, **kwargs)
            resp.headers["Cache-Control"] = "no-cache, must-revalidate"
            return resp

    app.mount("/static", NoCacheStatic(directory=WEB_ROOT), name="static")

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(
            WEB_ROOT / "index.html",
            headers={"Cache-Control": "no-cache, must-revalidate"},
        )

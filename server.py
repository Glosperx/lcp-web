"""lcp-web API: the paper's system on raw text, one language at a time.

  GET  /api/languages   the 11 languages, the system's Pearson r on each (B through llama.cpp, as
                        here) and on average, the levels, the hard limit (max_chars, 20000) and per
                        language the length above which the frontend asks for confirmation
                        (warn_chars: 2000, 700 for Japanese, which has ~3 times more content words
                        per character) with an estimate of the time per 1000 characters
  GET  /api/health      "loading" (503) while the CPU models load (~45 s), then "ok" with the active
                        and waiting texts, "gpu" ("idle": Gemma not loaded, "loading", "ready"),
                        "gpu_load_s" (how long the last load of Gemma took, an estimate before the
                        first) and, while it is loaded, the GPU's speed: "tok_s" from a fixed
                        probe (3 readings without KV reuse, after each load and after every
                        PROBE_IDLE_S idle seconds) and "slow" when it is below SLOW_TOK_S (the
                        model partly paged into shared memory by Windows; ~1000 tokens/s is normal
                        on the RTX 2070 SUPER), plus "last_text_tok_s" of the last finished text
                        (HEAD too, for uptime monitors). Never loads anything.
  POST /api/warm        the page, when it opens and while someone uses it: loads Gemma if it is not
                        loaded and keeps it loaded; answers as /api/health
  POST /api/analyze     {"lang": "en", "text": "..."} -> application/x-ndjson, one JSON object per
                        line: optionally {"type": "queued", "position": n}, {"type": "loading",
                        "est_s": s} when Gemma has to be loaded first, then "paragraphs", per
                        paragraph "sentences" (its sentence spans) and one "sentence" per finished
                        sentence (its words with offsets and "kind": content words with level,
                        score 0-1, lemma, Zipf frequency, A, B; "function" words as level 1
                        without a score; "other" words, proper nouns and numerals, with neither),
                        and "done" with the timings; {"type": "error"} if something fails.
                        Offsets count Unicode code points (Python str indices), not UTF-16 units.

  POST /api/auth        {"code": "..."} -> 200 if the access code is right, 401 if not

One worker thread owns the models (llama.cpp and torch are not used concurrently). Up to
ACTIVE_MAX texts run at once, taking turns sentence by sentence, so a short text is not held up by
a long one; further texts wait in a queue of at most QUEUE_MAX, and one address may have at most
PER_IP_MAX texts running or waiting. A stream that has nothing to say for 15 s sends
{"type": "ping"}. A client that disconnects cancels its text at the next reading. Texts are never
logged. Static files (stage 5) are served from static/ when it exists. A request body larger than
MAX_BODY (256 KiB; 20000 characters take at most ~240 KB of JSON) gets 413 before it is read. If
the models fail to load, the process exits, so that Docker's restart policy starts it again.

The GPU is left free while nobody uses the site: Gemma (~7.4 GB on the GPU) is loaded when the
page opens (/api/warm) or a text arrives, and freed after LCP_GPU_IDLE_S seconds (600) without
texts or warm calls; a text that arrives meanwhile waits for the load (~15-45 s) and gets a
"loading" event first. The encoders, stanza and the tokenizers stay in memory (CPU).
LCP_GPU_IDLE_S=0 loads Gemma at start and keeps it, as before.

Access: with LCP_ACCESS_CODE set, /api/languages and /api/analyze need the header X-Access-Code
(/api/analyze also takes it as "code" in the JSON body, so the page's POST needs no preflight);
10 wrong codes from one address in 10 minutes block it for the rest of the window. /api/health
stays open. CORS: LCP_CORS_ORIGINS (comma-separated) and LCP_CORS_REGEX, for a copy of the page
hosted elsewhere (Vercel); the page served by this server needs neither.
The visitor's address: with LCP_TRUST_PROXY=1 (default) the last entry of X-Forwarded-For, which a
proxy on the same machine sets (Tailscale Funnel, with the port bound to 127.0.0.1 in
docker-compose.yml, so nothing else can reach the server); with LCP_TRUST_PROXY=0, when the port
is reachable directly, the address of the connection, since a client can write any header.

  docker compose up -d          (docker-compose.yml, settings and secrets in .env)
Environment: LCP_STANZA_KEEP (stanza pipelines kept in memory, least recently used dropped; default
0 = all nine; the container then uses ~4.2 GB after loading, ~7.4 GB after some use),
LCP_ACTIVE_MAX (6), LCP_QUEUE_MAX (16),
LCP_PER_IP_MAX (2), LCP_ACCESS_CODE, LCP_CORS_ORIGINS, LCP_CORS_REGEX, LCP_TRUST_PROXY (1),
LCP_PROBE_IDLE_S (600), LCP_SLOW_TOK_S (700), LCP_GPU_IDLE_S (600), LCP_GPU_LAYERS (Gemma's layers
on the GPU; default from artifacts/params.json, 49 = all, which needs ~7.4 GB free; fewer run the
rest on the CPU, slower).
"""
import asyncio
import collections
import hmac
import json
import logging
import os
import queue
import threading
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, ValidationError

from lcp.pipeline import MAX_CHARS, Cancelled, Pipeline

ACTIVE_MAX = int(os.environ.get("LCP_ACTIVE_MAX", "6"))
QUEUE_MAX = int(os.environ.get("LCP_QUEUE_MAX", "16"))
PER_IP_MAX = int(os.environ.get("LCP_PER_IP_MAX", "2"))
ACCESS_CODE = os.environ.get("LCP_ACCESS_CODE", "")
FAIL_MAX, FAIL_WINDOW = 10, 600              # wrong access codes per address per 10 minutes
PING_S = 15.0
MAX_BODY = 256 * 1024
PROBE_IDLE_S = float(os.environ.get("LCP_PROBE_IDLE_S", "600"))
SLOW_TOK_S = float(os.environ.get("LCP_SLOW_TOK_S", "700"))
GPU_IDLE_S = float(os.environ.get("LCP_GPU_IDLE_S", "600"))
GPU_LOAD_EST_S = 45.0                          # shown before the first load is measured
GPU_LAYERS = int(os.environ["LCP_GPU_LAYERS"]) if os.environ.get("LCP_GPU_LAYERS") else None
TRUST_PROXY = os.environ.get("LCP_TRUST_PROXY", "1") != "0"
# Other sites allowed to call the API from a browser (set in .env; the page served here is the
# same origin and needs none of this). LCP_CORS_REGEX, e.g. for Vercel's preview deployments.
CORS_ORIGINS = [o.strip() for o in os.environ.get(
    "LCP_CORS_ORIGINS", "http://localhost:8000,http://127.0.0.1:8000").split(",") if o.strip()]
CORS_REGEX = os.environ.get("LCP_CORS_REGEX") or None
STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
log = logging.getLogger("lcp")


class Job:
    def __init__(self, lang, text):
        self.lang, self.text = lang, text
        self.events = queue.Queue()
        self.cancel = threading.Event()


WARM = object()                                # in the job queue: load Gemma, no text


class Worker:
    """The single thread that runs the pipeline. Up to ACTIVE_MAX texts are active at once and
    take turns one step at a time (a paragraph's segmentation or one sentence), so a short text
    sent while a long one runs is done in about its own time; further texts wait in a queue.
    The same thread loads Gemma when it is needed and frees it after GPU_IDLE_S idle seconds
    (llama.cpp is used from this thread only)."""

    def __init__(self):
        self.pipeline = None
        self.error = None
        self.jobs = queue.Queue()
        self.active = 0
        self.waiting = 0
        self.last_text_tok_s = None
        self.gpu = "idle"                          # idle / loading / ready
        self.gpu_load_s = GPU_LOAD_EST_S
        self.last_used = time.time()               # last text or warm call
        self.warm_pending = False
        self.lock = threading.Lock()
        threading.Thread(target=self._run, name="lcp-worker", daemon=True).start()

    def warm(self):
        """From /api/warm: an open page keeps Gemma loaded, and loads it if the GPU is idle."""
        self.last_used = time.time()
        with self.lock:
            if self.gpu != "idle" or self.warm_pending:
                return
            self.warm_pending = True
        self.jobs.put(WARM)

    def _ensure_gpu(self, job=None):
        if self.pipeline.gpu_loaded:
            return
        self.gpu = "loading"
        if job is not None:
            job.events.put({"type": "loading", "est_s": round(self.gpu_load_s)})
        try:
            secs = self.pipeline.load_gpu()
        except Exception:                            # noqa: BLE001
            log.exception("loading Gemma failed; exiting so that the container restarts")
            logging.shutdown()
            os._exit(1)
        self.gpu_load_s = secs
        self.gpu = "ready"
        log.warning("Gemma loaded in %.1fs (%s), %.0f tokens/s in the speed probe", secs,
                    {k: round(self.pipeline.load_seconds[k], 1) for k in ("gemma", "probe")},
                    self.pipeline.speed["tok_s"])
        if self.pipeline.speed["tok_s"] < SLOW_TOK_S:
            log.warning("GPU slow: %.0f tokens/s in the speed probe (model partly in shared GPU "
                        "memory?)", self.pipeline.speed["tok_s"])

    def _idle_timeout(self):
        """Seconds the idle worker may wait for a text before it has something to do (free
        Gemma, or measure the GPU's speed again); None while Gemma is not loaded."""
        if not self.pipeline.gpu_loaded:
            return None
        due = max(self.pipeline.speed["at"], self.last_used) + PROBE_IDLE_S
        if GPU_IDLE_S > 0:
            due = min(due, self.last_used + GPU_IDLE_S)
        return max(0.05, due - time.time())

    def _idle(self):
        if not self.pipeline.gpu_loaded:
            return
        now = time.time()
        if GPU_IDLE_S > 0 and now - self.last_used >= GPU_IDLE_S:
            self.pipeline.unload_gpu()
            self.gpu = "idle"
            log.warning("Gemma unloaded after %.0fs without texts", now - self.last_used)
        elif now - max(self.pipeline.speed["at"], self.last_used) >= PROBE_IDLE_S:
            self._probe()

    def _probe(self):
        try:
            sp = self.pipeline.probe()
            if sp["tok_s"] < SLOW_TOK_S:
                log.warning("GPU slow: %.0f tokens/s in the speed probe (model partly in shared "
                            "GPU memory?)", sp["tok_s"])
        except Exception as e:                       # noqa: BLE001
            log.error("speed probe failed: %s", type(e).__name__)

    def _finish(self, job, ev=None):
        if ev is not None:
            job.events.put(ev)
        job.events.put(None)
        self.last_used = time.time()
        with self.lock:
            self.active -= 1

    def _run(self):
        try:
            self.pipeline = Pipeline(
                gpu_layers=GPU_LAYERS,
                stanza_keep=int(os.environ.get("LCP_STANZA_KEEP", "0")),
                preload_stanza=os.environ.get("LCP_PRELOAD_STANZA", "1") == "1",
                lazy_gpu=GPU_IDLE_S > 0)
            log.warning("models loaded in %.1fs %s", self.pipeline.load_seconds["total"],
                        {k: round(v, 1) for k, v in self.pipeline.load_seconds.items()})
        except Exception as e:                       # noqa: BLE001
            self.error = f"{type(e).__name__}: {e}"
            # Docker restarts a container whose process exits, not one that is only unhealthy.
            log.exception("loading the models failed; exiting so that the container restarts")
            logging.shutdown()
            os._exit(1)
        if self.pipeline.gpu_loaded:                 # LCP_GPU_IDLE_S=0: loaded at start
            self.gpu = "ready"
            self.gpu_load_s = self.pipeline.load_seconds["gemma"]
            if self.pipeline.speed["tok_s"] < SLOW_TOK_S:
                log.warning("GPU slow: %.0f tokens/s in the speed probe (model partly in shared "
                            "GPU memory?)", self.pipeline.speed["tok_s"])
        self.last_used = time.time()
        turn = collections.deque()

        def admit(block, room=ACTIVE_MAX):
            # Admit waiting texts while fewer than `room` are in `turn`. Block only when nothing
            # is running; then, while Gemma is loaded, wake up to free it after GPU_IDLE_S idle
            # seconds or to measure the GPU's speed again after PROBE_IDLE_S (_idle).
            while len(turn) < room:
                wait = block and not turn
                try:
                    job = self.jobs.get(block=wait, timeout=self._idle_timeout() if wait else None)
                except queue.Empty:
                    if wait:
                        self._idle()
                        continue
                    return
                if job is WARM:
                    with self.lock:
                        self.warm_pending = False
                    self._ensure_gpu()
                    continue
                with self.lock:
                    self.waiting -= 1
                    self.active += 1
                self._ensure_gpu(job)
                self.last_used = time.time()
                job.gen = self.pipeline.analyze(job.lang, job.text, job.cancel)
                job.t0 = time.perf_counter()
                turn.append(job)

        while True:
            admit(block=True)
            job = turn.popleft()
            if job.cancel.is_set():
                job.gen.close()
                log.warning("analysis cancelled (client gone)")
                self._finish(job)
                continue
            try:
                ev = next(job.gen)
            except StopIteration:
                log.warning("analyzed %s: %d chars in %.1fs", job.lang, len(job.text),
                            time.perf_counter() - job.t0)
                self._finish(job)
                continue
            except Cancelled:
                log.warning("analysis cancelled (client gone)")
                self._finish(job)
                continue
            except Exception as e:                   # noqa: BLE001  (message only, never the text)
                log.error("analysis failed: %s", type(e).__name__)
                self._finish(job, {"type": "error",
                                   "message": f"analysis failed ({type(e).__name__})"})
                continue
            job.events.put(ev)
            if ev.get("type") == "done":
                t = ev.get("timings", {})
                if t.get("B_s"):
                    self.last_text_tok_s = t["evaluated_tokens"] / t["B_s"]
            # Only a scored sentence ends a turn: the paragraph list and a paragraph's
            # segmentation are cheap, so the same text goes on to its next sentence at once.
            if ev.get("type") in ("paragraphs", "sentences"):
                turn.appendleft(job)
            else:
                # a text sent meanwhile goes before this one; this one is out of `turn` now
                admit(block=False, room=ACTIVE_MAX - 1)
                turn.append(job)

    def submit(self, lang, text):
        with self.lock:
            if self.waiting >= QUEUE_MAX:
                return None, None
            ahead = max(0, self.waiting + self.active - ACTIVE_MAX + 1)
            self.waiting += 1
        job = Job(lang, text)
        self.jobs.put(job)
        return job, ahead


W = None


@asynccontextmanager
async def lifespan(app):
    global W
    W = Worker()
    yield


class BodyLimit:
    """413 for a request body over MAX_BODY, before the route reads and parses it (which FastAPI
    does before the access code is checked): by Content-Length at once, and for a chunked body
    as soon as the bytes received pass the limit."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        for k, v in scope["headers"]:
            if k == b"content-length" and (not v.isdigit() or int(v) > MAX_BODY):
                return await JSONResponse({"detail": f"request body over {MAX_BODY} bytes"},
                                          status_code=413)(scope, receive, send)
        seen = 0

        async def limited():
            nonlocal seen
            msg = await receive()
            if msg["type"] == "http.request":
                seen += len(msg.get("body", b""))
                if seen > MAX_BODY:          # FastAPI passes an HTTPException from here through
                    raise HTTPException(413, f"request body over {MAX_BODY} bytes")
            return msg

        return await self.app(scope, limited, send)


app = FastAPI(title="lcp-web", lifespan=lifespan, docs_url=None, redoc_url=None,
              openapi_url=None)
app.add_middleware(BodyLimit)                  # inside CORS, so a 413 still has the CORS headers
app.add_middleware(CORSMiddleware, allow_origins=CORS_ORIGINS, allow_origin_regex=CORS_REGEX,
                   allow_methods=["GET", "POST"], allow_headers=["Content-Type", "X-Access-Code"],
                   max_age=600)


class AnalyzeIn(BaseModel):
    lang: str
    text: str
    code: str = ""                   # the access code, if the X-Access-Code header is not sent


class AuthIn(BaseModel):
    code: str


async def body_of(request, model):
    """The JSON body as `model`, whatever its Content-Type. The page sends text/plain (a
    CORS-safelisted type) and the code in the body, so its POSTs are "simple" requests without a
    CORS preflight: one round trip less through the tunnel, which takes seconds on a slow relay.
    Invalid bodies get the same 422 as FastAPI's own validation."""
    try:
        return model.model_validate_json(await request.body() or b"{}")
    except ValidationError as e:
        raise RequestValidationError(e.errors(include_url=False)) from None


def client_ip(request):
    """The visitor's address. Behind a proxy on this machine (LCP_TRUST_PROXY=1: Tailscale Funnel,
    the port bound to 127.0.0.1) every request comes through it, and it puts the visitor's address
    last in X-Forwarded-For; earlier entries could be sent by the client and are ignored. With the
    port reachable directly (LCP_TRUST_PROXY=0) the header is ignored altogether."""
    if TRUST_PROXY:
        xff = request.headers.get("x-forwarded-for", "")
        parts = [x.strip() for x in xff.split(",") if x.strip()]
        if parts:
            return parts[-1]
    return request.client.host if request.client else "?"


class Gate:
    """The access code (LCP_ACCESS_CODE; no code = open) with a limit on wrong attempts, and the
    number of texts each address has running or waiting."""

    def __init__(self):
        self.lock = threading.Lock()
        self.fails = {}                 # address -> deque of the times of its recent wrong codes
        self.per_ip = collections.Counter()
        self.swept = time.time()

    def _sweep(self, now):
        """Forget the addresses whose wrong codes are all older than the window (at most once per
        window), so the dictionary does not grow with every address ever seen."""
        if now - self.swept < FAIL_WINDOW:
            return
        self.swept = now
        for ip in [ip for ip, f in self.fails.items() if now - f[-1] > FAIL_WINDOW]:
            del self.fails[ip]

    def check(self, ip, given):
        if not ACCESS_CODE:
            return
        now = time.time()
        with self.lock:
            self._sweep(now)
            f = self.fails.get(ip)
            while f and now - f[0] > FAIL_WINDOW:
                f.popleft()
            if f is not None and not f:
                del self.fails[ip]
            elif f and len(f) >= FAIL_MAX:
                raise HTTPException(429, "too many wrong access codes; try again later")
            if hmac.compare_digest(given.encode("utf-8"), ACCESS_CODE.encode("utf-8")):
                return
            if given:                                # an empty header is not an attempt
                self.fails.setdefault(ip, collections.deque()).append(now)
        raise HTTPException(401, "access code required")

    def acquire(self, ip):
        with self.lock:
            if self.per_ip[ip] >= PER_IP_MAX:
                return False
            self.per_ip[ip] += 1
            return True

    def release(self, ip):
        with self.lock:
            self.per_ip[ip] -= 1
            if self.per_ip[ip] <= 0:
                del self.per_ip[ip]


G = Gate()


def _ready():
    if W.error:
        raise HTTPException(500, "the models failed to load")
    if W.pipeline is None:
        raise HTTPException(503, "the models are still loading")
    return W.pipeline


@app.api_route("/api/health", methods=["GET", "HEAD"])  # HEAD: uptime monitors
def health():
    if W.error:
        return JSONResponse({"status": "error"}, status_code=500)
    if W.pipeline is None:
        return JSONResponse({"status": "loading"}, status_code=503)
    sp = W.pipeline.speed if W.gpu == "ready" else None   # a speed only for the loaded model
    return {"status": "ok", "gpu": W.gpu, "gpu_load_s": round(W.gpu_load_s),
            "active": W.active, "waiting": W.waiting, "access_code": bool(ACCESS_CODE),
            "tok_s": round(sp["tok_s"]) if sp else None,
            "slow": bool(sp and sp["tok_s"] < SLOW_TOK_S),
            "probe_age_s": round(time.time() - sp["at"]) if sp else None,
            "last_text_tok_s": None if W.last_text_tok_s is None else round(W.last_text_tok_s)}


class WarmIn(BaseModel):
    code: str = ""


@app.post("/api/warm")
async def warm(request: Request):
    """The page calls this when it opens and while someone uses it, so that Gemma is loaded (or
    stays loaded) by the time a text is sent. Same access code as /api/analyze."""
    body = await body_of(request, WarmIn)
    G.check(client_ip(request), request.headers.get("x-access-code", "") or body.code)
    if not W.error:
        W.warm()
    return health()


@app.post("/api/auth")
async def auth(request: Request):
    """Checks an access code (the frontend asks for it once, then sends it with each request)."""
    body = await body_of(request, AuthIn)
    G.check(client_ip(request), body.code)
    return {"ok": True}


@app.get("/api/languages")
def languages(request: Request):
    G.check(client_ip(request), request.headers.get("x-access-code", ""))
    return _ready().languages()


@app.post("/api/analyze")
async def analyze(request: Request):
    body = await body_of(request, AnalyzeIn)
    G.check(client_ip(request), request.headers.get("x-access-code", "") or body.code)
    p = _ready()
    if body.lang not in p.langs:
        raise HTTPException(400, f"unsupported language; one of {p.langs}")
    text = body.text
    if not text.strip():
        raise HTTPException(400, "empty text")
    if len(text) > MAX_CHARS:
        raise HTTPException(413, f"text longer than {MAX_CHARS} characters ({len(text)})")
    ip = client_ip(request)
    if not G.acquire(ip):
        raise HTTPException(429, f"at most {PER_IP_MAX} texts at once from one address")
    job, ahead = W.submit(body.lang, text)
    if job is None:
        G.release(ip)
        raise HTTPException(503, "too many texts waiting; try again in a minute")

    def next_event():
        # A ping when nothing happened for PING_S seconds: the tunnel and browsers may close a
        # connection that stays silent, and a queued text can wait longer than that.
        try:
            return job.events.get(timeout=PING_S)
        except queue.Empty:
            return {"type": "ping"}

    async def stream():
        try:
            if ahead:
                yield json.dumps({"type": "queued", "position": ahead}) + "\n"
            while True:
                ev = await asyncio.to_thread(next_event)
                if ev is None:
                    break
                yield json.dumps(ev, ensure_ascii=False) + "\n"
        finally:
            job.cancel.set()                         # no-op if the text is finished
            G.release(ip)

    return StreamingResponse(stream(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


if os.path.isdir(STATIC):
    from fastapi.staticfiles import StaticFiles

    class RevalidatedStatic(StaticFiles):
        # Without a Cache-Control header browsers guess a freshness from Last-Modified and keep an old
        # app.css or app.js for hours. no-cache makes them ask every time; unchanged files get a 304.
        def file_response(self, *args, **kwargs):
            resp = super().file_response(*args, **kwargs)
            resp.headers["Cache-Control"] = "no-cache"
            return resp

    app.mount("/", RevalidatedStatic(directory=STATIC, html=True), name="static")
else:
    @app.get("/", response_class=HTMLResponse)
    def root():
        return ("<!doctype html><meta charset=utf-8><title>lcp-web API</title>"
                "<p>lcp-web API. Status: <a href=/api/health>/api/health</a>.</p>")

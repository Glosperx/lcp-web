# lcp-web

A web interface for multilingual lexical complexity prediction. Given a text in one of eleven
languages, the system assigns every content word a complexity level from 1 to 5 and highlights it
accordingly. Selecting a word shows its part of speech, level, score and lemma.

Supported languages: Catalan, English, Filipino, French, German, Italian, Japanese, Portuguese,
Romanian, Sinhala and Spanish.

## Method

The site runs the system described in the accompanying paper. Each content word receives two
predictions. Signal A comes from ridge and gradient-boosting regressors trained on contextual
embeddings from three multilingual encoders (XLM-RoBERTa, LaBSE and multilingual E5). Signal B is a
rating produced by Gemma 4 12B, prompted with the word in its sentence and run through llama.cpp
with Google's quantisation-aware q4_0 weights. Both signals are standardised within each language
and then combined.

The setup is cross-lingual throughout. The signal A models applied to a language are trained
without any data from that language, and the fusion parameters are selected leave-one-language-out.

Only content words are scored, in line with the targets of the MLSP datasets. Function words are
given level 1 without consulting the models, and proper nouns, numerals and foreign words are left
unmarked.

## Reliability

Scores are relative to the language in which they are computed and should not be compared across
languages. Prediction quality also differs between languages. Pearson correlations of the fused
score on each language's test set are given below.

| Language   | r     | Language   | r     |
|------------|-------|------------|-------|
| English    | 0.870 | Italian    | 0.682 |
| Portuguese | 0.844 | French     | 0.653 |
| Japanese   | 0.781 | Catalan    | 0.563 |
| German     | 0.771 | Filipino   | 0.498 |
| Spanish    | 0.770 | Sinhala    | 0.426 |
| Romanian   | 0.746 |            |       |

The mean over the eleven languages is 0.691 (95% CI 0.677 to 0.704). These figures are for the
deployed configuration, where signal B comes from llama.cpp. They are therefore slightly different
from those in the paper, which reports a mean of 0.693.

## Repository structure

```
lcp/            segmentation, encoders, llama.cpp rater, fusion and the full pipeline
lcp_model/      model code from the paper's release, unchanged
artifacts/      exported signal A models and fusion parameters
server.py       FastAPI backend
static/         front end (plain HTML, CSS and JavaScript, no build step)
docker/         CUDA image, and a CPU image used for benchmarking
scripts/        model download, export, verification, benchmarks, site start and stop
bench/          benchmark texts and results
reference/      signal B for the test set computed with llama.cpp (no text)
```

The repository contains no text from the evaluation datasets. The benchmark texts are taken from
Wikipedia and are distributed under CC BY-SA 4.0 (see `bench/texts/README.md`).

## Running locally

Running the system requires an NVIDIA GPU with at least 8 GB of memory, a driver that supports
CUDA 12.6 (version 560 or newer, or a 535/550 datacenter driver) and Docker with GPU support
(NVIDIA Container Toolkit). The commands below assume a bash shell (Git Bash on Windows).

The image is published on the GitHub container registry as `ghcr.io/glosperx/lcp-web`, so nothing
has to be compiled. It contains native code for Turing, Ampere and Hopper GPUs (RTX 20xx to 40xx,
T4, A10, A100, L4, H100); on newer GPUs the driver compiles the kernels on first start, which takes
a few minutes. The models are not in the image: the two `run_cuda.sh` commands download them once
into Docker volumes.

```bash
docker compose pull                                              # the image (2.2 GB)
HF_ONLINE=1 docker/run_cuda.sh python scripts/fetch_models.py    # Gemma GGUF (7 GB), tokenizer, encoders
HF_ONLINE=1 docker/run_cuda.sh python -m lcp.segment --prepare   # stanza models
cp .env.example .env
docker compose up -d
```

The interface is then served at http://localhost:8000. Loading the models takes under a minute,
during which `/api/health` returns 503. The same steps work on any machine that meets the
requirements above: the page uses the API of the server that serves it, whatever its address.

Everything that differs between machines is set in `.env` (each setting is explained in
`.env.example`), so the code stays the same everywhere:

- `LCP_BIND`, `LCP_PORT`: by default the site listens on 127.0.0.1:8000, this machine only. To
  reach it from the internet, put a tunnel in front of it (for example `tailscale funnel --bg
  8000`). `LCP_BIND=0.0.0.0` opens it to the network directly; then set `LCP_TRUST_PROXY=0`, so
  that visitors cannot fake their address in `X-Forwarded-For`.
- `LCP_GPU_LAYERS`: by default all of Gemma is on the GPU, which needs about 7.4 GB free. On a
  smaller card, fewer layers fit and the rest runs on the CPU, several times slower.
- `LCP_SLOW_TOK_S`: the speed below which the page says the server is slower than usual. The
  default suits an RTX 2070 SUPER; on another card, read `tok_s` in `/api/health` once and set
  about 70% of it.
- `LCP_CORS_ORIGINS`, `LCP_CORS_REGEX`: only for a copy of `static/` hosted on another site (such
  as Vercel) that calls this server. Such a copy calls the address in `PUBLIC_API` at the top of
  `static/app.js`.

The GPU is used only while someone uses the site. The language model (Gemma, about 7.4 GB of GPU
memory) is loaded when the page is opened or a text arrives, which takes about 45 seconds, and is
freed after 10 minutes without texts. A text sent while it loads waits, and the page says so. The
other models run on the CPU and stay loaded. `LCP_GPU_IDLE_S` in `.env` sets the idle time in
seconds; 0 loads the model at start and keeps it loaded.

To build the image yourself instead of pulling it, run `docker compose build` (`docker/Dockerfile.cuda`,
about 40 minutes, most of it compiling llama.cpp).

On Windows, if other applications leave too little free GPU memory when the model loads, the
driver moves part of it into system memory and analysis becomes two to three times slower. This
shows up in `/api/health` as a low `tok_s` value; around 1000 is normal on an RTX 2070 SUPER.

## API

| Endpoint              | Description                                                       |
|-----------------------|-------------------------------------------------------------------|
| `GET /api/languages`  | Supported languages and text length limits                        |
| `POST /api/analyze`   | Takes `{"lang": "en", "text": "..."}` and streams results as NDJSON, one line per completed sentence |
| `GET /api/health`     | Returns 503 while the models load, then whether the GPU model is loaded (`gpu`: idle, loading or ready) and, when it is, GPU throughput. Never loads anything |
| `POST /api/warm`      | Loads the GPU model if it is idle and keeps it loaded; called by the page. Answers as `/api/health` |
| `POST /api/auth`      | Verifies the access code, when one is configured in `.env`        |

Texts may be up to 20,000 characters long. Up to six texts are processed concurrently, and they
are interleaved sentence by sentence so that a short text is not held back by a long one.
Submitted texts are not logged.

## Deployment

The front end is a static site hosted on Vercel from `static/`. The API runs on a single
workstation GPU and is exposed through Tailscale Funnel, which also serves the same page. On
Windows, `scripts/site_start.cmd` and `scripts/site_stop.cmd` start and stop the service with
checks (free GPU memory, health, Funnel when Tailscale is installed, GPU speed); elsewhere,
`docker compose up -d` and `docker compose stop` do the same.

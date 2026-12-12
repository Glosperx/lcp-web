#!/usr/bin/env bash
# Runs a command in the CUDA image (ghcr.io/glosperx/lcp-web, as in docker-compose.yml; docker run
# pulls it the first time; LCP_IMAGE= picks another), for example:
#   docker/run_cuda.sh python scripts/fit_gpu_layers.py
#   GPU=0 docker/run_cuda.sh python scripts/bench_cpu.py --skip-a ...     # x86 CPU only
#   HF_ONLINE=1 docker/run_cuda.sh hf download ...                       # downloads
#   PORT=8000 docker/run_cuda.sh uvicorn server:app --host 0.0.0.0 --port 8000   # the API
#
# Mounts: this repo at /app; the named volume lcp-hf at /hf/hub (the Hugging Face cache, on the
# Docker VM's own disk rather than /mnt/c, so the 7 GB GGUF reads fast), read-only unless
# HF_ONLINE=1, which also lifts HF_HUB_OFFLINE; the named volume lcp-stanza at /stanza; the paper's
# release/ read-only at /paper/release, from the worktree of branch lcp_model next to this repo
# (../lcp-paper, override with PAPER=), when it exists. Its symlinks are replaced there by copies,
# since Git for Windows checks them out as text files.
# GPU=0 runs without --gpus: the container sees no GPU at all, so llama.cpp cannot move work to it
# even with n_gpu_layers=0. The image loads its CUDA backend as a module and skips it when there is
# no libcuda.so.1; the stub directory on LD_LIBRARY_PATH is for the older lcp-web:cuda image, which
# linked CUDA in and needed the toolkit's driver stub there.
set -euo pipefail
export MSYS_NO_PATHCONV=1          # Git Bash on Windows: leave /app, /hf/hub as they are
REPO="$(cd "$(dirname "$0")/.." && (pwd -W 2>/dev/null || pwd))"
TTY="-i"
[ -t 0 ] && [ -t 1 ] && TTY="-it"
ARGS=()
HF_MODE=ro
if [ "${HF_ONLINE:-0}" = 1 ]; then
  HF_MODE=rw
  ARGS+=(-e HF_HUB_OFFLINE=0)
fi
PAPER="${PAPER:-$(cd "$(dirname "$0")/../../lcp-paper" 2>/dev/null && (pwd -W 2>/dev/null || pwd) || true)}"
if [ -n "$PAPER" ] && [ -d "$PAPER/release" ]; then
  ARGS+=(-v "$PAPER/release":/paper/release:ro)
fi
if [ -n "${PORT:-}" ]; then          # PORT=8000 publishes the API (server.py listens on 8000)
  ARGS+=(-p "$PORT":8000)
fi
if [ "${GPU:-1}" = 1 ]; then
  ARGS+=(--gpus all)
else
  ARGS+=(-e LD_LIBRARY_PATH=/opt/cuda-stub)
fi
exec docker run --rm $TTY "${ARGS[@]}" \
  -v "$REPO":/app \
  -v lcp-hf:/hf/hub:$HF_MODE \
  -v lcp-stanza:/stanza \
  "${LCP_IMAGE:-ghcr.io/glosperx/lcp-web:cuda-1}" "$@"

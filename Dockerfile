# syntax=docker/dockerfile:1.7
#
# Amicyt — Indian Stock Market AI. One image, several roles.
#
# The same image runs every process this repo has, because they all import the same tree
# (orchestrator/ + db/ + data_pipeline/ + prediction_engine/) and differ only in entrypoint:
#
#   default      uvicorn backend.main:app     — FastAPI: the Tailwind UI at / plus the API
#   streamlit    streamlit run frontend/app.py — the zero-JS fallback UI
#   pipeline     python -m data_pipeline.run_daily — the nightly refresh/scan/monitor
#   tests        pytest                        — the regression suite
#
# See docker-compose.yml, which wires all four.
#
# NOT in this image: a database. State lives in Supabase (hosted Postgres + PostgREST), reached
# over HTTPS via SUPABASE_URL — so there is no local Postgres service to run and no volume to
# persist. The container is stateless; it can be killed and replaced at any time.

# ----------------------------------------------------------------- builder
# Deps are built in a throwaway stage so the compilers never ship. Everything lands in a venv at
# /opt/venv, which the runtime stage copies wholesale — one directory, one COPY, no pip at runtime.
FROM python:3.12-slim AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1

# build-essential is here for the sdist case only. Every dependency this repo pins currently
# publishes a manylinux wheel for CPython 3.12 (numpy, pandas, scipy, pyarrow, xgboost, lightgbm,
# numba/llvmlite behind pandas-ta, psycopg2-binary, cryptography, curl_cffi), so nothing normally
# compiles — but an upstream that drops a wheel would otherwise fail the build outright rather
# than fall back to source.
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential \
 && rm -rf /var/lib/apt/lists/*

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# requirements.txt alone, before the source, so editing a .py does not re-resolve ~90 packages.
COPY requirements.txt ./
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --upgrade pip setuptools wheel \
 && pip install -r requirements.txt

# xgboost's Linux wheel hard-depends on nvidia-nccl-cu12 — 400 MB of CUDA collective-comms
# libraries for multi-GPU distributed training. This container has no GPU and this repo has no GPU
# code path (train.py is CPU walk-forward CV; inference is a single-row predict), so it is 400 MB
# that can never execute.
#
# MEASURED, not assumed: with nvidia/ removed, `import xgboost` succeeds and
# tests/test_golden_predictions.py passes — all 28 features and both bands identical for all 8
# pinned symbols. That test exists precisely to catch a silent numerical change, so it is the right
# check for this.
#
# Set --build-arg PRUNE_CUDA=false to keep it (e.g. if you ever run this image on a GPU host).
ARG PRUNE_CUDA=true
RUN if [ "$PRUNE_CUDA" = "true" ]; then pip uninstall -y nvidia-nccl-cu12 || true; fi

# ----------------------------------------------------------------- runtime
FROM python:3.12-slim AS runtime

# libgomp1 is REQUIRED, not optional: the shipped model.pkl unpickles an LGBMClassifier (the 6m
# horizon is an XGBoost+LightGBM+logreg ensemble — see prediction_engine/ensemble.py), and both
# xgboost's and lightgbm's manylinux wheels dlopen libgomp.so.1. Without it the image builds and
# boots fine, then EVERY call to get_prediction dies on the first import — a failure that only
# shows up in the one code path a smoke test of `/health` never touches.
RUN apt-get update \
 && apt-get install -y --no-install-recommends libgomp1 \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --uid 10001 --shell /usr/sbin/nologin appuser

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONPATH=/app \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/home/appuser \
    XDG_CACHE_HOME=/home/appuser/.cache \
    MPLCONFIGDIR=/home/appuser/.cache/matplotlib \
    PORT=8000

COPY --from=builder /opt/venv /opt/venv

WORKDIR /app
COPY . .

# Source stays root-owned and world-READABLE, never writable by the user that runs it: a process
# that can rewrite its own code turns any RCE into persistence. The chmod is not cosmetic — this
# repo's files are mode 660 on disk, so a plain root-owned COPY would leave appuser unable to read
# a single one of them and the app would not import.
#
# Consequence worth knowing: nothing can write into /app at runtime. That is fine for all four
# roles (the app writes only to Supabase), but it does mean `train.py --rebuild` — which writes
# prediction_engine/data/ — is a LOCAL dev task, not a container one.
#
# The few things that do touch disk write to $HOME instead: yfinance keeps a peewee/sqlite timezone
# cache under XDG_CACHE_HOME, matplotlib wants MPLCONFIGDIR, streamlit writes ~/.streamlit. All
# three are throwaway caches; docker-compose.yml mounts a volume over ~/.cache purely to skip
# re-fetching the tz table on every cold start.
RUN chmod -R a+rX /app \
 && mkdir -p "$MPLCONFIGDIR" \
 && chown -R appuser:appuser /home/appuser
USER appuser

EXPOSE 8000

# Hits the app's own /health. Kept off `curl` deliberately — the image has no shell utilities to
# spare and python is already here. start-period is generous because the first import pulls in
# pandas/xgboost/lightgbm and the model, which is seconds, not milliseconds.
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8000')+'/health', timeout=4)" || exit 1

# One worker by default. Every route in backend/main.py is a SYNC `def`, so Starlette already runs
# them in a threadpool — the process is I/O-bound (Gemini, yfinance, Screener, Supabase) and does
# not block its event loop. Raise WEB_CONCURRENCY only if you have the RAM: each worker unpickles
# its own copy of model.pkl.
#
# --forwarded-allow-ips defaults to loopback, NOT '*'. backend/auth.py derives the OAuth redirect
# URI from the request, so trusting X-Forwarded-* from any client would let one point the callback
# at a host of their choosing. Behind a real reverse proxy, set FORWARDED_ALLOW_IPS to that proxy's
# address (or set OAUTH_REDIRECT_URI explicitly, which is the sturdier fix).
CMD ["sh", "-c", "exec uvicorn backend.main:app \
  --host 0.0.0.0 --port ${PORT:-8000} \
  --workers ${WEB_CONCURRENCY:-1} \
  --proxy-headers --forwarded-allow-ips=${FORWARDED_ALLOW_IPS:-127.0.0.1}"]

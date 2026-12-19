# Skimmer: Playwright + MongoDB Atlas crawler
# Match this tag to the version in your .python-version file.
FROM python:3.13-slim

# uv (fast package manager)
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

# 1) Install dependencies first (cached unless pyproject/uv.lock change)
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project

# 2) Playwright's bundled Node needs libatomic1, which python:slim lacks.
#    Then install Chromium and its system libraries.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 \
    && rm -rf /var/lib/apt/lists/*
RUN uv run --no-sync playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

# 3) Copy the script
COPY skimmer.py ./

# MONGODB_URI is NOT baked in: pass it at runtime (docker run -e / Render env var)
# Override the arguments below at run time or in Render's "Docker Command".
CMD ["uv", "run", "--no-sync", "skimmer.py", "--base", "https://xprimehub.rest", "--pages", "50"]
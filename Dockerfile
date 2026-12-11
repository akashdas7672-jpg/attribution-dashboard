# Attribution dashboard — single-service image for Railway.
# Stage 1 builds the ui-next bundle; stage 2 is the FastAPI runtime that serves
# both the JSON API and the built UI (web/api.py mounts dist/ when present).

FROM node:20-alpine AS ui
WORKDIR /ui
COPY web/ui-next/package.json web/ui-next/package-lock.json ./
RUN npm ci
COPY web/ui-next/ ./
RUN npm run build

FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
# A real TrueType font for the PIL deck renderers (web/deck_trends, deck_summary,
# deck_cards): slim ships no fonts, so they fell back to PIL's Latin-1-only bitmap
# default and non-ASCII glyphs (the — data-gap blank) rendered as tofu. DejaVu lands at
# /usr/share/fonts/truetype/dejavu/ — already first in the renderers' Linux candidates.
# The renderers ALSO degrade to ASCII-safe glyphs (belt + braces; see _glyph_ok).
RUN apt-get update && apt-get install -y --no-install-recommends fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt ./
# google-auth on top of requirements: consumes the Drive token / SA key on the
# deployed box (documented as optional-per-mode in requirements.txt).
RUN pip install -r requirements.txt google-auth
# Copy WHOLE package directories, never enumerated files — enumerating is what
# broke the item-5 deploy (web/review.py was added, never COPY'd, api.py
# ImportError'd at startup and the healthcheck timed out). Exclusions belong in
# .dockerignore (tests/, ui sources' junk, secrets), not in this list. The
# serving path's full import graph: web.api -> web.auth + web.review ->
# matcher/*; lazy at request time: ingest.clickup_write -> ingest.clickup ->
# db.db, ingest.drive. The entrypoint import-smokes both chains at boot.
COPY db/ db/
COPY data/ data/
COPY ingest/ ingest/
COPY matcher/ matcher/
COPY web/ web/
COPY scripts/ scripts/
COPY --from=ui /ui/dist/ web/ui-next/dist/
EXPOSE 8000
CMD ["bash", "scripts/railway-entrypoint.sh"]

#!/usr/bin/env bash
set -euo pipefail

# ---------------------------------------------------------------------------
# Production build for Smart Planner (Render).
#   1. Install pinned Python dependencies into the Render virtualenv.
#   2. Compile Tailwind CSS (landing + legal + auth templates) into static/
#      so production does not depend on the Tailwind play CDN.
# ---------------------------------------------------------------------------

UV_VERSION="0.8.17"
python -m pip install --disable-pip-version-check "uv==${UV_VERSION}"
uv pip install --python /opt/render/project/src/.venv -r requirements.txt

# --- Tailwind CSS Build -----------------------------------------------------
if ! command -v npm >/dev/null 2>&1; then
    echo "ERROR: npm is required to compile Tailwind CSS." >&2
    echo "Install Node.js in the Render service or add a Node runtime." >&2
    exit 1
fi

if [ -f package-lock.json ]; then
    npm ci --no-audit --no-fund
else
    npm install --no-audit --no-fund
fi

npx tailwindcss \
    --config tailwind.config.js \
    --input frontend/landing-tailwind.src.css \
    --output static/landing-tailwind.css \
    --minify

test -s static/landing-tailwind.css || { echo "ERROR: Tailwind output is empty." >&2; exit 1; }

# Verify expected static assets exist so deployments fail fast if misconfigured
test -f static/legal.css || echo "WARNING: static/legal.css not found."
test -f static/legal.js || echo "WARNING: static/legal.js not found."

echo "Built static/landing-tailwind.css ($(wc -c < static/landing-tailwind.css) bytes)"

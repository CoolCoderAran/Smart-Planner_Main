#!/usr/bin/env bash
set -euo pipefail

# ---------------------------------------------------------------------------
# Production build for Syllabix (Render).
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

# --- The Go engine (optional) -----------------------------------------------
if command -v go >/dev/null 2>&1; then
    (cd engine-go && CGO_ENABLED=0 go build -trimpath -ldflags "-s -w" -o ../bin/engine ./cmd/engine)
else
    echo "WARNING: Go is not installed here, so there is no bin/engine: everything will run in Python."
fi

# --- Fail fast on a broken layout ---------------------------------------------
# These are loaded by name at runtime. A missing one doesn't fail the build on its
# own, it 500s a page later (this is how /about and every email silently broke),
# so check them here.
REQUIRED_FILES="
templates/partials/site_header.html templates/partials/site_footer.html templates/partials/site_links.html
static/site.js static/vendor/alpine/alpine.min.js
templates/partials/verify_banner.html templates/partials/icons.html
templates/partials/brand.html templates/partials/head_icons.html templates/partials/app_rail.html
templates/partials/page_open.html templates/partials/page_close.html templates/partials/theme_pill.html
templates/simple_base.html templates/error.html templates/contact.html
templates/email/base.html templates/email/_macros.html
templates/email/welcome_verify.html templates/email/welcome_verify.txt
templates/email/password_reset.html templates/email/password_reset.txt
templates/email/newsletter_welcome.html templates/email/newsletter_welcome.txt
templates/auth_macros.html templates/dashboard.html
static/logo.svg static/favicon.svg static/favicon.ico static/apple-touch-icon.png static/site.webmanifest static/hub.css static/dashboard.css static/dashboard.js
static/theme-boot.js static/theme.js static/prefs.js static/legal.css static/legal.js
templates/partials/onboarding_modal.html templates/partials/sample_banner.html
static/onboarding.js static/tour.js static/tour.css
static/vendor/driver/driver.js.iife.js static/vendor/driver/driver.css
backend/sample_seeder.py backend/terra_context.py backend/onboarding.py backend/static_files.py
templates/docs.html static/docs.css static/docs.js backend/guide.py
templates/partials/shortcuts.html templates/partials/shortcut_groups.html static/shortcuts.js
templates/partials/demo_banner.html templates/partials/demo_button.html static/demo.js backend/demo.py
templates/partials/focus_pill.html static/ticker.js
templates/calendar.html static/calendar.js static/calendar.css static/shell.js
backend/calendar_engine.py backend/calendar_hub.py backend/calendar_stats.py backend/secret_box.py
backend/calendar_providers/__init__.py backend/calendar_providers/base.py backend/calendar_providers/google.py
backend/calendar_providers/microsoft.py backend/calendar_providers/apple.py backend/calendar_providers/caldav_client.py
backend/calendar_providers/ics.py backend/calendar_providers/public_http.py
"
missing=0
for f in $REQUIRED_FILES; do
    if [ ! -f "$f" ]; then echo "ERROR: required file missing: $f" >&2; missing=1; fi
done
[ "$missing" -eq 0 ] || exit 1

# The compiled CSS must contain the utilities the dashboard workspace relies on.
for cls in min-h-screen w-full sr-only; do
    grep -q -- "\.${cls}" static/landing-tailwind.css \
        || { echo "ERROR: Tailwind output lacks .${cls}; check tailwind.config.js content globs." >&2; exit 1; }
done

# Retired theme must not creep back in.
if grep -rIl 'data-theme="nordic"' static templates >/dev/null 2>&1; then
    echo "ERROR: the retired 'nordic' theme is still referenced." >&2; exit 1
fi

# Optional assets: the Study page's ambient sounds. Missing files only mute that feature.
for a in pink brown rain cafe fire beta; do
    test -f "static/audio/${a}.mp3" || echo "WARNING: static/audio/${a}.mp3 not found (Study ambient sound will be silent)."
done

echo "Built static/landing-tailwind.css ($(wc -c < static/landing-tailwind.css) bytes)"





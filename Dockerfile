# Syllabix in one image: Flask behind Gunicorn, with the Go engine beside it. It needs a PostgreSQL (DATABASE_URL) and
# SECRET_KEY; docker-compose.yml brings both. start.sh is what runs.
FROM node:22-alpine AS css
WORKDIR /src
COPY package.json package-lock.json tailwind.config.js ./
RUN npm ci --no-audit --no-fund
COPY frontend ./frontend
COPY templates ./templates
COPY static ./static
RUN npx tailwindcss --config tailwind.config.js --input frontend/landing-tailwind.src.css --output static/landing-tailwind.css --minify \
    && test -s static/landing-tailwind.css

FROM golang:1.25-alpine AS engine
WORKDIR /src
COPY engine-go/go.mod ./
COPY engine-go/cmd ./cmd
COPY engine-go/internal ./internal
RUN CGO_ENABLED=0 go build -trimpath -ldflags "-s -w" -o /engine ./cmd/engine

FROM python:3.13-slim-bookworm
ENV PYTHONUNBUFFERED=1 PORT=8000
WORKDIR /srv/syllabix
COPY requirements.txt ./
RUN pip install --no-cache-dir --disable-pip-version-check -r requirements.txt
COPY backend ./backend
COPY templates ./templates
COPY gunicorn.conf.py start.sh ./
COPY --from=css /src/static ./static
COPY --from=engine /engine ./bin/engine
# Compiled here: whoever runs this can't write, and half a processor would do it again at every start.
RUN python -m compileall -q backend gunicorn.conf.py && useradd --system --uid 10001 --no-create-home syllabix
USER 10001
EXPOSE 8000
# The engine's own check asks any address on this machine for /healthz, so nothing else has to be installed or started.
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 CMD ["sh", "-c", "exec bin/engine -healthcheck -listen http://127.0.0.1:$PORT"]
CMD ["./start.sh"]

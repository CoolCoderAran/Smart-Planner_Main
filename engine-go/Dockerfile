# The engine by itself: a static binary, and the certificates it needs to check who it talks to.
#
#   docker build -t syllabix-engine engine-go
#
# It only listens on loopback or a Unix socket, so it has to share one of the two with the web container:
# see "Docker Compose" in README.md.
FROM golang:1.25-alpine AS build
WORKDIR /src
COPY go.mod ./
COPY cmd ./cmd
COPY internal ./internal
ARG VERSION=dev
RUN CGO_ENABLED=0 go build -trimpath -ldflags "-s -w -X syllabix/engine/internal/api.Version=$VERSION" -o /engine ./cmd/engine

FROM scratch
COPY --from=build /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/
COPY --from=build /engine /engine
USER 65534:65534
ENV GOMAXPROCS=1 GOMEMLIMIT=64MiB
HEALTHCHECK --interval=30s --timeout=3s CMD ["/engine", "-healthcheck"]
ENTRYPOINT ["/engine"]

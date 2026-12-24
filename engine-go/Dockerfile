# The engine by itself: a static binary, and the certificates it needs to check who it talks to.
#
#   docker build -t syllabix-engine engine-go
#
# The Dockerfile in the main folder has the engine beside Flask already; that is how Syllabix is deployed. This one is for
# a host that runs the two apart. It only listens on loopback or a Unix socket, so it has to share one of them with Flask.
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

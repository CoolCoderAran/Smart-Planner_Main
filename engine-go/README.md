# The Go sidecar

An optional helper process for Syllabix on a small server. It takes over the work that keeps Python busy
(searching schedules, checking rules, parsing OpenAI's stream) and nothing else: Flask, PostgreSQL, FSRS,
telemetry and every page stay as they are. One static binary, no dependencies, about 8 MB.

**It is never required.** When it is switched off, down, slow, of another version or wrong, the app logs
one line and computes the same answer in Python. After a failure it leaves the sidecar alone for 5 seconds.

## Run it locally

```bash
cd engine-go && go build -o ../bin/engine ./cmd/engine && cd ..
```
```bash
bin/engine &
```
```bash
USE_GO_ENGINE=1 GO_ENGINE_URL=http://127.0.0.1:8088 python backend/app.py
```

| Variable | Default | Read by | |
|---|---|---|---|
| `USE_GO_ENGINE` | `0` | app | 1: ask the sidecar for schedules and rule checks |
| `USE_GO_AI_STREAM` | `0` | both | 1: stream chat replies through it. The sidecar then needs `OPENAI_API_KEY`, and `OPENAI_BASE_URL` if you use one |
| `GO_ENGINE_URL` | `http://127.0.0.1:8088` | both | Or `unix:///path/engine.sock`. Any address that another machine could reach is refused |
| `GO_ENGINE_TIMEOUT_MS` | `200` | app | How long one request may take in all; 60% of it is spent on the search. Use 400 on half a processor (below) |
| `GO_ENGINE_TOKEN` | | both | A shared secret, if other people have accounts on the same machine |

## Deploy on 0.5 vCPU

**One container** (Render, or any host with a build and a start command). Build, after `./build.sh`:

```bash
(cd engine-go && CGO_ENABLED=0 go build -trimpath -ldflags "-s -w" -o ../bin/engine ./cmd/engine)
```

Start, with the sidecar restarted whenever it stops:

```bash
(while :; do GOMAXPROCS=1 GOMEMLIMIT=64MiB bin/engine; sleep 1; done) & exec gunicorn --chdir backend -k gthread -w 1 --threads 12 -b 0.0.0.0:$PORT app:app
```

and set `USE_GO_ENGINE=1`, `USE_GO_AI_STREAM=1` and `GO_ENGINE_TIMEOUT_MS=400`.

One worker, because a second one costs about 100 MB and half a processor can't keep even one busy. Threads,
because requests mostly wait for PostgreSQL or OpenAI: every open chat reply holds a thread until it is
finished and saved. (A Procfile with two process types doesn't work here: they get a container each.)

**Docker Compose**, next to a web container. Sharing its network is what makes `127.0.0.1` the same place:

```yaml
  engine:
    build: ./engine-go
    network_mode: "service:web"
    environment: [USE_GO_AI_STREAM=1, OPENAI_API_KEY]
    restart: always
    read_only: true
    cap_drop: [ALL]
    mem_limit: 96m
```

## API

JSON in, JSON out. Errors are `{"error": {"code", "message"}}`.

| | |
|---|---|
| `GET /healthz` | version, version of the rule language, whether the AI gateway is on |
| `POST /v1/lisp/validate` | parse and check a rule; the same error codes and messages as `lisp_engine` |
| `POST /v1/lisp/evaluate` | rules against tasks and slots, or plain programs |
| `POST /v1/schedule/mcts` | search schedules; `"explain": true` adds a proof trace: why each block is where it is |
| `POST /v1/schedule/rescue` | the three Rescue plans with their metrics and Pareto flags |
| `POST /v1/ai/stream` | an OpenAI chat completion as server-sent events (only with `USE_GO_AI_STREAM=1`) |

Times are minutes from local midnight of the first day, so the engine needs no time zones. Two searches run at
once and 32 wait; after that it answers 503 and Python takes over. A request ends when its client hangs up.

## The same answers as Python

Python is the reference. With the same seed and number of iterations both find the same plans, down to the
last digit; rules have the same results, costs, errors and limits. `tests/integration/test_go_engine_parity.py`
compares the two on thousands of random programs, rules and weeks, and `test_go_ai_gateway.py` compares the
gateway with the OpenAI SDK on every kind of reply and failure.

A few hundred of Python's answers are also on file (`internal/lisp/testdata/python_answers.json`), so `go test`
alone notices when a rule gets another result, cost or message, and `tests/unit/test_go_answers.py` notices when
Python no longer gives these answers. After a change of the rule language that is meant to be one, write the file
anew with `python tests/support/rule_answers.py` and make Go agree.

```bash
cd engine-go && go vet ./... && go test -race -cover ./...
```
```bash
pytest tests/integration/test_go_engine_parity.py tests/integration/test_go_ai_gateway.py
```

What can differ:

* When the clock ends a search, Go has usually got further.
* A rule may take 5 ms of processor time in Python and 250 ms in Go before it is switched off.
* The last bit of `(expt x y)` with fractions, where C libraries differ, too.
* After a refused request, the SDK waits up to two minutes if OpenAI asks for it; the gateway gives up after 5 seconds.

## Benchmark

`python engine-go/bench.py bin/engine` measures both on the same work: 10 courses, 10 active rules, a full
calendar. Everything below shares **half a processor**; on a whole one, all times are about half as long and
the ratios are the same.

| | Python p50 / p95 | Go p50 / p95 | |
|---|--:|--:|--:|
| 1,000 rule evaluations | 5.5 / 55.5 ms | 1.8 / 3.5 ms | 3x |
| 500 tasks, 14 days, 3 schedules | 3,216 / 3,389 ms | 304 / 466 ms | 11x |
| 60 tasks, 14 days, 30 schedules | 3,589 / 3,700 ms | 381 / 382 ms | 9x |
| Rebalance as the app runs it | 838 / 968 ms | 167 / 189 ms | 5x |
| Rescue My Week as the app runs it | 2,736 / 2,782 ms | 131 / 170 ms | 21x |

The last two stop when their time is up, so the plans can differ. With the default of 200 ms, Rescue tries
fewer schedules than Python does in 2.7 seconds and its plans score 0.4% lower; with 400 ms they score
higher than Python's, in 0.3 seconds. That is why 400 is the better setting for a small server.

The whole server (gunicorn with one worker, the sidecar) on half a processor:

| | Python only | With the sidecar |
|---|--:|--:|
| Planner page while someone else uses Rescue, p50 / p95 | 948 / 1,172 ms | 37 / 71 ms |
| Processor time per streamed chat reply | 221 ms | 59 ms in Flask + 30 ms in Go |
| Peak memory | 154 MB | 125 MB + 18 MB |

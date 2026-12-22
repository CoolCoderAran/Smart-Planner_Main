"""One set of test doubles for every external boundary the backend talks to.

Replaces five hand-rolled OpenAI fakes (FakeClient/FakeCompletions/FakeStream, SeqClient, Fake,
FakeOpenAI/FakeCompletions) and two FakeResp classes that the old standalone scripts each
carried. Nothing here touches the network.
"""
import json
import threading
from contextlib import contextmanager
from types import SimpleNamespace

from pydantic_core import from_json


# ---------------------------------------------------------------------------
# OpenAI SDK (openai 3.x shapes): chat.completions.parse(...) and .stream(...)
# ---------------------------------------------------------------------------

def completion(parsed=None, refusal=None, usage=(120, 80), model="gpt-test", finish_reason="stop"):
    """A ParsedChatCompletion-shaped object. ``usage=None`` models a response without usage."""
    message = SimpleNamespace(parsed=parsed, refusal=refusal, content=None)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason=finish_reason)],
        usage=(SimpleNamespace(prompt_tokens=usage[0], completion_tokens=usage[1], total_tokens=sum(usage))
               if usage else None),
        model=model)


def delta(content):
    """A streamed ``content.delta`` event: a few more characters of the JSON reply."""
    return SimpleNamespace(type="content.delta", delta=content)


def refusal_delta(text):
    return SimpleNamespace(type="refusal.delta", delta=text, snapshot=text)


class FakeStream:
    def __init__(self, events, final):
        self._events, self._final = events, final

    def __iter__(self):
        content = ""
        for event in self._events:
            if isinstance(event, BaseException):
                raise event
            if event.type == "content.delta":
                content += event.delta
                # like the SDK: a string is missing from ``parsed`` until it is complete
                event.snapshot, event.parsed = content, from_json(content, allow_partial=True) if content.strip() else None
            yield event

    def get_final_completion(self):
        return self._final


class FakeOpenAI:
    """Stands in for ``openai.OpenAI``.

    ``replies`` are consumed one per ``parse()`` call and the last one repeats. Each reply is a
    completion object, a pydantic model (returned as ``message.parsed``) or an exception
    instance to raise. ``parse_fn(**kwargs)`` overrides all of that for dynamic replies.
    ``on_call`` runs at the moment of the "network" call (used to prove no DB connection is
    held while the model works). Every call's kwargs are recorded in ``calls``."""

    def __init__(self, *replies, stream_events=(), stream_final=None, on_call=None, parse_fn=None):
        self.replies = list(replies)
        self.stream_events = list(stream_events)
        self.stream_final = stream_final
        self.on_call = on_call
        self.parse_fn = parse_fn
        self.calls = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(parse=self._parse, stream=self._stream))

    def _next_reply(self):
        if not self.replies:
            return completion()
        return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]

    def _parse(self, **kwargs):
        self.calls.append(kwargs)
        if self.on_call:
            self.on_call()
        if self.parse_fn:
            return self.parse_fn(**kwargs)
        reply = self._next_reply()
        if isinstance(reply, BaseException):
            raise reply
        if hasattr(reply, "choices"):
            return reply
        return completion(parsed=reply)

    @contextmanager
    def _stream(self, **kwargs):
        self.calls.append(kwargs)
        if self.on_call:
            self.on_call()
        yield FakeStream(self.stream_events, self.stream_final)


def openai_request(url="https://api.openai.com/v1/chat/completions"):
    """The httpx request object the OpenAI exception constructors need."""
    import httpx2 as httpx
    return httpx.Request("POST", url)


def parse_sse(body):
    """``event: x\\ndata: {...}\\n\\n`` chunks -> [(event, data)]."""
    events = []
    for chunk in body.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in chunk.splitlines() if ": " in line)
        events.append((lines["event"], json.loads(lines["data"])))
    return events


# ---------------------------------------------------------------------------
# HTTP responses (calendar providers, Google sign-in token endpoint)
# ---------------------------------------------------------------------------

class FakeResp:
    def __init__(self, status=200, body=None, headers=None, content=None, text=None):
        self.status_code, self._body = status, body
        self.headers = headers or {}
        self.content = content if content is not None else (json.dumps(body).encode() if body is not None else b"")
        self.text = text if text is not None else self.content.decode("utf-8", "replace")

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body

    def iter_content(self, chunk_size=65536):
        for i in range(0, len(self.content), chunk_size):
            yield self.content[i:i + chunk_size]


# ---------------------------------------------------------------------------
# Resend (transactional mail + contacts)
# ---------------------------------------------------------------------------

class FakeResend:
    """Records sends and contact changes. ``gate`` (a threading.Event) lets a test hold a send
    open to prove the request that queued it has already returned (no wall-clock sleeps)."""

    def __init__(self):
        self.emails, self.contacts, self.updates, self.removed = [], [], [], []
        self.fail = False
        self.gate = None

    def install(self, monkeypatch):
        import resend
        monkeypatch.setattr(resend.Emails, "send", staticmethod(self.send))
        monkeypatch.setattr(resend.Contacts, "create", staticmethod(self.create_contact))
        monkeypatch.setattr(resend.Contacts, "update", staticmethod(self.update_contact))
        monkeypatch.setattr(resend.Contacts, "remove", staticmethod(self.remove_contact))
        return self

    def hold(self):
        self.gate = threading.Event()
        return self.gate

    def send(self, payload):
        if self.gate is not None:
            self.gate.wait(10)
        if self.fail:
            raise RuntimeError("resend is down")
        self.emails.append(payload)
        return {"id": "e1"}

    def create_contact(self, payload):
        if self.fail:
            raise RuntimeError("resend is down")
        self.contacts.append(payload)
        return {"id": "c1"}

    def update_contact(self, payload):
        self.updates.append(payload)
        return {"id": "c1"}

    def remove_contact(self, **kw):
        if self.fail:
            raise RuntimeError("resend is down")
        self.removed.append(kw)
        return {"deleted": True}

    def clear(self):
        for bucket in (self.emails, self.contacts, self.updates, self.removed):
            bucket.clear()


def openai_error(kind):
    """A real openai SDK exception of the given kind, as the SDK would raise it."""
    import httpx2 as httpx
    import openai
    request = openai_request()

    def response(code):
        return httpx.Response(code, request=request)
    makers = {
        "timeout": lambda: openai.APITimeoutError(request=request),
        "connection": lambda: openai.APIConnectionError(request=request),
        "stalled": lambda: httpx.ReadTimeout("timed out"),           # half-way through a stream these two come unwrapped
        "cut off": lambda: httpx.ReadError("Connection reset by peer"),
        "rate_limit": lambda: openai.RateLimitError("slow down", response=response(429), body=None),
        "auth": lambda: openai.AuthenticationError("bad key", response=response(401), body=None),
        "permission": lambda: openai.PermissionDeniedError("nope", response=response(403), body=None),
        "not_found": lambda: openai.NotFoundError("no such model", response=response(404), body=None),
        "bad_request": lambda: openai.BadRequestError("bad", response=response(400), body=None),
        "server": lambda: openai.InternalServerError("boom", response=response(500), body=None),
        "content_filter": lambda: openai.ContentFilterFinishReasonError(),
        "truncated": lambda: openai.LengthFinishReasonError(completion=completion()),
        "invalid_json": lambda: __import__("json").JSONDecodeError("Expecting value", "{not json", 1),
    }
    return makers[kind]()

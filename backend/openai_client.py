"""Thin wrapper around the official ``openai`` SDK using Structured Outputs.

* ``client.chat.completions.parse(response_format=<PydanticModel>)`` gives
  strict JSON-schema outputs (``additionalProperties: false``).
* :func:`chat_stream` streams such a reply, with the text as it is written; through
  the Go gateway (``engine-go/``) when that is switched on.
* Refusals (``message.refusal``), timeouts, auth/rate-limit errors, length
  truncation and a missing ``OPENAI_API_KEY`` are mapped to
  :class:`AIError` codes the UI can render instead of crashing.
* :func:`get_client` is the single construction point, so tests monkeypatch it.
"""

import logging
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Optional

import httpx2       # the SDK's HTTP library, whose errors it passes on when a reply breaks off half-way
import openai
from pydantic_core import from_json

import config
import engine_client

log = logging.getLogger("syllabix.openai")

# What students read when they can do nothing about it. What the site's owner can do about it goes to the log.
NOT_CONFIGURED_MESSAGE = "Syllabix AI isn’t available right now."
UNAVAILABLE = "Syllabix AI isn’t available right now. Please try again later."


class AIError(Exception):
    """An AI failure the UI should render as a friendly state."""

    def __init__(self, code, message, status=502, retryable=False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.retryable = retryable

    def to_dict(self):
        return {"error": self.message, "code": self.code, "retryable": self.retryable}


class AIRefusal(Exception):
    def __init__(self, refusal, usage=None):
        super().__init__(refusal)
        self.refusal = refusal or "Syllabix AI can't help with that request."
        self.usage = usage or {}


@dataclass
class ParsedResult:
    parsed: Any
    usage: dict = field(default_factory=dict)
    model: Optional[str] = None


def is_configured():
    return bool(config.openai_api_key())


def get_client():
    """Return an ``OpenAI`` client or raise ``AIError('AI_NOT_CONFIGURED')``."""
    if not is_configured():
        raise AIError("AI_NOT_CONFIGURED", NOT_CONFIGURED_MESSAGE, status=503)
    return openai.OpenAI(api_key=config.openai_api_key(), timeout=config.ai_timeout_seconds(), max_retries=1)


def usage_dict(usage):
    if usage is None:
        return {}
    get = (lambda k: usage.get(k)) if isinstance(usage, dict) else (lambda k: getattr(usage, k, None))
    return {
        "prompt_tokens": get("prompt_tokens"),
        "completion_tokens": get("completion_tokens"),
        "total_tokens": get("total_tokens"),
    }


def map_exception(exc):
    """Translate SDK exceptions into :class:`AIError`."""
    if isinstance(exc, AIError):
        return exc
    if isinstance(exc, (openai.APITimeoutError, httpx2.TimeoutException)):
        return AIError("AI_TIMEOUT", "Syllabix AI took too long to respond. Please try again.", 504, True)
    if isinstance(exc, openai.AuthenticationError):
        log.error("OpenAI rejected the key in OPENAI_API_KEY.")
        return AIError("AI_AUTH", UNAVAILABLE, 503)
    if isinstance(exc, openai.PermissionDeniedError):
        log.error("The OpenAI account may not use OPENAI_MODEL=%s.", config.openai_model())
        return AIError("AI_FORBIDDEN", UNAVAILABLE, 503)
    if isinstance(exc, openai.NotFoundError):
        log.error("OpenAI doesn't have OPENAI_MODEL=%s.", config.openai_model())
        return AIError("AI_MODEL_NOT_FOUND", UNAVAILABLE, 503)
    if isinstance(exc, openai.RateLimitError):
        return AIError("AI_RATE_LIMITED", "Syllabix AI is busy right now. Please try again in a minute.", 429, True)
    if isinstance(exc, openai.LengthFinishReasonError):
        return AIError("AI_TRUNCATED", "The answer got too long. Please ask for less at a time.", 502, True)
    if isinstance(exc, openai.ContentFilterFinishReasonError):
        return AIError("AI_CONTENT_FILTERED", "That request was blocked by the content filter.", 400)
    if isinstance(exc, (openai.APIConnectionError, httpx2.TransportError)):
        return AIError("AI_UNREACHABLE", "Syllabix AI can’t be reached right now. Please try again.", 502, True)
    if isinstance(exc, openai.BadRequestError):
        log.error("OpenAI rejected a request: %s", exc.code)
        return AIError("AI_BAD_REQUEST", "Syllabix AI couldn’t work with that. Please try other words.", 502)
    if isinstance(exc, openai.APIError):
        return AIError("AI_ERROR", "Something went wrong at Syllabix AI. Please try again.", 502, True)
    return AIError("AI_ERROR", "Something went wrong at Syllabix AI. Please try again.", 502, True)


def parse_structured(messages, response_format, *, client=None, **kwargs):
    """Call ``chat.completions.parse`` and return :class:`ParsedResult`.

    Raises :class:`AIRefusal` for model refusals and :class:`AIError` otherwise.
    """
    client = client or get_client()
    try:
        completion = client.chat.completions.parse(
            model=config.openai_model(),
            messages=messages,
            response_format=response_format,
            **kwargs,
        )
    except Exception as exc:  # noqa: BLE001 - mapped to a UI-safe error
        raise map_exception(exc) from exc

    usage = usage_dict(getattr(completion, "usage", None))
    choices = getattr(completion, "choices", None) or []
    if not choices:
        raise AIError("AI_EMPTY", "Syllabix AI returned an empty response. Please try again.", 502, True)
    message = choices[0].message
    refusal = getattr(message, "refusal", None)
    if refusal:
        raise AIRefusal(refusal, usage)
    parsed = getattr(message, "parsed", None)
    if parsed is None:
        raise AIError("AI_EMPTY", "Syllabix AI returned an empty response. Please try again.", 502, True)
    return ParsedResult(parsed=parsed, usage=usage, model=getattr(completion, "model", None) or config.openai_model())


# ---------------------------------------------------------------------------
# Streaming
# ---------------------------------------------------------------------------

@contextmanager
def chat_stream(client, text_field, **request):
    """Stream a Structured Outputs reply. Gives an iterator of ``(kind, value)``:

    * ``"delta"``: more of the reply's text, the string property ``text_field``
    * ``"refusal"``: more of a refusal
    * ``"waiting"``: a sign of life when nothing has arrived for a while (Go gateway only)
    * ``"completion"``: at the end, the SDK's final completion with ``message.parsed``

    Errors are the SDK's own exceptions, whichever way the reply comes."""
    events = _ask_gateway(client, text_field, request) if config.use_go_ai_stream() else None
    if events is None:
        with client.chat.completions.stream(**request) as stream:
            yield _from_sdk(stream, text_field)
    else:
        with closing(events):
            yield _from_gateway(events, request["response_format"])


def partial_text(content, name):
    """What there is so far of a string property, in JSON that is still arriving."""
    try:
        reply = from_json(content, allow_partial="trailing-strings")
    except ValueError:
        return ""
    value = reply.get(name) if isinstance(reply, dict) else None
    return value if isinstance(value, str) else ""


def _from_sdk(stream, text_field):
    sent = ""
    for event in stream:
        if event.type == "content.delta" and event.delta:
            # event.parsed leaves out a string until it is complete, so the reply would come all at once
            text = partial_text(event.snapshot, text_field)
            if len(text) > len(sent) and text.startswith(sent):
                added, sent = text[len(sent):], text
                yield "delta", added
        elif event.type == "refusal.delta" and event.delta:
            yield "refusal", event.delta
    yield "completion", stream.get_final_completion()


def _ask_gateway(client, text_field, request):
    from openai.lib._parsing import type_to_response_format_param
    request = dict(request, response_format=type_to_response_format_param(request["response_format"]))
    return engine_client.open_stream("/v1/ai/stream", {
        "request": request, "text_field": text_field, "timeout_seconds": client.timeout})


def _from_gateway(events, response_format):
    for name, data in events:
        if name == "error":
            raise _sdk_error(data)
        if name == "done":
            yield "completion", _completion(data, response_format)
            return
        yield name, data.get("text")
    raise openai.APIConnectionError(message="The AI gateway hung up.", request=None)


def _sdk_error(failure):
    """The exception the SDK raises for a failure the gateway reports."""
    kind, message, status = failure["kind"], failure["message"], failure["status"]
    if kind == "timeout":
        return openai.APITimeoutError(request=None)
    if kind == "connection":
        return openai.APIConnectionError(message=message, request=None)
    if kind == "status":
        error = {400: openai.BadRequestError, 401: openai.AuthenticationError, 403: openai.PermissionDeniedError,
                 404: openai.NotFoundError, 429: openai.RateLimitError}.get(status, openai.APIStatusError)
        return error(message, response=SimpleNamespace(status_code=status, headers={}, request=None), body=None)
    if kind == "api":
        return openai.APIError(message, request=None, body=None)
    return ValueError(message)


def _completion(reply, response_format):
    if reply["finish_reason"] == "length":
        raise openai.LengthFinishReasonError(completion=SimpleNamespace(usage=None))
    if reply["finish_reason"] == "content_filter":
        raise openai.ContentFilterFinishReasonError()
    refusal = reply["refusal"] or None
    parsed = response_format.model_validate_json(reply["content"]) if reply["content"] and not refusal else None
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(parsed=parsed, refusal=refusal))],
                           usage=reply["usage"], model=reply["model"])

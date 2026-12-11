#!/usr/bin/env python3
"""MUSAEUS — OpenAI-compatible chat client: Freebuff's paid API, or a local model.

This is the one place MUSAEUS talks to an LLM. It is small on purpose: chat
completions, text only, and the parameters the endpoint documents — nothing
else exists there to wrap. The same request reaches Freebuff's paid endpoint
or a model on this machine; only the base URL differs.

Three things are easy to get wrong, so each is decided once, here:

  * **The SDK falls back to OPENAI_API_KEY when `api_key` is not passed.**
    This module never lets that happen. The key is read from
    FREEBUFF_API_KEY and passed explicitly; on a remote endpoint a value that
    does not start with `fb_live_` is refused rather than tried, and a
    loopback one may carry the token its local proxy expects. An OpenAI key
    left in the environment should fail loudly, not quietly spend the wrong
    account.

  * **Only chat completions work.** Images, audio, embeddings and the
    Responses API are not available on this endpoint, and a field it does
    not know is rejected with a 400 — so `chat()` sends only what it was
    asked to send, and refuses a message whose content is not plain text
    before the request leaves the machine.

  * **It reaches the network, so it asks the gateway first**
    (`network_policy`), like every other transport call in this package.
    Under the default LOCAL_ONLY policy — every preview — a remote `chat()`
    is refused; callers that mean it use `policy(NetworkPolicy.ALLOWED)`,
    the same way `genre_suggest` and `console` do. A loopback base URL is
    allowed by that same policy, since a model on this machine is not
    egress (see below).

Importing `musaeus.config` is what loads the project's `.env` into the
process environment. This module does not parse env files itself: one
loader already exists, and a second parser is how the BOM bug and the
quoted-value bug got in.

Configuration (see `.env`, which is git-ignored):

    FREEBUFF_API_KEY   fb_live_...   from freebuff.com/account/api
    FREEBUFF_BASE_URL  https://freebuff.com/api/v1/paid   (default below)

A local model costs nothing and needs no key. Ollama serves an
OpenAI-compatible endpoint, so this same client reaches it by changing one
variable:

    FREEBUFF_BASE_URL=http://127.0.0.1:11434/v1

Exactly three things differ when the base URL is a loopback address, and none
differ when it is not:

  * `api_key()` sends whatever FREEBUFF_API_KEY is set to, and falls back to
    LOCAL_KEY when nothing is. A local proxy may want a token; a local model
    wants none; the SDK refuses an empty string either way.
  * `network_policy` allows the call under LOCAL_ONLY, because `chat()` says
    so by name (`allow_loopback=True`): a model on this machine is not
    egress. Callers that fetch URLs out of third-party data cannot say that,
    so the allowance is opt-in and they keep refusing loopback. A base URL
    on the LAN is another machine: still asked, and still refused.
  * `model` defaults to DEFAULT_LOCAL_MODEL, because `claude-opus-5-5` does
    not exist on a local server.

Error statuses, as the endpoint defines them: 401 a bad key, 402 out of
credits, 429 a rate limit (honour `Retry-After`), 400 a request it refused.
They arrive as the typed exceptions below, not as bare SDK errors, so a
caller can act on the reason without importing `openai`.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, cast

from . import config as _config  # noqa: F401  — imported for its .env load
from .network_policy import check as _network_check
from .network_policy import is_loopback as _is_loopback

if TYPE_CHECKING:
    from openai import OpenAI

#: The paid endpoint. `models` is a sibling path, not a different host.
DEFAULT_BASE_URL = "https://freebuff.com/api/v1/paid"

#: The model this project is set up for. Other ids: GET <base>/models.
DEFAULT_MODEL = "claude-opus-5-5"

#: What `chat()` asks a loopback server for when the caller names no model.
#: 3B is the size that answers in seconds on a CPU: larger models work, and
#: cost nothing but wall clock. Change it with `chat(model=...)`.
DEFAULT_LOCAL_MODEL = "qwen2.5:3b-instruct"

KEY_VAR = "FREEBUFF_API_KEY"
BASE_VAR = "FREEBUFF_BASE_URL"
KEY_PREFIX = "fb_live_"

#: The fallback key for a loopback base URL, when none is configured. Ollama
#: ignores it; the SDK refuses an empty one. It is deliberately not a
#: credential, so leaking it means nothing.
LOCAL_KEY = "ollama"

#: Roles the endpoint accepts. "developer" and "tool" are OpenAI shapes this
#: API does not document; chat() sends no tools, so a tool message has no call
#: to answer. Sending either would be a 400, so they are refused here first.
SUPPORTED_ROLES = frozenset({"system", "user", "assistant"})


# ── Errors ────────────────────────────────────────────────────────────────────


class FreebuffError(RuntimeError):
    """Base for everything this module raises."""


class FreebuffConfigError(FreebuffError):
    """The client cannot be built: no key, a wrong key, no `openai` package."""


class FreebuffAPIError(FreebuffError):
    """The API answered with an error status."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class FreebuffAuthError(FreebuffAPIError):
    """401 — the key was rejected."""


class FreebuffCreditsError(FreebuffAPIError):
    """402 — out of credit: a Freebuff balance, or a local server's own quota."""


class FreebuffRateLimitError(FreebuffAPIError):
    """429 — rate limited. `retry_after` is the server's Retry-After, if sent."""

    def __init__(
        self, message: str, *, status: int = 429, retry_after: float | None = None
    ) -> None:
        super().__init__(message, status=status)
        self.retry_after = retry_after


# ── Configuration ─────────────────────────────────────────────────────────────


def base_url() -> str:
    """The API base URL: FREEBUFF_BASE_URL, else the paid endpoint.

    Trailing slashes are stripped so `base_url() + "/models"` cannot become
    a double slash, which some gateways 404.
    """
    return (os.environ.get(BASE_VAR) or DEFAULT_BASE_URL).rstrip("/")


def _where(target: str) -> str:
    """How an error names the endpoint it could not reach."""
    return f"the local model server at {target}" if _is_loopback(target) else "the Freebuff API"


def api_key() -> str:
    """FREEBUFF_API_KEY, or a FreebuffConfigError explaining what to set.

    Deliberately does NOT look at OPENAI_API_KEY. The SDK would, and that is
    the failure this function exists to prevent.

    On a loopback base URL a configured key is sent as-is (a local proxy may
    want one, and it never leaves this machine), and LOCAL_KEY stands in when
    none is set, because a local model wants no credential and the SDK refuses
    an empty string. The fb_live_ check is Freebuff's, so it does not apply to
    a local server.
    """
    key = (os.environ.get(KEY_VAR) or "").strip()
    if _is_loopback(base_url()):
        return key or LOCAL_KEY
    if not key:
        raise FreebuffConfigError(
            f"{KEY_VAR} is not set. Put it in the project's .env as "
            f"{KEY_VAR}=fb_live_... (the file is git-ignored) or export it for "
            "one command. Create a key at freebuff.com/account/api."
        )
    if not key.startswith(KEY_PREFIX):
        raise FreebuffConfigError(
            f"{KEY_VAR} does not look like a Freebuff key: it must start with "
            f"{KEY_PREFIX!r}. This module never falls back to OPENAI_API_KEY, "
            "so an OpenAI key here would be sent to the wrong endpoint and bill "
            "the wrong account."
        )
    return key


def _openai() -> Any:
    """The `openai` module, or a config error naming the extra that installs it.

    Deferred on purpose: the pipeline must not depend on an HTTP SDK, so a
    machine without it loses this module and nothing else.
    """
    try:
        import openai
    except ModuleNotFoundError as exc:  # pragma: no cover — install dependent
        raise FreebuffConfigError(
            'the openai package is not installed. Install the extra:\n  pip install -e ".[llm]"'
        ) from exc
    return openai


def client(*, timeout: float = 60.0, max_retries: int = 0) -> OpenAI:
    """An `openai.OpenAI` pointed at Freebuff, with the key passed explicitly.

    `max_retries` defaults to 0: the SDK would otherwise retry a 429 by
    itself, which hides the Retry-After a caller may need to obey and makes
    a failed command look like a hang.
    """
    openai = _openai()
    # `_openai()` is Any on purpose (the package is optional), so the client is
    # cast to its declared type rather than leaking Any to every caller.
    return cast(
        "OpenAI",
        openai.OpenAI(
            base_url=base_url(),
            api_key=api_key(),
            timeout=timeout,
            max_retries=max_retries,
        ),
    )


# ── Messages ──────────────────────────────────────────────────────────────────


def _text_messages(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Validate and copy messages, refusing anything that is not text.

    Only role and content survive. The endpoint rejects unknown request fields
    with a 400, so one is refused here, not once it reaches the network.
    """
    if not messages:
        raise ValueError("messages is empty: at least one message is required")
    checked: list[dict[str, Any]] = []
    for index, message in enumerate(messages):
        if not isinstance(message, Mapping):
            raise ValueError(f"message {index} is a {type(message).__name__}, not a mapping")
        role = message.get("role")
        if role not in SUPPORTED_ROLES:
            raise ValueError(
                f"message {index} has role {role!r}; this endpoint accepts "
                f"{sorted(SUPPORTED_ROLES)}"
            )
        allowed = ("role", "content")
        unexpected = sorted(set(message) - set(allowed))
        if unexpected:
            raise ValueError(
                f"message {index} has unexpected key(s) {unexpected}; a {role!r} "
                f"message accepts {sorted(allowed)}. The endpoint refuses unknown "
                "fields with a 400, so they are refused here first."
            )
        content = message.get("content")
        if not isinstance(content, str):
            raise ValueError(
                f"message {index} content is a {type(content).__name__}, not str. "
                "Only text is supported: image and audio parts are not available "
                "on this endpoint, so they are refused here rather than by a 400."
            )
        checked.append({"role": role, "content": content})
    return checked


# ── Error translation ─────────────────────────────────────────────────────────


def _detail(exc: Any) -> str:
    """The API's own message, when the error body carries one."""
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return f" The API said: {error['message']}"
        if isinstance(body.get("message"), str):
            return f" The API said: {body['message']}"
    return ""


def _retry_after(exc: Any) -> float | None:
    """Retry-After in seconds, or None when absent or not a number.

    Only the delay-seconds form is read; an HTTP-date would parse to None and
    the message then says the header was not usable.
    """
    headers = getattr(getattr(exc, "response", None), "headers", None)
    raw = headers.get("retry-after") if headers is not None else None
    if not raw:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _from_status(exc: Any, target: str | None = None) -> FreebuffAPIError:
    """Map an SDK status error onto this module's exceptions.

    Keyed on `status_code`, not on the SDK's class names: 402 has no class of
    its own in the SDK, and the mapping should not depend on an SDK version.

    *target* is the endpoint the failed request was for, so the message names
    the server that actually answered rather than whatever is configured now.
    401 and 402 have local branches: a local server takes no Freebuff key and
    has no Freebuff balance, so advice about either would send the reader to
    the wrong place.
    """
    target = base_url() if target is None else target
    status = getattr(exc, "status_code", None)
    detail = _detail(exc)
    if status == 401:
        if _is_loopback(target):
            return FreebuffAuthError(
                f"{_where(target)} rejected the request (401). Check the key it "
                "was sent: a local model takes none, and a local proxy takes its "
                "own rather than a fb_live_ one. Also check the base URL is that "
                "server's OpenAI-compatible surface -- Ollama serves one at /v1 "
                "-- and that any proxy in front of it is running." + detail,
                status=401,
            )
        return FreebuffAuthError(
            "the Freebuff API rejected the key (401). Check FREEBUFF_API_KEY: it "
            "must be a fb_live_ key from freebuff.com/account/api, not an OpenAI "
            "key." + detail,
            status=401,
        )
    if status == 402:
        if _is_loopback(target):
            return FreebuffCreditsError(
                f"{_where(target)} answered 402. It is local, so this is that "
                "server's own quota, not a Freebuff balance." + detail,
                status=402,
            )
        return FreebuffCreditsError(
            "the Freebuff account is out of API credits (402). API credit is "
            "separate from plan hours: add some at freebuff.com/account/api." + detail,
            status=402,
        )
    if status == 429:
        wait = _retry_after(exc)
        if wait is None:
            return FreebuffRateLimitError(
                "rate limited (429); the API sent no usable Retry-After. Wait "
                "before retrying." + detail
            )
        return FreebuffRateLimitError(
            f"rate limited (429). Wait {wait:.0f}s (Retry-After) before retrying." + detail,
            retry_after=wait,
        )
    if status == 400:
        return FreebuffAPIError(
            "the API refused the request (400). It accepts chat completions "
            "with text messages and the documented parameters only; an unknown "
            "field is a 400." + detail,
            status=400,
        )
    return FreebuffAPIError(f"the API returned HTTP {status}." + detail, status=status)


# ── The one call ──────────────────────────────────────────────────────────────


def chat(
    messages: Sequence[Mapping[str, Any]],
    *,
    model: str | None = None,
    temperature: float | None = None,
    top_p: float | None = None,
    max_tokens: int | None = None,
    max_completion_tokens: int | None = None,
    stop: str | Sequence[str] | None = None,
    frequency_penalty: float | None = None,
    presence_penalty: float | None = None,
    seed: int | None = None,
    timeout: float = 60.0,
    api: OpenAI | None = None,
) -> str:
    """Send one chat completion and return the assistant's text.

    Only the parameters above are sent, and only when they are not None: the
    endpoint rejects unknown fields with a 400, so `chat()` never forwards
    anything it was not given. `max_tokens` and `max_completion_tokens` are
    alternatives — pass one.

    `model` defaults to DEFAULT_LOCAL_MODEL on a loopback base URL and to
    DEFAULT_MODEL anywhere else, so the same call works against either.

    Raises `FreebuffConfigError` (no key, no package), `FreebuffAuthError`
    (401), `FreebuffCreditsError` (402), `FreebuffRateLimitError` (429, with
    `.retry_after`), `FreebuffAPIError` (anything else) or `NetworkDenied`
    when the network policy forbids the call.

    The network policy is LOCAL_ONLY by default. A remote target therefore
    needs `network_policy.policy(NetworkPolicy.ALLOWED)` around it, and the
    policy is asked before the key: a preview is refused for the policy, not
    for a key it would never be allowed to use. A loopback target is allowed
    under LOCAL_ONLY, because this call asks for it by name
    (`allow_loopback=True`) — a model on this machine is not egress.

    `api` is a seam for tests — an `openai.OpenAI`-compatible client used
    instead of building one; production callers leave it out.
    """
    if max_tokens is not None and max_completion_tokens is not None:
        raise ValueError(
            "pass max_tokens or max_completion_tokens, not both: the endpoint "
            "treats them as alternatives, and sending both is ambiguous"
        )

    payload = _text_messages(messages)
    optional: dict[str, Any] = {
        "temperature": temperature,
        "top_p": top_p,
        "max_tokens": max_tokens,
        "max_completion_tokens": max_completion_tokens,
        "stop": stop,
        "frequency_penalty": frequency_penalty,
        "presence_penalty": presence_penalty,
        "seed": seed,
    }
    params = {name: value for name, value in optional.items() if value is not None}

    target = base_url()
    # The policy is asked about every target, and the loopback allowance is
    # named here because this is the caller that means it: a model on this
    # machine is not egress. Every other target is asked about as before.
    _network_check(target, allow_loopback=True)
    resolved_model = model or (DEFAULT_LOCAL_MODEL if _is_loopback(target) else DEFAULT_MODEL)
    openai = _openai()
    api = api or client(timeout=timeout)

    try:
        # `payload` was validated by _text_messages(); the SDK's TypedDict union
        # is narrower than that runtime check, so the boundary is cast.
        response = api.chat.completions.create(
            model=resolved_model, messages=cast("Any", payload), **params
        )
    except openai.APIStatusError as exc:
        raise _from_status(exc, target) from exc
    except openai.APIConnectionError as exc:
        raise FreebuffAPIError(f"could not reach {_where(target)}: {exc}") from exc
    except openai.OpenAIError as exc:
        # Everything else the SDK raises — a malformed base URL, a response that
        # fails validation. Wrapped so a caller never imports openai to catch
        # this module's failures, as the docstring promises.
        raise FreebuffAPIError(f"the Freebuff request failed: {exc}") from exc

    if not response.choices:
        raise FreebuffAPIError("the API returned no choices")
    # `response` is Any: **params makes the SDK overload untyped, so the text
    # is narrowed explicitly rather than leaking Any out of a str function.
    content = cast("str | None", response.choices[0].message.content)
    if not content:
        raise FreebuffAPIError(
            "the API returned no text (a tool-call-only reply is not handled here)"
        )
    return content

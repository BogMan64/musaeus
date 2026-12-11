"""The Freebuff client must never spend the wrong account's money.

`musaeus/freebuff_api.py` exists partly to stop one specific failure: the
openai SDK quietly reads OPENAI_API_KEY whenever `api_key` is not passed,
so a module that forgets to pass one bills whichever account that variable
names. These tests need no key and no network; they are the guard that the
fallback stays impossible and that a non-text message never leaves the
machine.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from musaeus import freebuff_api
from musaeus.network_policy import NetworkDenied, NetworkPolicy, get_gateway, policy


@pytest.fixture(autouse=True)
def paid_endpoint_by_default(monkeypatch):
    """Every test starts at the paid endpoint, whatever `.env` says.

    `freebuff_api` loads the project's `.env` at import (that is the one env
    loader, by design). So a developer who points FREEBUFF_BASE_URL at a local
    model -- which is the free setup the module documents -- would silently
    rewrite what these tests assert about keys, models and the policy. Each
    test states the endpoint it means; TestALocalModel sets its own.
    """
    monkeypatch.setenv("FREEBUFF_BASE_URL", freebuff_api.DEFAULT_BASE_URL)
    monkeypatch.delenv("FREEBUFF_API_KEY", raising=False)


class TestConfiguration:
    def test_the_key_never_falls_back_to_openai_api_key(self, monkeypatch):
        """THE BUG. An OpenAI key in the environment must not be used here."""
        monkeypatch.delenv("FREEBUFF_API_KEY", raising=False)
        monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-not-ours")
        with pytest.raises(freebuff_api.FreebuffConfigError, match="FREEBUFF_API_KEY"):
            freebuff_api.api_key()

    def test_a_key_that_is_not_fb_live_is_refused(self, monkeypatch):
        monkeypatch.setenv("FREEBUFF_API_KEY", "sk-openai-not-ours")
        with pytest.raises(freebuff_api.FreebuffConfigError, match="fb_live_"):
            freebuff_api.api_key()

    def test_a_fb_live_key_is_returned(self, monkeypatch):
        monkeypatch.setenv("FREEBUFF_API_KEY", "fb_live_abc123")
        assert freebuff_api.api_key() == "fb_live_abc123"

    def test_the_base_url_defaults_to_the_paid_endpoint(self, monkeypatch):
        monkeypatch.delenv("FREEBUFF_BASE_URL", raising=False)
        assert freebuff_api.base_url() == "https://freebuff.com/api/v1/paid"

    def test_the_base_url_comes_from_the_environment_without_a_trailing_slash(self, monkeypatch):
        monkeypatch.setenv("FREEBUFF_BASE_URL", "https://example.test/v1/")
        assert freebuff_api.base_url() == "https://example.test/v1"


class TestTextOnly:
    def test_an_image_part_is_refused(self):
        with pytest.raises(ValueError, match="Only text"):
            freebuff_api._text_messages([{"role": "user", "content": [{"type": "image_url"}]}])

    @pytest.mark.parametrize("role", ["developer", "tool"])
    def test_a_role_the_endpoint_does_not_document_is_refused(self, role):
        with pytest.raises(ValueError, match="role"):
            freebuff_api._text_messages([{"role": role, "content": "x"}])

    def test_an_empty_message_list_is_refused(self):
        with pytest.raises(ValueError, match="empty"):
            freebuff_api._text_messages([])


class _FakeCompletions:
    def __init__(self, *, content: str = "pong") -> None:
        self.content = content
        self.kwargs: dict | None = None

    def create(self, **kwargs):
        self.kwargs = kwargs
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=self.content))]
        )


class _FakeAPI:
    def __init__(self, **kwargs) -> None:
        self.completions = _FakeCompletions(**kwargs)
        self.chat = SimpleNamespace(completions=self.completions)


class TestTheRequestItSends:
    def test_only_the_parameters_given_are_sent(self, monkeypatch):
        """The endpoint 400s on unknown fields, so the body is asserted exactly."""
        monkeypatch.setenv("FREEBUFF_API_KEY", "fb_live_abc123")
        api = _FakeAPI()
        with policy(NetworkPolicy.ALLOWED):
            reply = freebuff_api.chat(
                [{"role": "user", "content": "ping"}],
                api=api,
                temperature=0.2,
                seed=7,
            )
        assert reply == "pong"
        sent = api.completions.kwargs
        assert sent["model"] == "claude-opus-5-5"
        assert sent["messages"] == [{"role": "user", "content": "ping"}]
        assert set(sent) == {"model", "messages", "temperature", "seed"}

    def test_an_unexpected_message_key_never_reaches_the_request(self):
        with pytest.raises(ValueError, match="unexpected key"):
            freebuff_api._text_messages([{"role": "user", "content": "x", "logprobs": True}])

    def test_an_sdk_error_without_a_status_is_wrapped(self, monkeypatch):
        openai = pytest.importorskip("openai")

        monkeypatch.setenv("FREEBUFF_API_KEY", "fb_live_abc123")

        def boom(**_kwargs):
            raise openai.OpenAIError("malformed base URL")

        api = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=boom)))
        with policy(NetworkPolicy.ALLOWED), pytest.raises(freebuff_api.FreebuffAPIError):
            freebuff_api.chat([{"role": "user", "content": "x"}], api=api)


class _Status:
    """An SDK status error, reduced to what the mapping reads."""

    def __init__(self, status: int, body=None, headers: dict | None = None) -> None:
        self.status_code = status
        self.body = body
        self.response = type("Response", (), {"headers": headers or {}})()

    def __str__(self) -> str:
        return f"stub status {self.status_code}"


class TestErrorTranslation:
    def test_401_is_an_auth_error_that_names_the_right_variable(self):
        exc = freebuff_api._from_status(_Status(401))
        assert isinstance(exc, freebuff_api.FreebuffAuthError)
        assert "FREEBUFF_API_KEY" in str(exc)

    def test_402_is_a_credits_error(self):
        exc = freebuff_api._from_status(_Status(402))
        assert isinstance(exc, freebuff_api.FreebuffCreditsError)

    def test_429_carries_the_retry_after_seconds(self):
        exc = freebuff_api._from_status(_Status(429, headers={"retry-after": "7"}))
        assert isinstance(exc, freebuff_api.FreebuffRateLimitError)
        assert exc.retry_after == 7.0
        assert "7s" in str(exc)

    def test_429_without_a_usable_retry_after_still_says_so(self):
        exc = freebuff_api._from_status(
            _Status(429, headers={"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"})
        )
        assert isinstance(exc, freebuff_api.FreebuffRateLimitError)
        assert exc.retry_after is None

    def test_400_explains_the_unknown_field_rule(self):
        exc = freebuff_api._from_status(
            _Status(400, body={"error": {"message": "unknown field: logprobs"}})
        )
        assert "unknown" in str(exc)
        assert "unknown field: logprobs" in str(exc)


class TestTheNetworkIsAskedFirst:
    def test_local_only_refuses_before_any_request(self, monkeypatch):
        monkeypatch.setenv("FREEBUFF_API_KEY", "fb_live_abc123")
        with policy(NetworkPolicy.LOCAL_ONLY), pytest.raises(NetworkDenied):
            freebuff_api.chat([{"role": "user", "content": "hello"}])

    def test_both_token_limits_at_once_is_refused_before_the_network(self, monkeypatch):
        monkeypatch.setenv("FREEBUFF_API_KEY", "fb_live_abc123")
        with policy(NetworkPolicy.LOCAL_ONLY), pytest.raises(ValueError, match="not both"):
            freebuff_api.chat(
                [{"role": "user", "content": "hello"}],
                max_tokens=10,
                max_completion_tokens=10,
            )


class TestALocalModel:
    """A local model costs nothing, needs no key of its own, and is not egress.

    Ollama serves an OpenAI-compatible endpoint on loopback, so the same
    client reaches it by changing one variable. These tests pin the three
    things that differ, and the one that must not: the gateway's allowance is
    loopback-only, so a remote or LAN base URL is still refused.
    """

    LOCAL = "http://127.0.0.1:11434/v1"

    def test_loopback_needs_no_key(self, monkeypatch):
        monkeypatch.setenv("FREEBUFF_BASE_URL", self.LOCAL)
        monkeypatch.delenv("FREEBUFF_API_KEY", raising=False)
        assert freebuff_api.api_key() == freebuff_api.LOCAL_KEY

    def test_a_configured_key_reaches_a_local_proxy(self, monkeypatch):
        """Local proxies that want a token are the shape this must not break.

        The free path is Ollama, which takes no key; but a proxy on 127.0.0.1
        (opencode's own setup runs two) needs the token it was configured
        with, and that token never leaves this machine. `fb_live_` is
        Freebuff's format, not a local server's, so the value is passed as it
        is rather than held to that shape.
        """
        monkeypatch.setenv("FREEBUFF_BASE_URL", self.LOCAL)
        monkeypatch.setenv("FREEBUFF_API_KEY", "local-proxy-token")
        assert freebuff_api.api_key() == "local-proxy-token"

    # The spellings themselves are tested once, in
    # tests/test_network_policy.py, where the rule lives. Here it is enough
    # that the client acts on them: a key, a model and a policy behave
    # differently on each of these than they do on a remote endpoint.

    def test_a_local_call_is_allowed_under_local_only(self, monkeypatch):
        """LOCAL_ONLY forbids egress; a model on this machine is not egress.

        The conftest fixture clears the process-wide gateway after every test,
        so the claim is that THIS call records no attempt.
        """
        monkeypatch.setenv("FREEBUFF_BASE_URL", self.LOCAL)
        api = _FakeAPI()
        gateway = get_gateway()
        with policy(NetworkPolicy.LOCAL_ONLY):
            assert freebuff_api.chat([{"role": "user", "content": "hi"}], api=api) == "pong"
        assert gateway.clean, gateway.attempts

    def test_a_local_call_defaults_to_the_local_model(self, monkeypatch):
        monkeypatch.setenv("FREEBUFF_BASE_URL", self.LOCAL)
        api = _FakeAPI()
        with policy(NetworkPolicy.LOCAL_ONLY):
            freebuff_api.chat([{"role": "user", "content": "hi"}], api=api)
        assert api.completions.kwargs["model"] == freebuff_api.DEFAULT_LOCAL_MODEL

    def test_a_named_model_is_still_honoured(self, monkeypatch):
        monkeypatch.setenv("FREEBUFF_BASE_URL", self.LOCAL)
        api = _FakeAPI()
        with policy(NetworkPolicy.LOCAL_ONLY):
            freebuff_api.chat([{"role": "user", "content": "hi"}], api=api, model="gemma3:4b")
        assert api.completions.kwargs["model"] == "gemma3:4b"

    def test_a_local_401_names_what_to_check(self, monkeypatch):
        """No Freebuff account to blame, and no fb_live_ key required."""
        monkeypatch.setenv("FREEBUFF_BASE_URL", self.LOCAL)
        exc = freebuff_api._from_status(_Status(401))
        assert "freebuff.com" not in str(exc)
        assert "must be a fb_live_ key" not in str(exc)
        assert "local" in str(exc)

    def test_a_local_402_does_not_point_at_freebuff_credits(self, monkeypatch):
        """A local server's 402 is its own quota, not a Freebuff balance."""
        monkeypatch.setenv("FREEBUFF_BASE_URL", self.LOCAL)
        exc = freebuff_api._from_status(_Status(402))
        assert isinstance(exc, freebuff_api.FreebuffCreditsError)
        assert "freebuff.com" not in str(exc)
        assert "quota" in str(exc)

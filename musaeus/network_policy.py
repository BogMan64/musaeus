#!/usr/bin/env python3
"""
MUSAEUS — Network policy gateway (P0-05).

Preview must be local-only: it may not dispatch transport. Enforcing that
by auditing call sites does not hold, because the set of call sites
changes -- mb_enrich, various_artists_fix and acousticid each reach the
network today and nothing stops a fourth being added tomorrow without
anyone remembering this rule.

So the policy is a gateway rather than a convention. Code asks permission
before connecting, and under LOCAL_ONLY the answer is no -- unless the
caller names this machine as its own target, which it has to ask for (see
`allow_loopback` below).

One detail that matters, learned from the disposable-vault work: several
stages wrap their network calls in `except Exception`. mb_enrich._search_artist
and acousticid._acousticid_lookup both do. A policy that raises a custom
exception is therefore SWALLOWED at the call site and the stage carries on
reporting a clean miss -- indistinguishable from "the artist wasn't found".
That is exactly the silent-no-op shape this project has been bitten by five
times.

Two things follow:

  1. Every denial is RECORDED before it is raised. The record survives the
     broad except, so a test can assert "no connection was attempted" even
     when the stage swallows the exception.
  2. The denial is reported as an attempt, not a failure -- because from
     the policy's point of view, code trying to reach the network during a
     preview is the finding, whether or not the caller noticed.

"Local-only" names what the policy is FOR: this machine. A loopback target
-- a model server, a local proxy -- is therefore not egress, and a caller
that knows it means loopback (the LLM client does) may say so by passing
`allow_loopback=True`. That is opt-in and deliberately not the default:
several callers fetch URLs that arrive in third-party JSON -- art_sources
takes artwork URLs straight out of iTunes, Deezer and Wikipedia replies --
and a global allowance would let a hostile upstream steer a preview into a
local service. A LAN address is a different machine: egress, always refused.
"""

from __future__ import annotations

import ipaddress
import re
import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from urllib.parse import urlsplit


class NetworkPolicy(Enum):
    LOCAL_ONLY = "local-only"  # preview and any unattended default
    ALLOWED = "allowed"  # explicit, execute-mode only


#: Query parameters that carry a credential. Their values never reach a log,
#: an exception text or the gateway's record (Codex audit 2026-10-16, F5:
#: Last.fm's api_key appeared in DEBUG logs and in the gateway's denials).
_SECRET_PARAMS = re.compile(
    r"([?&;](?:api[-_]?key|apikey|key|client|client_id|client_secret|api_?sig|sig|token|access_token|secret|password)=)[^&#;]*",
    re.I,
)


def redact(url: str) -> str:
    """*url* with every credential-looking query value replaced."""
    return _SECRET_PARAMS.sub(r"\1REDACTED", url or "")


class NetworkDenied(RuntimeError):
    """Raised when code attempts transport under LOCAL_ONLY."""


def is_loopback(target: str) -> bool:
    """True when *target* is this machine: 127.0.0.0/8, ::1, or `localhost`.

    Loopback only. A LAN address is another machine and stays egress, so a
    model server on 192.168.1.50 is still refused under LOCAL_ONLY.

    The odd spellings are deliberate: the resolver accepts `127.1`,
    `2130706433` and `[::ffff:127.0.0.1]` as this machine, so a policy that
    called them remote would refuse a connection that never leaves the box
    and demand a credential for a server that has none.
    """
    try:
        host = urlsplit(target).hostname or ""
    except ValueError:  # malformed: not local, and the request will say so
        return False
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        addr: ipaddress.IPv4Address | ipaddress.IPv6Address | None = ipaddress.ip_address(host)
    except ValueError:
        addr = None
    if addr is not None:
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        return addr.is_loopback
    # inet_aton is the OS's own parser, so it accepts the short and decimal
    # forms above. A name that is not an address raises OSError.
    try:
        return socket.inet_aton(host)[0] == 127
    except OSError:
        return False


@dataclass
class Gateway:
    """Holds the policy and records every attempt made through it."""

    policy: NetworkPolicy = NetworkPolicy.LOCAL_ONLY
    attempts: list[str] = field(default_factory=list)
    denials: list[str] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def check(self, target: str, *, allow_loopback: bool = False) -> None:
        """Ask permission to reach *target*. Raises under LOCAL_ONLY.

        The attempt is recorded BEFORE raising, so a caller that wraps this
        in `except Exception` cannot erase the evidence -- see the module
        docstring.

        `allow_loopback` lets a caller whose own target is this machine
        through without a record: it is not egress. It is off by default and
        named at the call site, because a caller that fetches URLs from
        third-party data cannot know where they point.
        """
        if allow_loopback and is_loopback(target):
            return
        shown = redact(target)
        with self._lock:
            self.attempts.append(shown)
            if self.policy is NetworkPolicy.LOCAL_ONLY:
                self.denials.append(shown)
        if self.policy is NetworkPolicy.LOCAL_ONLY:
            raise NetworkDenied(
                f"network access to {shown!r} refused: policy is local-only. "
                "Preview never performs external lookups."
            )

    @property
    def clean(self) -> bool:
        """True when nothing even tried to reach the network.

        A loopback target a caller explicitly allowed with `allow_loopback`
        is not recorded here: it never reaches the network, which is the
        claim this property makes.
        """
        return not self.attempts

    def reset(self) -> None:
        with self._lock:
            self.attempts.clear()
            self.denials.clear()


#: Process-wide default. Local-only, so anything that forgets to ask is
#: safe by omission rather than dangerous by omission.
_gateway = Gateway()


def get_gateway() -> Gateway:
    return _gateway


def set_policy(policy: NetworkPolicy) -> None:
    _gateway.policy = policy


def check(target: str, *, allow_loopback: bool = False) -> None:
    """Module-level convenience for call sites."""
    _gateway.check(target, allow_loopback=allow_loopback)


@contextmanager
def policy(policy: NetworkPolicy) -> Iterator[Gateway]:
    """Set the process-wide policy for a block, and restore it after.

    The gateway is module-level mutable state, which means a caller that
    sets ALLOWED and does not put it back leaves *everything afterwards in
    the process* running permissive -- including, in a test session, every
    test that happens to run later. That is not hypothetical: a P0-14 test
    read the policy and so passed in isolation and failed in the full
    suite, which was the leak showing itself.

    `set_policy` is kept for callers that genuinely want a lasting change,
    but anything scoped should use this instead, because "restore it
    afterwards" is exactly the discipline that gets skipped on the error
    path.
    """
    previous = _gateway.policy
    _gateway.policy = policy
    try:
        yield _gateway
    finally:
        _gateway.policy = previous

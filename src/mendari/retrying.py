# SPDX-License-Identifier: Apache-2.0
"""How the repository's own callers answer a server that cannot do the work now (ADR-0029).

A Mendari server that cannot take a request now answers `503` with a `Retry-After`: its
database was too busy (`StoreBusy`), it runs as much work that calls a model as it may
(`Overloaded`), a decision it made could not be recorded (`DecisionUnrecorded`), or it was told
to stop while it evaluated an agent (`EvaluationCut`). Nothing of the request was kept that
asking again would do twice (what it spends is counted again; a job takes up its next step), a
decision's included, so asking again is safe, and the server's own
`Retry-After` (1 to 3 s, drawn at random so that callers refused together do not come back
together) says when. The server holds that to be true: it records what each request's work
commits, and a request that kept something is never answered so (`core/db.py` `kept`,
`server/errors.py` `answered`). `Retrying`, the transport each of Mendari's own HTTP clients is
built on (the registry's client, `hub/client.py`, and the sandbox's commands against an
engine), asks again after those seconds, `TRIES` times in all at most.

Not asked again:

- **a `503` with no `Retry-After`**: it is not about load (a provider that is not set up, an
  instance whose store writes nothing), and asking again soon would change nothing; or the
  request changed something before the database became busy (`PartlyDone`), and sent again it
  could do twice what was kept;
- **a `Retry-After` longer than `LONGEST_WAIT_S`**, or one that is a date: waiting it out is
  the caller's choice, not a client's;
- **a request whose answer never came** (a connection cut, a client's timeout): it may have
  been done, and until requests carry a key that makes asking twice safe (wave E4), asking
  again could make a second decision;
- **a body that cannot be sent twice** (a stream read as it is sent).
"""

from __future__ import annotations

import time

import httpx

# Tries in all, the first included.
TRIES = 3
# The longest `Retry-After` waited out, in seconds: Mendari's are 1 to 3 s.
LONGEST_WAIT_S = 30.0


def _pause(seconds: float) -> None:
    time.sleep(seconds)


def retry_after_s(response: httpx.Response) -> float | None:
    """The seconds a `503` asks to be waited before the request is sent again (its
    `Retry-After`, a whole number of seconds), or None: not a `503`, no `Retry-After`, a date,
    or longer than `LONGEST_WAIT_S`."""
    if response.status_code != 503:
        return None
    raw = response.headers.get("retry-after", "").strip()
    if not raw.isascii() or not raw.isdigit():
        return None
    seconds = float(raw)
    return seconds if seconds <= LONGEST_WAIT_S else None


class Retrying(httpx.BaseTransport):
    """`transport` (by default httpx's own), asking again a request answered `503` with a
    `Retry-After`, after those seconds, `tries` times in all at most. Every other answer, and
    the last, is the caller's as it came."""

    def __init__(self, transport: httpx.BaseTransport | None = None, *, tries: int = TRIES):
        self._transport = transport if transport is not None else httpx.HTTPTransport()
        self._tries = tries

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        # A body held whole can be sent again; one read from a stream as it goes cannot (asked
        # before the first send, which a stream's reader may turn into one held whole).
        sendable = isinstance(request.stream, httpx.ByteStream)
        tried = 1
        while True:
            response = self._transport.handle_request(request)
            wait = retry_after_s(response)
            if wait is None or tried >= self._tries or not sendable:
                return response
            response.close()  # its connection back to the pool, its body unread
            _pause(wait)
            tried += 1

    def close(self) -> None:
        self._transport.close()

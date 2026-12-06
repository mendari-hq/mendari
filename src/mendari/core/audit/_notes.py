# SPDX-License-Identifier: Apache-2.0
"""Notes: free text a person writes about a decision, and the texts and arguments an agent
wrote, kept apart from the chain, which holds a commitment to each (`_commitment`)."""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Mapping
from typing import Any

from mendari.core import ids, tenancy
from mendari.core.audit._base import _canonical, _now
from mendari.core.audit._chain import _Chain
from mendari.core.db import Session as _Session
from mendari.core.phi import NOTE_AAD
from mendari.errors import NoteError


class _Notes(_Chain):
    # -- notes ---------------------------------------------------------------------------------
    # Notes follow inputs. Who may read one: under PHI mode `off`, whoever may read the decision
    # (as its input is in the record); otherwise only a `reader` (a signed-in role that may read
    # inputs), and each such read is chained as the decision's `input.read`. A note is kept
    # sealed (AES-GCM under the PHI key, `phi.seal_note`) under `encrypt`, as plain JSON under
    # `off` (a row's `sealed` is JSON when it starts with "{", which base64 never does), and is
    # refused under `hash`, which promises to keep no free text. Erasing a note (a person's
    # request, or retention) empties its row and chains `note.erased`.

    def _may_keep(self, note: str | None) -> str | None:
        """The note to keep (None for none or blank); refused before anything is written under
        PHI mode `hash`, so a review or rating with a note is refused whole, never kept without
        it."""
        note = (note or "").strip() or None
        if note is not None and self.phi.mode == "hash":
            raise NoteError("PHI mode hash keeps no free text: send it without a note")
        return note

    def _keep_note(
        self,
        db: _Session,
        decision_id: str,
        event: str,
        text: str | None,
        *,
        note_id: str | None = None,
    ) -> dict[str, str] | None:
        """Keep a note in the session that chains its event; its `note_ref`, or None."""
        if text is None:
            return None
        self._refuse_plaintext(db)  # under `off` a note is kept as it is (on the open session)
        if self.phi.mode == "encrypt":
            self._refuse_retired(db)
        note_id = note_id or str(ids.uuid4())
        salt = ids.token_bytes(NOTE_SALT_BYTES)
        body = {"salt": base64.b64encode(salt).decode(), "text": text}
        sealed = (
            self.phi.seal_note(note_id, decision_id, body)
            if self.phi.mode == "encrypt"
            else _canonical(body)
        )
        db.all(
            "INSERT INTO notes (id, decision_id, event, org, created_at, sealed) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (note_id, decision_id, event, tenancy.current() or tenancy.DEFAULT_ORG, _now(), sealed),
        )
        return {"id": note_id, "sha256": _commitment(salt, text)}

    def _note_body(self, row: Mapping[str, Any]) -> dict[str, Any] | None:
        """A kept note's `{salt, text}`; None when sealed under a key this deployment does not
        have (it is no longer in mode `encrypt`)."""
        sealed = str(row["sealed"])
        if sealed.startswith("{"):
            body: dict[str, Any] = json.loads(sealed)
            return body
        if self.phi.mode != "encrypt":
            return None
        opened: dict[str, Any] = self.phi.open_note(row["id"], row["decision_id"], sealed)
        return opened

    def _note_view(self, row: Mapping[str, Any], reader: str | None) -> tuple[str, str | None]:
        """What one may see of a kept note: ("open", text), ("sealed", None) or ("erased",
        None)."""
        if row["sealed"] is None:
            return "erased", None
        if self.phi.mode != "off" and not reader:
            return "sealed", None
        body = self._note_body(row)
        return ("sealed", None) if body is None else ("open", str(body["text"]))


# A kept note's salt, in bytes: `verify` refuses a note whose salt is any other length.
NOTE_SALT_BYTES = 32


def _commitment(salt: bytes, text: str) -> str:
    """A note's commitment, chained in its event's `note_ref`: hiding (a 32-byte salt kept only
    with the note) and binding (SHA-256)."""
    return hashlib.sha256(NOTE_AAD + salt + text.encode()).hexdigest()

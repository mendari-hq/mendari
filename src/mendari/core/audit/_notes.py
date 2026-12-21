# SPDX-License-Identifier: Apache-2.0
"""Notes: free text a person writes about a decision, and the texts and arguments an agent
wrote, kept apart from the chain, which holds a commitment to each (`_commitment`)."""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

from mendari.core import ids, tenancy
from mendari.core.audit._base import SALT_BYTES, _canonical, _commitment_salt, _now
from mendari.core.audit._chain import _Chain
from mendari.core.audit._schema import PROTECTED, RETIRED
from mendari.core.db import Insert, Read, Write
from mendari.core.db import Session as _Session
from mendari.core.phi import NOTE_AAD, key_id
from mendari.errors import MendariError, NoteError, Unavailable

# A note's row (`notes`), its columns in the order `_made_note` gives them.
NOTE_COLUMNS = ("id", "decision_id", "event", "org", "created_at", "sealed")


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
        row, note_ref = self._made_note(decision_id, event, text, note_id=note_id)
        db.all(
            "INSERT INTO notes (id, decision_id, event, org, created_at, sealed) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            row,
        )
        return note_ref

    def _note_reads(self) -> list[Read]:
        """What a converted site that keeps a note reads in its opening (ADR-0038), the facts
        `_keep_note` reads in its session: the database's protection, then whether a rotation
        retired this deployment's key (under `encrypt`). Their rows go to `_note_kept`."""
        current = key_id(self.phi.key) if self.phi.mode == "encrypt" and self.phi.key else ""
        return [
            Read("SELECT value FROM settings WHERE name = ?", (PROTECTED,)),
            Read("SELECT name FROM settings WHERE name = ?", (RETIRED + current,)),
        ]

    def _note_kept(
        self,
        found: Sequence[Sequence[Mapping[str, Any]]],
        decision_id: str,
        event: str,
        text: str | None,
        *,
        note_id: str | None = None,
    ) -> tuple[dict[str, str] | None, list[Write]]:
        """`_keep_note` in a converted session: refused as it refuses, from what the opening
        read (`found`, `_note_reads`' rows); the note's `note_ref` and its row's write."""
        if text is None:
            return None, []
        self._sealing_refused(found)
        row, note_ref = self._made_note(decision_id, event, text, note_id=note_id)
        return note_ref, [Insert("notes", NOTE_COLUMNS, (row,))]

    def _sealing_refused(self, found: Sequence[Sequence[Mapping[str, Any]]]) -> None:
        """What `_refuse_plaintext` and `_refuse_retired` refuse, from what a converted
        session's opening read of them (`found`, `_note_reads`' rows): under `off`, a protected
        database (nothing is kept as it is in one); under `encrypt`, a key a rotation retired
        (nothing more is sealed under it). For any site that keeps what is sealed under the PHI
        key, or kept as it is under `off`: a note, a dataset, a round's texts, a token."""
        protected, retired = found
        if self.phi.mode == "off":  # under `off` a text is kept as it is, if the store may
            mark = str(protected[0]["value"]) if protected else None
            self._refuse_marked(mark if self.protected is None else None)
        if self.phi.mode == "encrypt" and retired:
            raise self._retired()

    def _made_note(
        self, decision_id: str, event: str, text: str, *, note_id: str | None = None
    ) -> tuple[tuple[str, str, str, str, str, str], dict[str, str]]:
        """A note made to be kept, in no session: its `notes` row (`id`, `decision_id`,
        `event`, `org`, `created_at`, `sealed`) and the `note_ref` its event chains. A
        decision's record makes its notes so before the chain's lock (ADR-0033); the write's
        refusals are its own (`_keep_note`, `_Decisions._write`)."""
        note_id = note_id or str(ids.uuid4())
        salt = ids.token_bytes(SALT_BYTES)
        body = {"salt": base64.b64encode(salt).decode(), "text": text}
        sealed = (
            self.phi.seal_note(note_id, decision_id, body)
            if self.phi.mode == "encrypt"
            else _canonical(body)
        )
        org = tenancy.current() or tenancy.DEFAULT_ORG
        row = (note_id, decision_id, event, org, _now(), sealed)
        return row, {"id": note_id, "sha256": _commitment(salt, text)}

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

    def _note_opened(self, row: Mapping[str, Any]) -> tuple[str, str] | None:
        """A kept note's text and the commitment it makes; None where this deployment cannot
        open it: sealed under a key it lacks, or served under a mode that opens none, or
        damaged. A check for whoever asks whether it opens, too: what is opened is shown to
        nobody but a reader (`_note_view`)."""
        try:
            body = self._note_body(row)
            salt = _commitment_salt(body.get("salt")) if isinstance(body, Mapping) else None
            text = body.get("text") if isinstance(body, Mapping) else None
            if salt is None or not isinstance(text, str):
                return None
            return text, _commitment(salt, text)
        except Unavailable:
            raise
        except (MendariError, ValueError, RecursionError):  # a lone surrogate is a ValueError
            return None

    def _note_view(
        self, row: Mapping[str, Any], reader: str | None, said: Any = None
    ) -> tuple[str, str | None]:
        """What one may see of a kept note: ("open", text), ("sealed", None), ("erased", None),
        or ("unreadable", None), whoever asks, for one this deployment cannot open, or whose
        text is not the one its event committed to (`said`; None: not checked)."""
        if row["sealed"] is None:
            return "erased", None
        opened = self._note_opened(row)
        if opened is None or (said is not None and opened[1] != said):
            return "unreadable", None
        if self.phi.mode != "off" and not reader:
            return "sealed", None
        return "open", opened[0]


def _commitment(salt: bytes, text: str) -> str:
    """A note's commitment, chained in its event's `note_ref`: hiding (a 32-byte salt kept only
    with the note) and binding (SHA-256)."""
    return hashlib.sha256(NOTE_AAD + salt + text.encode()).hexdigest()

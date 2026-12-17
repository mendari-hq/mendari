# SPDX-License-Identifier: Apache-2.0
"""Audit trail and human-review queue, backed by SQLite (local) or Postgres (hosted).

Every decision is written once as an immutable record. Later facts (a reviewer's final label,
an observed downstream outcome) are *appended* as events, never edited into the record. Events
form a hash chain, so `verify()` detects any row that was altered or removed after the fact.

`AuditStore("var/mendari.db")` uses SQLite; `AuditStore("postgresql://...")` uses Postgres.
Both backends run the same SQL (written with `?` placeholders) and the same hash chain.
"""

# ruff: noqa: F401
# Every name the store's one module held is importable from here, as it was: its callers and
# its tests import from `mendari.core.audit`, never from a module of the package. So the
# imports below are what this module is for, and none is unused. A module reads its own
# global, though, never this one's: a test that sets one of these names (the clock `_now`, a
# limit) sets it in every module that holds it (`tests/conftest.py`, `set_in_store`).
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import secrets
import statistics
import time
import uuid
from collections import Counter
from collections.abc import Callable, Hashable, Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from mendari.core import accounts, actions, clock, tenancy
from mendari.core.audit._accounts import _Accounts, _invitation_status, _membership
from mendari.core.audit._administrative_events import (
    OFF_DECISION_KINDS,
    _administrative,
    _AdministrativeEvents,
)
from mendari.core.audit._base import (
    SALT_BYTES,
    _Base,
    _canonical,
    _commitment_salt,
    _just_after,
    _key,
    _later,
    _mark,
    _now,
    _parsed,
    _scope,
    _sha,
    break_glass_reason,
)
from mendari.core.audit._chain import _SEPARATOR, _Chain, _chain_hash
from mendari.core.audit._decisions import (
    _DECISION_SQL,
    _EVENT_SQL,
    _JOINED,
    _REFUSED,
    _STATES,
    _UPDATED,
    _atom,
    _conditions,
    _decision,
    _Decisions,
    _events_of,
    _Field,
    _followed_by,
    _give_evidence,
    _held_input,
    _joined,
    _page,
    _pair,
    _row,
    _show_note,
    _show_own_note,
    _take_evidence,
    _texts,
    _total,
    _with_actions,
    _with_outputs,
    _withhold,
)
from mendari.core.audit._feedback import _Feedback, _feedback_item, _right_answer
from mendari.core.audit._fhir_replay import DecisionReplay
from mendari.core.audit._governance import HOLD_TRIES_S, _Governance
from mendari.core.audit._health import HealthFigures, _Health
from mendari.core.audit._log import LAG, LAG_COUNTED, LOG_CHAIN, _Log, lag_of
from mendari.core.audit._machines import _jwks, _key_status, _key_summary, _Machines, _thumbprint
from mendari.core.audit._notes import _commitment, _Notes
from mendari.core.audit._operations import _Operations
from mendari.core.audit._order import OrderFinding, StopOrder, check_stop_order
from mendari.core.audit._replay_scan import ScanRefused, ScanRow, _ReplayScan
from mendari.core.audit._reports import _Reports
from mendari.core.audit._retention import _Retention
from mendari.core.audit._review import (
    _REVEALED_AT_ONCE,
    UNRESOLVED_AFTER,
    UNRESOLVED_READ,
    _asked,
    _check_label,
    _resolution,
    _Review,
    _verdicts,
    unresolved_actions,
)
from mendari.core.audit._rotation import _Rotation
from mendari.core.audit._schema import (
    _APPEND_BATCH,
    _CHAIN_LOCK,
    _PRIORITY_ORDER,
    _REVIEWABLE,
    _TABLES,
    _WRITTEN_COMMITTED,
    ADMINISTRATIVE_KINDS,
    BREAK_GLASS_REASON,
    CARD_FEEDBACK,
    CHECK_FAILURES_SHOWN,
    DECISION_KINDS,
    DEPLOYMENT_KINDS,
    ENGINE_SCHEMA,
    ERASE_REASONS,
    FIRST_ADMIN,
    FIRST_ADMIN_BY,
    GENESIS,
    HASH_EPOCH,
    HISTORY_LIMIT,
    KEY_DAYS,
    KEY_MAX_DAYS,
    KEY_MAX_OVERLAP_HOURS,
    KEY_OVERLAP_HOURS,
    KEYS_CHAIN,
    KNOWN,
    LOG_ALIVE,
    LOG_OPENED_AT,
    LOG_ORIGIN,
    LOG_ROOT,
    MACHINE_ROLES,
    MONITOR_KEPT_DAYS,
    NOTICE_EVENT,
    PERSON_KINDS,
    PROTECTED,
    PURGE_BATCH,
    RESULT_EVENTS,
    RETENTION_CHAIN,
    RETIRED,
    ROTATE_BATCH,
    ROTATION_TARGET,
    RUN_JOBS,
    RUN_OUTCOMES,
    SEALED_KINDS,
    SESSION_GROUPS,
    SESSION_PURGE_BATCH,
    SESSIONS_CHAIN,
    STORE_STATES,
    STORE_VERSION_COLUMNS,
    SUBJECT_TABLES,
    SYSTEM_ID,
    TEXT_HELD,
    TEXT_RESOLVED,
    USAGE_PURPOSES,
    VERDICTS,
    QuestionLabels,
    Rating,
    _migrate,
    check_engine_opening,
)
from mendari.core.audit._sessions import (
    _SESSION_KIND,
    _opened,
    _opener,
    _sealed,
    _session_key,
    _Sessions,
)
from mendari.core.audit._statistics import _DAILY_REVIEWS, _percentile, _Statistics, truth_label
from mendari.core.audit._usage import Counted, _Usage, usage_insert, usage_totals
from mendari.core.audit._verify import (
    _DECISION_CHAINED,
    _DECISION_STATES,
    _NO_ROW,
    _VERIFY_BATCH,
    _VERIFY_PAGE,
    _at,
    _attributed,
    _chain_bound,
    _chain_break,
    _chain_count,
    _chain_pages,
    _checkpoints,
    _record_sha,
    _row_as_chained,
    _subject_orgs,
    _unsettled,
    _Verification,
    store_version_sha256,
)
from mendari.core.audit._workflow_runs import _run_decision, _WorkflowRuns
from mendari.core.audit._write import Answering, RecordAttempt, Stops, StopsMoved
from mendari.core.db import Backend as _Backend
from mendari.core.db import Baseline, connect
from mendari.core.db import Session as _Session
from mendari.core.phi import NOTE_AAD, PhiPolicy, key_id, token_key
from mendari.core.query import Atom, Page, Query, Within
from mendari.core.rate_buckets import RateBuckets
from mendari.core.session_seal import SealError, seal, unseal
from mendari.core.spec import Outcome
from mendari.errors import (
    AgentNotFoundError,
    AuthError,
    InvitationRefused,
    MendariError,
    NoteError,
    ProviderError,
    ReviewError,
    UnknownCard,
)

# -- store ---------------------------------------------------------------------------------
# One class, assembled from one part for each module of the package. The modules stand in
# layers, each reading those below it and none beside it (`pyproject.toml` holds the order,
# `[tool.importlinter]`, and CI checks it):
#
#   _schema          the tables, the kinds of event, the store's names and limits
#   _base            opening the database, its marks, the helpers every part shares
#   _chain           appending to the hash chain
#   _notes, _usage   kept texts and their commitments; the usage ledger and daily counts
#   _decisions       a decision's record and its reads
#   and the parts, none reading another: _review, _feedback, _reports, _retention, _rotation,
#   _verify, _sessions, _governance, _operations, _machines, _accounts,
#   _administrative_events, _statistics, _workflow_runs
#   _health          what health reads of several parts, in one snapshot


class AuditStore(
    _Health,
    _ReplayScan,
    _Review,
    _Feedback,
    _Reports,
    _Usage,
    _Operations,
    _Verification,
    _Retention,
    _Rotation,
    _Sessions,
    _Governance,
    _Machines,
    _Accounts,
    _AdministrativeEvents,
    _Statistics,
    _WorkflowRuns,
    _Log,
):
    def __enter__(self) -> AuditStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

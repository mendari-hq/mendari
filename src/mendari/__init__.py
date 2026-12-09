# SPDX-License-Identifier: Apache-2.0
"""Mendari: evaluate, govern and deploy healthcare AI agents.

from mendari import Decision

agent = Decision.from_hub("mendari/portal-message-agent")
result = agent({"message": {"body": "I need a refill on my lisinopril."}})
result.outcome, result.recommendation
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

__version__ = "0.4.1"

# Each public name, and the module it is read from on first use (PEP 562): importing the package,
# or any module of it (`mendari.cli`, `mendari.core.db`), loads none of them until one is asked
# for, so a command that needs none of them (`mendari --help`) never pays for them.
_PUBLIC = {
    "Agent": "mendari.core.agent",
    "AuditStore": "mendari.core.audit",
    "CallBudget": "mendari.core.decision",
    "Decision": "mendari.core.decision",
    "DecisionResult": "mendari.core.decision",
    "GovernanceOverride": "mendari.core.policy",
    "Outcome": "mendari.core.spec",
    "Priority": "mendari.core.spec",
    "RiskLevel": "mendari.core.spec",
    "load_agent": "mendari.core.agent",
    "resolve_agent": "mendari.core.registry",
}

if TYPE_CHECKING:
    from mendari.core.agent import Agent, load_agent
    from mendari.core.audit import AuditStore
    from mendari.core.decision import CallBudget, Decision, DecisionResult
    from mendari.core.policy import GovernanceOverride
    from mendari.core.registry import resolve_agent
    from mendari.core.spec import Outcome, Priority, RiskLevel

__all__ = [
    "Agent",
    "AuditStore",
    "CallBudget",
    "Decision",
    "DecisionResult",
    "GovernanceOverride",
    "Outcome",
    "Priority",
    "RiskLevel",
    "load_agent",
    "resolve_agent",
]


def __getattr__(name: str) -> Any:
    """A public name, imported from its module the first time it is asked for, and kept here."""
    module = _PUBLIC.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})

# SPDX-License-Identifier: Apache-2.0
"""The registry's people-only calls on an existing organization-pinned session."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

if TYPE_CHECKING:
    from mendari.client._client import Answer

_VERSION = "/api/registry/review/agents/{namespace}/{name}/{version}"
_CLAIM = "/api/registry/review/namespaces/{namespace}"
REGISTRY_OPERATIONS = {
    ("POST", "/api/registry/namespaces"): "claim_namespace",
    ("POST", "/api/registry/namespaces/{namespace}/keys"): "add_publisher_key",
    ("POST", "/api/registry/tokens"): "mint_publisher_token",
    ("DELETE", "/api/registry/tokens/{token_id}"): "revoke_publisher_token",
    ("POST", "/api/registry/sites"): "register_site",
    ("POST", "/api/registry/sites/{site_id}/keys"): "add_site_key",
    ("DELETE", "/api/registry/sites/{site_id}/keys/{key_id}"): "revoke_site_key",
    ("POST", "/api/registry/review/sites/{site_id}"): "decide_site",
    ("POST", _CLAIM): "decide_namespace",
    ("POST", _CLAIM + "/publisher-type"): "set_publisher_type",
    ("POST", _VERSION): "review_version",
    ("POST", _VERSION + "/recall"): "recall_version",
    ("POST", _VERSION + "/delete"): "delete_version",
}
_CALLS = {name: route for route, name in REGISTRY_OPERATIONS.items()}


def registry_path(operation: str, params: dict[str, str]) -> tuple[str, str]:
    """Substitute individual path components without allowing traversal."""
    method, path = _CALLS[operation]
    if "agent_id" in params:
        namespace, _, name = params.pop("agent_id").partition("/")
        params.update(namespace=namespace, name=name)
    if any(
        not value
        or not value.isprintable()
        or value in (".", "..")
        or "/" in value
        or "\\" in value
        for value in params.values()
    ):
        raise ValueError("supply one identifier for each registry path component")
    return method, path.format(**{k: quote(v, safe=":") for k, v in params.items()})


class RegistryClient(ABC):
    @abstractmethod
    def _admin(
        self, operation: str, key: str | None, body: dict[str, Any] | None = None, **params: str
    ) -> Answer: ...

    def claim_namespace(
        self, name: str, *, display_name: str = "", key: str | None = None
    ) -> Answer:
        return self._admin("claim_namespace", key, {"name": name, "display_name": display_name})

    def add_publisher_key(
        self, namespace: str, public_pem: str, *, key: str | None = None
    ) -> Answer:
        return self._admin(
            "add_publisher_key", key, {"public_pem": public_pem}, namespace=namespace
        )

    def mint_publisher_token(
        self, namespace: str, name: str, *, days: int = 90, key: str | None = None
    ) -> Answer:
        """A replay has issuance metadata only. Revoke a lost token before minting another."""
        return self._admin(
            "mint_publisher_token", key, {"namespace": namespace, "name": name, "days": days}
        )

    def revoke_publisher_token(self, token_id: str, *, key: str | None = None) -> Answer:
        return self._admin("revoke_publisher_token", key, token_id=token_id)

    def register_site(self, name: str, *, key: str | None = None) -> Answer:
        return self._admin("register_site", key, {"name": name})

    def add_site_key(
        self, site_id: str, public_pem: str, proof: str, *, key: str | None = None
    ) -> Answer:
        return self._admin(
            "add_site_key", key, {"public_pem": public_pem, "proof": proof}, site_id=site_id
        )

    def revoke_site_key(
        self,
        site_id: str,
        key_id: str,
        *,
        reason: str,
        compromised: bool = False,
        key: str | None = None,
    ) -> Answer:
        return self._admin(
            "revoke_site_key",
            key,
            {"reason": reason, "compromised": compromised},
            site_id=site_id,
            key_id=key_id,
        )

    def decide_site(
        self, site_id: str, decision: str, *, note: str = "", key: str | None = None
    ) -> Answer:
        return self._admin(
            "decide_site", key, {"decision": decision, "note": note}, site_id=site_id
        )

    def decide_namespace(
        self, namespace: str, decision: str, *, note: str = "", key: str | None = None
    ) -> Answer:
        return self._admin(
            "decide_namespace", key, {"decision": decision, "note": note}, namespace=namespace
        )

    def set_publisher_type(
        self, namespace: str, publisher_type: str, *, key: str | None = None
    ) -> Answer:
        return self._admin(
            "set_publisher_type", key, {"publisher_type": publisher_type}, namespace=namespace
        )

    def review_version(
        self,
        agent_id: str,
        version: str,
        *,
        risk_level: int,
        note: str = "",
        key: str | None = None,
    ) -> Answer:
        return self._admin(
            "review_version",
            key,
            {"risk_level": risk_level, "note": note},
            agent_id=agent_id,
            version=version,
        )

    def recall_version(
        self, agent_id: str, version: str, *, reason: str, severity: str, key: str | None = None
    ) -> Answer:
        return self._admin(
            "recall_version",
            key,
            {"reason": reason, "severity": severity},
            agent_id=agent_id,
            version=version,
        )

    def delete_version(
        self, agent_id: str, version: str, *, reason: str, key: str | None = None
    ) -> Answer:
        return self._admin(
            "delete_version", key, {"reason": reason}, agent_id=agent_id, version=version
        )

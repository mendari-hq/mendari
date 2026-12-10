# SPDX-License-Identifier: Apache-2.0
"""The engine's signed log over its audit chain (ADR-0039, docs/spec/log.md): the leaves and the
tiles (`tiles.py`), the keys and the heads (`heads.py`), and what makes them from committed events,
outside the chain's lock (`integrator.py`). Its format, and every check of it, is
`mendari.log_format`'s; its tables are the audit store's (`core/audit/_schema.py`)."""

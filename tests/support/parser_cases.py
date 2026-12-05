# SPDX-License-Identifier: Apache-2.0
"""Small synthetic JSON documents and reproducible property-test settings."""

from __future__ import annotations

import os

from hypothesis import HealthCheck, settings
from hypothesis import strategies as st

parser_settings = settings(
    max_examples=int(os.environ.get("MENDARI_FUZZ_EXAMPLES", "25")),
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
word = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=1, max_size=20)
documents = st.recursive(
    st.none() | st.booleans() | st.integers(-10000, 10000) | st.text(max_size=48),
    lambda children: st.lists(children, max_size=4) | st.dictionaries(word, children, max_size=4),
    max_leaves=12,
)

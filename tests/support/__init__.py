# SPDX-License-Identifier: Apache-2.0
"""Support code for the tests, outside the product: what only the fixture agents use (their
synthetic data, their cases as FHIR records, a vendor-shaped EHR profile of them), and the two
measuring tools the tests and `scripts/bench_chain.py` share (`round_trips`, which counts what
goes to Postgres, and `delay_proxy`, which puts the database a measured time away)."""

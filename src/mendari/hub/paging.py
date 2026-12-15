# SPDX-License-Identifier: Apache-2.0
"""A long read of the registry's tables, a page in memory at a time (ADR-0041, section 4).

`RegistryStore.verify` and the log's `check_history` read whole tables inside one snapshot. Each
page follows the last row of the one before it by the table's own order (a keyset, never an
offset), so a page costs what it holds, wherever it is in the table."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import Any

from mendari.core.db import Session


def pages(
    db: Session, select: str, order: Sequence[str], size: int, *, hidden: Sequence[str] = ()
) -> Iterator[list[dict[str, Any]]]:
    """The rows of `select` (a `SELECT ... FROM table` with no clause after it) in the order of
    `order`, columns it selects that name a row and are never NULL, `size` rows at a time.
    `hidden`: those of them taken out of each row again, selected for the order alone.

    A page is emptied before the next is read: whoever takes one keeps what it needs of it, in
    a function of its own, so that no name it leaves behind holds a row while the next page is
    read. No lower bound stands in for the first page's: a key that sorts before every value
    the product writes is read too."""
    names, marks = ", ".join(order), ", ".join("?" for _ in order)
    bound = ""
    after: tuple[Any, ...] = ()
    while True:
        page = db.all(f"{select}{bound} ORDER BY {names} LIMIT {size}", after)
        last = len(page) < size
        if page:
            after = tuple(page[-1][name] for name in order)
            _take_out(page, hidden)
            yield page
            page.clear()
        if last:
            return
        bound = f" WHERE ({names}) > ({marks})"


def _take_out(page: list[dict[str, Any]], hidden: Sequence[str]) -> None:
    for row in page:
        for name in hidden:
            del row[name]

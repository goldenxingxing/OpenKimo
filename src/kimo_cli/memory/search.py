"""Retrieval over stored memory.

Re-exported from :mod:`carryover.search`. The implementation lives in the Carryover
package — a workspace member under ``packages/carryover`` — because none of it is
specific to this application, and it was kept in step here only by copying.
That copying had already cost something: a hand-carried ``fold_text`` lost two
of its three normalisation axes and nothing noticed until a test was written.

Kept as a module rather than importing ``carryover`` at each call site, so that
:mod:`kimo_cli.memory` stays the one seam between this application and whatever
provides its memory. Changing the provider is an edit in this package.
"""

from __future__ import annotations

from collections.abc import Sequence

from carryover.entry import MemoryEntry
from carryover.search import (
    FTS_MIN_QUERY_LEN as FTS_MIN_QUERY_LEN,
)
from carryover.search import (
    MemorySearchIndex as MemorySearchIndex,
)
from carryover.search import (
    SearchHit as SearchHit,
)
from carryover.search import (
    _needles as _carryover_needles,
)
from carryover.search import (
    _scan as _carryover_scan,
)


def scan_entries(query: str, entries: Sequence[MemoryEntry], *, limit: int = 8) -> list[SearchHit]:
    """In-memory substring scan over *entries*, without touching the on-disk index.

    For scopes that must not be persisted (session memory): the FTS index is a
    cache of ``persistent.jsonl``, so anything handed to it would be written
    into that database and could resurface for another session.
    """
    query = (query or "").strip()
    if not query or not entries:
        return []
    return _carryover_scan(_carryover_needles(query) or [query], entries, limit=limit)


# ``scan_entries`` is a kimo-cli addition (no upstream counterpart), so it is
# deliberately left out of ``__all__``: the re-export list only names the
# symbols forwarded from :mod:`carryover.search`.
__all__ = [
    "FTS_MIN_QUERY_LEN",
    "MemorySearchIndex",
    "SearchHit",
]

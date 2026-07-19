"""Source adapters for the waiting-on open-loops ledger.

An adapter observes one channel (email, agent threads, iMessage, ...), normalizes
what it sees into channel-agnostic ``LineObservation`` records, and owns the
judgment for its own channel. Adapters never touch the database: the ledger core
ingests the observations they emit. Adapters are independently runnable and are
expected to fail soft.

See ``adapters/base.py`` for the frozen contract and
``docs/open-loops-ledger-design.md`` for the design.
"""

from .base import Adapter, LineEventObs, LineObservation

__all__ = ["Adapter", "LineEventObs", "LineObservation"]

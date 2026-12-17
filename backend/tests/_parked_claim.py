"""The continuation coordinator's parked-call claim, for fake runtimes.

A pass on takes the call's claim and checks the round gate under it (plan
4.4). Fake runtimes without a ledger use this: the claim always succeeds,
and the claimed call agrees with the Run's entry, so the gate holds.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from execution.orchestrator.run_state import client_question_call_entry


class ParkedClaim:
    def __init__(self, run_store: Any = None, *, outcome: str | None = None):
        self.run_store = run_store
        self.outcome = outcome
        self.claims: list[tuple[str, str]] = []
        self.released: list[Any] = []

    async def claim_parked(self, call_record_id: str, interaction_id: str):
        self.claims.append((call_record_id, interaction_id))
        if self.outcome is not None:
            return self.outcome
        fingerprint = None
        if self.run_store is not None:
            for run in getattr(self.run_store, "runs", {}).values():
                entry = client_question_call_entry(run, call_record_id)
                if entry is not None:
                    fingerprint = entry.interaction_fingerprint
        return SimpleNamespace(
            call_record_id=call_record_id,
            interaction_fingerprint=fingerprint,
            client_replies=[],
            state_version=1,
        )

    async def release_claim(self, call: Any) -> None:
        self.released.append(call)

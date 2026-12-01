"""Pure-function reconciliation logic.

Lives in its own module so it can be exhaustively unit-tested without
touching the network. The CLI / orchestrator imports `plan` and drives
the HTTP calls based on its output.
"""

from __future__ import annotations

from dataclasses import dataclass

from optimum_keysync.api_client import ValidatorAssignment, ValidatorKeyRegistration
from optimum_keysync.desired_state import DesiredSet


@dataclass(frozen=True)
class ReconcilePlan:
    """The set of mutations needed to bring the registry in line with desired."""

    to_register: tuple[ValidatorKeyRegistration, ...]
    to_assign: tuple[tuple[int, str], ...]
    to_unassign: tuple[tuple[int, str], ...]

    @property
    def is_noop(self) -> bool:
        return not self.to_assign and not self.to_unassign

    @property
    def add_count(self) -> int:
        return len(self.to_assign)

    @property
    def remove_count(self) -> int:
        return len(self.to_unassign)


def plan(
    desired: DesiredSet,
    current: list[ValidatorAssignment],
) -> ReconcilePlan:
    """Compute the delta needed to converge current → desired.

    Pure function — no I/O. Both sides are keyed on
    (validator_index, chain_id), which matches the PK of
    `operator_validator_indices` server-side. Set operations are stable
    against re-ordering of either input.
    """
    desired_keys = desired.assignment_keys()
    # Only active assignments count as "currently present". An inactive row
    # (active=False) for a desired validator must fall into add_keys so it
    # gets re-registered and re-assigned rather than masked as already-current;
    # inactive rows we don't want need no unassign call.
    active = [a for a in current if a.active]
    current_keys = {(a.validator_index, a.chain_id) for a in active}
    # The chain id exactly as the Console stored it, keyed by the canonical
    # (validator, chain) pair. Falls back to the canonical form for rows
    # built without a raw value (e.g. older callers).
    raw_by_key = {
        (a.validator_index, a.chain_id): (a.raw_chain_id or a.chain_id)
        for a in active
    }

    # A row stored under a non-canonical chain id (e.g. "1" from an older
    # run) must be REPLACED even when its canonical key is still desired:
    # unassign under the stored id, then assign under the canonical one.
    # Otherwise the stale row is never cleaned up (PR #27 review).
    replace_keys = {
        key
        for key, raw in raw_by_key.items()
        if raw != key[1] and key in desired_keys
    }

    add_keys = (desired_keys - current_keys) | replace_keys
    remove_keys = (current_keys - desired_keys) | replace_keys

    # to_register MUST mirror the to_assign set: every assignment requires
    # an eth_validator_keys row to exist first. The server is idempotent on
    # the register call (ON CONFLICT DO NOTHING) so passing already-
    # registered rows is harmless and saves us from holding an extra
    # "registered already" set.
    desired_by_key = {(e.validator_index, e.chain_id): e for e in desired}
    to_register = tuple(
        ValidatorKeyRegistration(
            validator_index=desired_by_key[k].validator_index,
            chain_id=desired_by_key[k].chain_id,
            validator_key=desired_by_key[k].validator_key,
        )
        for k in sorted(add_keys)
    )
    to_assign = tuple(sorted(add_keys))
    # Unassign under the chain id the Console stored — a DELETE for the
    # canonical id would not match a row stored as "1" (PR #27 review).
    # For canonical rows raw == canonical, so behaviour is unchanged.
    to_unassign = tuple(
        sorted((idx, raw_by_key[(idx, cid)]) for (idx, cid) in remove_keys)
    )

    return ReconcilePlan(
        to_register=to_register,
        to_assign=to_assign,
        to_unassign=to_unassign,
    )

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

    Stored rows are grouped by their canonical key, but every distinct
    stored row is kept by its raw chain id: the Console can hold two
    rows for one validator (e.g. "1" and "0x1" — exactly the duplication
    the #25 bug created), and collapsing them into one canonical key
    would leave a stale row behind. Each stale row is unassigned under
    its own stored id, and the plan is deterministic in the rows'
    order.
    """
    desired_keys = desired.assignment_keys()
    # Only active assignments count as "currently present". An inactive row
    # (active=False) for a desired validator must fall into add_keys so it
    # gets re-registered and re-assigned rather than masked as already-current;
    # inactive rows we don't want need no unassign call.
    active = [a for a in current if a.active]
    # Every distinct stored row, grouped by canonical key. The value is the
    # set of chain ids exactly as the Console stored them — a validator can
    # hold both "1" and "0x1" at once, so rows are never collapsed into one
    # canonical key (CodeRabbit Behavior Safety on PR #27). Falls back to the
    # canonical form for rows built without a raw value (older callers).
    raw_by_key: dict[tuple[int, str], set[str]] = {}
    for a in active:
        raw_by_key.setdefault((a.validator_index, a.chain_id), set()).add(
            a.raw_chain_id or a.chain_id
        )
    # Keys with a row stored under the canonical id need no assign — the
    # canonical row is already there. Keys whose only stored rows are
    # stale ("1") must be (re)assigned under the canonical id once the
    # stale rows are unassigned below.
    canonical_present = {
        key for key, raws in raw_by_key.items() if key[1] in raws
    }
    add_keys = desired_keys - canonical_present

    # Unassign every stored row for a key that is no longer desired, and
    # every stale stored row for a key that is still desired. The canonical
    # row for a still-desired key stays untouched — no churn, no re-assign.
    # Each unassign carries the row's own stored id: a DELETE for the
    # canonical id would not match a row stored as "1" (PR #27 review).
    to_unassign_set: set[tuple[int, str]] = set()
    for key, raws in raw_by_key.items():
        if key not in desired_keys:
            to_unassign_set.update((key[0], raw) for raw in raws)
        else:
            to_unassign_set.update(
                (key[0], raw) for raw in raws if raw != key[1]
            )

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
    # Sorted so the plan is deterministic regardless of the order the
    # Console listed the rows in.
    to_unassign = tuple(sorted(to_unassign_set))

    return ReconcilePlan(
        to_register=to_register,
        to_assign=to_assign,
        to_unassign=to_unassign,
    )

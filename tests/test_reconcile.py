"""Pure-function reconciliation tests.

Each case constructs a desired set and a current list and asserts the
plan's add/remove sets directly. No network, no fixtures beyond the
two helpers below.
"""

from __future__ import annotations

from optimum_keysync.api_client import ValidatorAssignment
from optimum_keysync.desired_state import DesiredSet, DesiredValidator
from optimum_keysync.reconcile import plan


def _desired(*pairs: tuple[int, str]) -> DesiredSet:
    return DesiredSet(
        DesiredValidator(
            validator_index=idx,
            chain_id=cid,
            validator_key=f"0x{'a'*94}{idx:02d}",
        )
        for idx, cid in pairs
    )


def _current(*pairs: tuple[int, str]) -> list[ValidatorAssignment]:
    return [
        ValidatorAssignment(validator_index=idx, chain_id=cid, active=True)
        for idx, cid in pairs
    ]


def _current_raw(*triples: tuple[int, str, str]) -> list[ValidatorAssignment]:
    """Current rows carrying the chain id exactly as the Console stored it:
    (validator_index, canonical chain_id, raw stored chain_id)."""
    return [
        ValidatorAssignment(
            validator_index=idx, chain_id=cid, raw_chain_id=raw, active=True
        )
        for idx, cid, raw in triples
    ]


def test_empty_both_yields_noop_plan() -> None:
    p = plan(_desired(), _current())
    assert p.is_noop
    assert p.to_assign == ()
    assert p.to_unassign == ()
    assert p.to_register == ()


def test_all_new_yields_register_and_assign() -> None:
    p = plan(_desired((1, "0x1"), (2, "0x1")), _current())
    assert p.to_assign == ((1, "0x1"), (2, "0x1"))
    assert p.to_unassign == ()
    assert len(p.to_register) == 2
    assert {r.validator_index for r in p.to_register} == {1, 2}


def test_full_overlap_is_noop_and_does_not_re_register() -> None:
    p = plan(_desired((1, "0x1")), _current((1, "0x1")))
    assert p.is_noop
    assert p.to_register == ()


def test_partial_overlap_only_diffs() -> None:
    p = plan(
        _desired((1, "0x1"), (2, "0x1"), (3, "0x1")),
        _current((1, "0x1"), (4, "0x1")),
    )
    assert p.to_assign == ((2, "0x1"), (3, "0x1"))
    assert p.to_unassign == ((4, "0x1"),)
    # Only the to-assign tuples get a registration row.
    assert {r.validator_index for r in p.to_register} == {2, 3}


def test_all_gone_yields_only_unassigns() -> None:
    p = plan(_desired(), _current((1, "0x1"), (2, "0x1")))
    assert p.to_assign == ()
    assert p.to_unassign == ((1, "0x1"), (2, "0x1"))
    assert p.to_register == ()


def test_different_chain_ids_treated_as_distinct() -> None:
    p = plan(
        _desired((1, "0x1"), (1, "0x4268")),
        _current((1, "0x1")),
    )
    assert p.to_assign == ((1, "0x4268"),)
    assert p.to_unassign == ()


def test_plan_is_stable_against_input_ordering() -> None:
    p1 = plan(
        _desired((3, "0x1"), (1, "0x1"), (2, "0x1")),
        _current((4, "0x1"), (1, "0x1")),
    )
    p2 = plan(
        _desired((1, "0x1"), (2, "0x1"), (3, "0x1")),
        _current((1, "0x1"), (4, "0x1")),
    )
    assert p1 == p2


def test_inactive_current_assignment_is_reassigned() -> None:
    # A desired validator the API reports as active=False must be
    # re-registered + re-assigned, not masked as already-present.
    current = [ValidatorAssignment(validator_index=1, chain_id="0x1", active=False)]
    p = plan(_desired((1, "0x1")), current)
    assert p.to_assign == ((1, "0x1"),)
    assert {r.validator_index for r in p.to_register} == {1}
    assert p.to_unassign == ()


def test_inactive_undesired_assignment_needs_no_unassign() -> None:
    # An inactive row we don't want is already inactive; no unassign call.
    current = [ValidatorAssignment(validator_index=9, chain_id="0x1", active=False)]
    p = plan(_desired(), current)
    assert p.is_noop
    assert p.to_unassign == ()


def test_noncanonical_stored_row_still_desired_is_replaced() -> None:
    # PR #27 review: a row an older run stored as "1" for validator 7,
    # still desired as "0x1", must be replaced — unassign the stored "1",
    # then assign (and re-register) the canonical "0x1". Before the fix
    # the plan was empty and the stale row stayed forever.
    p = plan(_desired((7, "0x1")), _current_raw((7, "0x1", "1")))
    assert p.to_assign == ((7, "0x1"),)
    assert p.to_unassign == ((7, "1"),)
    assert {r.validator_index for r in p.to_register} == {7}


def test_noncanonical_stored_row_no_longer_desired_unassigns_with_raw() -> None:
    # The row is gone from desired: the DELETE must carry the stored "1",
    # not the canonical "0x1" — the Console would not match "0x1" against
    # the stored row.
    p = plan(_desired(), _current_raw((7, "0x1", "1")))
    assert p.to_assign == ()
    assert p.to_unassign == ((7, "1"),)
    assert p.to_register == ()


def test_canonical_row_with_raw_still_desired_is_noop() -> None:
    # A row stored canonically behaves exactly as before: still desired
    # means no work at all.
    p = plan(_desired((7, "0x1")), _current_raw((7, "0x1", "0x1")))
    assert p.is_noop
    assert p.to_assign == ()
    assert p.to_unassign == ()


def test_canonical_row_no_longer_desired_unassigns_canonical() -> None:
    # And a canonical row that is gone unassigns under "0x1" as before.
    p = plan(_desired(), _current_raw((7, "0x1", "0x1")))
    assert p.to_assign == ()
    assert p.to_unassign == ((7, "0x1"),)


def test_duplicate_stored_rows_still_desired_unassigns_only_stale() -> None:
    # CodeRabbit Behavior Safety on PR #27: the Console can hold BOTH a
    # "1" row and a "0x1" row for one validator — the #25 bug wrote the
    # decimal row, and a later run may have added the canonical one
    # alongside it instead of replacing it. When the canonical key is
    # still desired, the stale "1" row must be unassigned under "1"
    # while the canonical row stays untouched: no assign, no re-register.
    # The old code collapsed both rows into one canonical key, so only
    # one raw id (whichever the dict kept last) landed in to_unassign
    # and the other stale row survived. Both row orders must give the
    # same plan.
    for rows in (
        ((7, "0x1", "1"), (7, "0x1", "0x1")),
        ((7, "0x1", "0x1"), (7, "0x1", "1")),
    ):
        p = plan(_desired((7, "0x1")), _current_raw(*rows))
        assert p.to_assign == ()
        assert p.to_unassign == ((7, "1"),)
        assert p.to_register == ()


def test_duplicate_stored_rows_no_longer_desired_unassigns_both() -> None:
    # Same duplication, validator gone from desired: BOTH stored rows
    # must be unassigned, each under its own stored id, deterministically
    # regardless of the order the Console listed them in.
    for rows in (
        ((7, "0x1", "1"), (7, "0x1", "0x1")),
        ((7, "0x1", "0x1"), (7, "0x1", "1")),
    ):
        p = plan(_desired(), _current_raw(*rows))
        assert p.to_assign == ()
        # Sorted by (index, chain id): "0x1" < "1" lexicographically.
        assert p.to_unassign == ((7, "0x1"), (7, "1"))
        assert p.to_register == ()

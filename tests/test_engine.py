from datetime import timedelta

from tally.domain import BreakKind, Channel, Direction, Leg, Rule
from tally.matching.config import MatchConfig
from tally.matching.engine import reconcile
from tests.factories import MON, bank, ledger, psp

LATER = MON + timedelta(days=30)
CFG = MatchConfig(as_of=LATER)


def kinds(result):
    return sorted(b.kind.value for b in result.breaks)


def test_order_payment_and_settlement_reconcile_three_ways():
    items = [
        ledger("o1", 10000, MON, "order_1"),
        ledger("o2", 20000, MON, "order_2"),
        psp("p1", 10000, MON, "ORDER-1", "SETL123456", fee=236),
        psp("p2", 20000, MON, "order_2", "SETL123456", fee=472),
        bank("b1", 30000 - 708, MON + timedelta(days=1), narration="NEFT CR PAYGATE SETL123456"),
    ]
    result = reconcile(items, CFG)
    rules = sorted((m.leg.value, m.rule.value) for m in result.matches)
    assert rules == [("ledger_psp", "exact_reference")] * 2 + [("psp_bank", "settlement_batch")]
    assert result.breaks == ()


def test_same_reference_different_amount_is_one_mismatch_break_not_two_orphans():
    result = reconcile([ledger("o1", 10000, MON, "order_1"), psp("p1", 12000, MON, "order_1", None)], CFG)
    assert result.matches == ()
    [brk] = result.breaks
    assert (brk.kind, set(brk.items), brk.amount) == (BreakKind.AMOUNT_MISMATCH, {"ledger:o1", "psp:p1"}, 2000)


def test_second_booking_of_a_reference_is_a_duplicate():
    items = [
        ledger("o1", 10000, MON, "order_1"),
        ledger("o1b", 10000, MON, "order_1"),
        psp("p1", 10000, MON, "order_1", None),
    ]
    result = reconcile(items, CFG)
    assert len(result.matches) == 1
    assert kinds(result) == ["duplicate"]


def test_unmatched_items_are_pending_inside_the_window_and_breaks_after_it():
    items = [ledger("o1", 10000, MON, "order_1")]
    fresh = reconcile(items, MatchConfig(as_of=MON + timedelta(days=1)))
    assert (fresh.breaks, fresh.pending) == ((), ("ledger:o1",))
    assert kinds(reconcile(items, CFG)) == ["missing_in_psp"]


def test_batch_without_bank_credit_is_unsettled_once_overdue():
    result = reconcile([psp("p1", 10000, MON, None, "SETL999999")], CFG)
    assert kinds(result) == ["unknown_psp_payment", "unsettled_batch"]


def test_settlement_credit_with_wrong_net_is_a_mismatch():
    items = [
        psp("p1", 10000, MON, None, "SETL123456", fee=236),
        bank("b1", 9000, MON + timedelta(days=1), "SETL123456"),
    ]
    result = reconcile(items, CFG)
    assert "amount_mismatch" in kinds(result)


def test_fee_above_contracted_mdr_is_flagged_but_still_matches():
    items = [ledger("o1", 100000, MON, "order_1"), psp("p1", 100000, MON, "order_1", None, fee=5000)]
    result = reconcile(items, CFG)
    assert len(result.matches) == 1
    fee = next(b for b in result.breaks if b.kind is BreakKind.FEE_OVERCHARGE)
    assert fee.amount == 5000 - (2360 + 100)


def payout(id, amount, d, narration, ref=None):
    return ledger(id, amount, d, ref, Direction.DEBIT, Channel.BANK, narration)


def debit(id, amount, d, narration):
    return bank(id, amount, d, None, Direction.DEBIT, narration)


def test_fuzzy_matches_payout_without_reference_by_amount_date_and_narration():
    items = [
        payout("x", 250000, MON, "Payout Sharma Logistics INV4411"),
        debit("y", 250000, MON + timedelta(days=1), "NEFT DR SHARMA LOGISTICS INV4411"),
    ]
    [match] = reconcile(items, CFG).matches
    assert (match.rule, match.left, match.right) == (Rule.FUZZY, ("ledger:x",), ("bank:y",))
    assert match.explanation["business_days"] == 1


def greedy_trap():
    wed, tue, fri = MON + timedelta(days=2), MON + timedelta(days=1), MON + timedelta(days=4)
    return [
        payout("l1", 500000, wed, "Payout Sharma Logistics"),
        payout("l2", 500000, MON, "Payout Sharma Logistics"),
        debit("b1", 500000, tue, "NEFT DR SHARMA LOGISTICS"),
        debit("b2", 500000, fri, "NEFT DR SHARMA LOGISTCS"),  # 4 business days after l2: l2's only option is b1
    ]


def test_greedy_strands_an_item_that_optimal_assignment_matches():
    greedy = reconcile(greedy_trap(), MatchConfig(as_of=LATER, assignment="greedy"))
    optimal = reconcile(greedy_trap(), CFG)
    assert len(greedy.matches) == 1
    assert sorted((m.left, m.right) for m in optimal.matches) == [
        (("ledger:l1",), ("bank:b2",)),
        (("ledger:l2",), ("bank:b1",)),
    ]


def test_indistinguishable_pairs_go_to_review_instead_of_being_guessed():
    items = [
        payout("l1", 1000000, MON, "Rent"),
        payout("l2", 1000000, MON, "Rent"),
        debit("b1", 1000000, MON, "BULK NEFT FILE 0709"),
        debit("b2", 1000000, MON, "BULK NEFT FILE 0709"),
    ]
    result = reconcile(items, CFG)
    assert result.matches == ()
    [review] = result.breaks
    assert review.kind is BreakKind.NEEDS_REVIEW
    assert set(review.items) == {"ledger:l1", "ledger:l2", "bank:b1", "bank:b2"}
    assert len(review.detail["suggested"]) == 2


def test_items_already_matched_on_a_leg_are_not_rematched():
    items = [
        ledger("o1", 10000, MON, "order_1"),
        psp("p1", 10000, MON, "order_1", "SETL123456"),
        bank("b1", 10000, MON + timedelta(days=1), "SETL123456"),
    ]
    done = {"ledger:o1": frozenset({Leg.LEDGER_PSP}), "psp:p1": frozenset({Leg.LEDGER_PSP})}
    result = reconcile(items, CFG, done)
    assert [(m.leg, m.left) for m in result.matches] == [(Leg.PSP_BANK, ("psp:p1",))]
    assert result.breaks == ()


def test_currency_and_direction_never_cross():
    items = [payout("l1", 1000, MON, "Acme", "R1"), bank("b1", 1000, MON, "R1", Direction.CREDIT)]
    assert reconcile(items, CFG).matches == ()

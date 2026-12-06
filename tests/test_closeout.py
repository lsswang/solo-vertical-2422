"""闭幕缺段清账契约测试：三分类、未平凭件、独立结平、防重复记账与截止台。"""
from __future__ import annotations

import copy
import unittest
from decimal import Decimal

from sim_audit.closeout import scenarios as cs
from sim_audit.closeout.clearing import (
    DoubleCloseError,
    SyntheticAccount,
    evaluate_quotes,
)
from sim_audit.closeout.desk import ClearingDesk, DeadlineMissedError, VoucherRejectedError
from sim_audit.closeout.referee import RefereeDesk
from sim_audit.signing import Seal, verify_envelope
from sim_audit.settlement import dec, settle_match

REFEREE_SEAL = Seal("referee-test", b"referee-seal-32-bytes-0123456789ab")
CLEARING_SEAL = Seal("clearing-test", b"clearing-seal-32-bytes-0123456789ab")
DEADLINE = cs.CLOSEOUT_DEADLINE


def registrations_with_idle():
    return cs.final_registrations() + [
        {"fixture_id": "F_IDLE", "match_id": "M_IDLE", "pair": ["idle", "alpha"],
         "required_segments": ["u1"], "registered_at": "2026-12-06T08:00:00Z"},
    ]


def desk_pair():
    specs = {"M_FINAL": cs.match_final_missing_segment(),
             "M_TIED": cs.match_tied_complete()}
    referee = RefereeDesk(season_id=cs.SEASON_ID, roster=cs.final_roster(),
                          registrations=registrations_with_idle(), seal=REFEREE_SEAL,
                          quotes=cs.quote_offers(), deadline=DEADLINE)
    referee.ingest(specs["M_FINAL"])
    referee.ingest(specs["M_TIED"])
    clearing = ClearingDesk(season_id=cs.SEASON_ID, seal=REFEREE_SEAL,
                            quotes=cs.quote_offers(), specs_by_match=specs,
                            deadline=DEADLINE)
    return specs, referee, clearing


class TestRefereeClassification(unittest.TestCase):
    def test_tie_missing_unplayed_are_distinguished(self):
        _specs, referee, _ = desk_pair()
        status = {fid: row["status"]
                  for fid, row in referee.fixture_classification().items()}
        self.assertEqual(status, {"F_FINAL": "MISSING_DOCUMENT",
                                  "F_TIED": "SETTLED_TIE", "F_IDLE": "PENDING"})

    def test_missing_match_keeps_position_open_without_terminal_price(self):
        r = settle_match(cs.match_final_missing_segment())
        self.assertEqual(r["verdict"], "MISSING_DOCUMENT")
        self.assertIsNone(r["end_price"])
        alpha = r["match_settlement"]["alpha"]
        self.assertEqual(alpha["final_qty"], "1000")  # 引擎未擅自结清
        self.assertIsNone(alpha["terminal_close_event"])

    def test_tie_match_is_flat_and_refuses_pending_voucher(self):
        _specs, referee, _ = desk_pair()
        tied = referee.settlements["M_TIED"]
        self.assertEqual(tied["verdict"], "TIE")
        for team in ("gamma", "delta"):
            self.assertEqual(tied["match_settlement"][team]["final_qty"], "0")
        with self.assertRaises(ValueError):
            referee.issue_pending_voucher(match_id="M_TIED", team="gamma",
                                          adopted_quote_id=None, issued_at=DEADLINE)

    def test_open_position_findings_and_segment_sources(self):
        _specs, referee, _ = desk_pair()
        findings = {f["team"]: f for f in referee.review_open_positions("M_FINAL")}
        self.assertTrue(findings["alpha"]["is_open"])
        self.assertEqual(findings["alpha"]["open_qty"], "1000")
        self.assertEqual(findings["alpha"]["avg_cost"], "10")
        self.assertEqual(Decimal(findings["alpha"]["booked_fees"]), Decimal("11"))
        sources = {s["segment"]: s["state"]
                   for s in referee.segment_sources("M_FINAL")}
        self.assertEqual(sources, {"s1": "SETTLED", "s2": "SETTLED",
                                   "s3": "PENDING_CORRECTION"})


class TestQuoteEligibility(unittest.TestCase):
    def test_both_quotes_eligible_but_only_adopted_enters_net(self):
        decisions = evaluate_quotes(cs.quote_offers(), open_qty=Decimal("1000"),
                                    adopted_quote_id="Q-ARCHIVED-9")
        by_id = {d.quote_id: d for d in decisions}
        self.assertTrue(by_id["Q-ARCHIVED-9"].usable_for_net)
        self.assertTrue(by_id["Q-SYNTH-11"].eligible)
        self.assertFalse(by_id["Q-SYNTH-11"].usable_for_net)

    def test_unequal_size_quote_is_ineligible(self):
        quotes = cs.quote_offers()
        quotes["Q-SYNTH-11"]["size"] = "999"
        decisions = evaluate_quotes(quotes, open_qty=Decimal("1000"),
                                    adopted_quote_id="Q-SYNTH-11")
        synth = next(d for d in decisions if d.quote_id == "Q-SYNTH-11")
        self.assertFalse(synth.eligible)
        self.assertFalse(synth.usable_for_net)

    def test_adopting_ineligible_quote_rejected(self):
        _specs, referee, _ = desk_pair()
        quotes = cs.quote_offers()
        referee.quotes = copy.deepcopy(quotes)
        referee.quotes["Q-SYNTH-11"]["tradable_now"] = False
        with self.assertRaises(ValueError):
            referee.issue_pending_voucher(match_id="M_FINAL", team="alpha",
                                          adopted_quote_id="Q-SYNTH-11",
                                          issued_at=DEADLINE)


class TestClearingDeskCloseout(unittest.TestCase):
    def test_archived_route_books_minus_1011_and_flattens(self):
        _specs, referee, clearing = desk_pair()
        voucher = referee.issue_pending_voucher(
            match_id="M_FINAL", team="alpha", adopted_quote_id="Q-ARCHIVED-9",
            issued_at="2026-12-06T17:00:00Z")
        record = clearing.close_from_voucher(voucher, at="2026-12-06T17:30:00Z")
        self.assertEqual(record.final_pnl["final_qty"], "0")
        self.assertEqual(Decimal(record.final_pnl["net_pnl_after_fees"]),
                         Decimal("-1011"))
        self.assertEqual(Decimal(record.booked_fee_total), Decimal("11"))
        self.assertEqual(Decimal(record.receipt["fee"]), 0)
        self.assertEqual(record.used_fill_ids,
                         ["FILL-CLOSE-M_FINAL-alpha-Q-ARCHIVED-9"])

    def test_synthetic_route_would_book_plus_989(self):
        # 平行测试台独立演算：11 等量试结的假设性损益。
        specs = {"M_FINAL": cs.match_final_missing_segment()}
        account = SyntheticAccount.from_fills(
            account_id="trial", team="alpha", instrument=cs.INSTRUMENT,
            fills=specs["M_FINAL"]["fills"], fee_rate=cs.FEE_RATE)
        account.apply_close(price="11", quote_id="Q-SYNTH-11",
                            fill_id="trial-1", evidence="synthetic",
                            label="trial")
        self.assertEqual(Decimal(account.final_pnl()["net_pnl_after_fees"]),
                         Decimal("989"))

    def test_independent_rebuild_mismatch_rejects_voucher(self):
        _specs, referee, clearing = desk_pair()
        voucher = referee.issue_pending_voucher(
            match_id="M_FINAL", team="alpha", adopted_quote_id="Q-ARCHIVED-9",
            issued_at="2026-12-06T17:00:00Z")
        # 清账岗持有的真实成交规格若与凭件时代不同（费用表被改），必须拒绝。
        altered = copy.deepcopy(clearing.specs_by_match)
        altered["M_FINAL"]["fee_rate"] = "0.001"
        clearing.specs_by_match = altered
        with self.assertRaises(VoucherRejectedError):
            clearing.close_from_voucher(voucher, at="2026-12-06T17:30:00Z")

    def test_tampered_voucher_rejected(self):
        _specs, referee, clearing = desk_pair()
        voucher = referee.issue_pending_voucher(
            match_id="M_FINAL", team="alpha", adopted_quote_id="Q-ARCHIVED-9",
            issued_at="2026-12-06T17:00:00Z")
        tampered = copy.deepcopy(voucher)
        tampered["payload"]["open_position"]["qty"] = "2000"
        self.assertFalse(verify_envelope(tampered, REFEREE_SEAL)[0])
        with self.assertRaises(VoucherRejectedError):
            clearing.close_from_voucher(tampered, at="2026-12-06T17:30:00Z")

    def test_wrong_seal_rejected(self):
        _specs, referee, clearing = desk_pair()
        voucher = referee.issue_pending_voucher(
            match_id="M_FINAL", team="alpha", adopted_quote_id="Q-ARCHIVED-9",
            issued_at="2026-12-06T17:00:00Z")
        clearing.seal = CLEARING_SEAL
        with self.assertRaises(VoucherRejectedError):
            clearing.close_from_voucher(voucher, at="2026-12-06T17:30:00Z")


class TestNoDoubleBookingAndDeadline(unittest.TestCase):
    def test_same_voucher_twice_is_blocked(self):
        _specs, referee, clearing = desk_pair()
        voucher = referee.issue_pending_voucher(
            match_id="M_FINAL", team="alpha", adopted_quote_id="Q-ARCHIVED-9",
            issued_at="2026-12-06T17:00:00Z")
        clearing.close_from_voucher(voucher, at="2026-12-06T17:30:00Z")
        with self.assertRaises(DoubleCloseError):
            clearing.close_from_voucher(voucher, at="2026-12-06T17:40:00Z")
        self.assertEqual(len(clearing.records), 1)

    def test_second_quote_voucher_cannot_reclose_flat_account(self):
        _specs, referee, clearing = desk_pair()
        v9 = referee.issue_pending_voucher(
            match_id="M_FINAL", team="alpha", adopted_quote_id="Q-ARCHIVED-9",
            issued_at="2026-12-06T17:00:00Z")
        v11 = referee.issue_pending_voucher(
            match_id="M_FINAL", team="alpha", adopted_quote_id="Q-SYNTH-11",
            issued_at="2026-12-06T17:05:00Z")
        clearing.close_from_voucher(v9, at="2026-12-06T17:30:00Z")
        with self.assertRaises(DoubleCloseError):
            clearing.close_from_voucher(v11, at="2026-12-06T17:45:00Z")
        # 净额保持 -1011，11 没有进账。
        view = clearing.account_view("ACC-M_FINAL-alpha")
        self.assertEqual(Decimal(view["final_pnl"]["net_pnl_after_fees"]),
                         Decimal("-1011"))

    def test_late_close_rejected_by_test_bench(self):
        _specs, referee, clearing = desk_pair()
        voucher = referee.issue_pending_voucher(
            match_id="M_FINAL", team="alpha", adopted_quote_id="Q-ARCHIVED-9",
            issued_at="2026-12-06T17:55:00Z")
        with self.assertRaises(DeadlineMissedError):
            clearing.close_from_voucher(voucher, at="2026-12-06T18:30:00Z")
        self.assertEqual(clearing.records, [])

    def test_fill_id_is_unique_even_across_vouchers(self):
        _specs, referee, clearing = desk_pair()
        v9 = referee.issue_pending_voucher(
            match_id="M_FINAL", team="alpha", adopted_quote_id="Q-ARCHIVED-9",
            issued_at="2026-12-06T17:00:00Z")
        clearing.close_from_voucher(v9, at="2026-12-06T17:30:00Z")
        # 同一成交号不能再被任何账户使用。
        self.assertIn("FILL-CLOSE-M_FINAL-alpha-Q-ARCHIVED-9",
                      clearing._fill_index)


class TestSettlementBackwardCompatibility(unittest.TestCase):
    def test_existing_terminal_price_behavior_unchanged(self):
        from sim_audit.settlement import settle_match as sm

        spec = {
            "match_id": "M1", "fixture_id": "F1", "season_id": "T",
            "pair": ["A", "B"], "fee_rate": "0", "end_price": "120",
            "required_segments": ["s1"],
            "segments": {"s1": {"end_price": "101"}},
            "fills": [
                {"seq": 1, "segment": "s1", "team": "A", "side": "BUY",
                 "qty": "100", "price": "100"},
                {"seq": 2, "segment": "s1", "team": "B", "side": "BUY",
                 "qty": "100", "price": "100"},
            ],
        }
        r = sm(spec)
        self.assertEqual(r["match_settlement"]["A"]["terminal_close_event"]["price"], "120")
        self.assertEqual(Decimal(r["match_settlement"]["A"]["net_pnl_after_fees"]),
                         Decimal("2000"))


if __name__ == "__main__":
    unittest.main(verbosity=2)

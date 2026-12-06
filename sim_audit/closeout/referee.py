"""裁判台：从真实成交与费用表判定仍开哪笔，并签发未平凭件。

裁判台不碰钱、不替清账岗选成交价，它只做三件事：

1. 复用结算引擎把每场对赛分成三类——确实打平（TIE）、对局缺段
   （MISSING_DOCUMENT）、未开赛（PENDING，注册簿里有、成交里没有）；
2. 对缺段场，逐笔回查真实成交与费用表，指出关赛时仍开着的是哪一笔仓，并给
   已完赛分段与待更正分段各自留下来源；
3. 复核两条准用报价的准用性，把未平凭件（待平凭件）签封后交给清账岗。

真打平的场次仓位已经是平的，裁判台只会出同分回执，绝不会再发一张待平凭件。
"""
from __future__ import annotations

from typing import Any

from ..settlement import dec, settle_match
from ..signing import Seal, seal_envelope, verify_envelope
from ..vouchers import fixture_status_map, tie_slip_receipt, unplayed_team_notice
from .clearing import evaluate_quotes, pending_voucher, voucher_hash
from .scenarios import CLOSEOUT_DEADLINE

STATUS_TIE = "SETTLED_TIE"
STATUS_MISSING = "MISSING_DOCUMENT"
STATUS_PENDING = "PENDING"
STATUS_WIN = "SETTLED_WIN"


class RefereeDesk:
    def __init__(
        self,
        *,
        season_id: str,
        roster: list[dict[str, str]],
        registrations: list[dict[str, Any]],
        seal: Seal,
        quotes: dict[str, dict[str, Any]],
        deadline: str = CLOSEOUT_DEADLINE,
    ):
        self.season_id = season_id
        self.roster = roster
        self.registrations = registrations
        self.seal = seal
        self.quotes = quotes
        self.deadline = deadline
        self.settlements: dict[str, dict[str, Any]] = {}
        self.specs: dict[str, dict[str, Any]] = {}
        self._voucher_seq = 0

    # ------------------------------------------------------------- intake
    def ingest(self, spec: dict[str, Any]) -> dict[str, Any]:
        settlement = settle_match(spec)
        self.settlements[spec["match_id"]] = settlement
        self.specs[spec["match_id"]] = spec
        return settlement

    def fixture_classification(self) -> dict[str, dict[str, Any]]:
        """区分确实打平、对局缺段与未开赛（外加正常胜负场）。"""
        by_fixture = {s["fixture_id"]: s for s in self.settlements.values()}
        status = fixture_status_map(self.registrations, by_fixture)
        result: dict[str, dict[str, Any]] = {}
        for reg in self.registrations:
            fid = reg["fixture_id"]
            st = status[fid]
            entry: dict[str, Any] = {
                "fixture_id": fid,
                "match_id": reg["match_id"],
                "pair": reg["pair"],
                "status": st,
            }
            settlement = by_fixture.get(fid)
            if st == STATUS_TIE:
                entry["basis"] = "全部指定共同片段均已结算且胜段数相同；关赛无未平仓，不再平仓"
                entry["segment_tally"] = settlement["segment_tally"]
            elif st == STATUS_MISSING:
                entry["basis"] = "指定片段缺失，对赛不能产生结论；需另查真实成交确认未平仓"
                entry["missing_segments"] = settlement["missing_segments"]
            elif st == STATUS_PENDING:
                entry["basis"] = "注册簿有此场但未收到任何成交：未开赛，无仓位可平、无凭件可发"
            else:
                entry["basis"] = "已有胜负结论的正常结算场"
                entry["segment_tally"] = settlement["segment_tally"]
            result[fid] = entry
        return result

    def unplayed_teams(self) -> list[str]:
        registered = {t for reg in self.registrations for t in reg["pair"]}
        return [t["team_id"] for t in self.roster if t["team_id"] not in registered]

    # -------------------------------------------------- open-position review
    def review_open_positions(self, match_id: str) -> list[dict[str, Any]]:
        """从真实成交与费用表逐队找出关赛仍开着的仓位，并附逐笔来源。"""
        spec = self.specs[match_id]
        settlement = self.settlements[match_id]
        findings: list[dict[str, Any]] = []
        for team in spec["pair"]:
            ms = settlement["match_settlement"][team]
            team_fills = [f for f in spec["fills"] if f["team"] == team]
            fill_sources = [
                {
                    "seq": f["seq"],
                    "segment": f["segment"],
                    "side": f["side"],
                    "qty": f["qty"],
                    "price": f["price"],
                    "source": "真实成交规格（费用表按费率逐笔算）",
                }
                for f in sorted(team_fills, key=lambda x: int(x["seq"]))
            ]
            findings.append({
                "team": team,
                "open_qty": ms["open_qty_before_terminal_close"],
                "avg_cost": ms["open_avg_cost"],
                "booked_fees": ms["paper_fees"],
                "fill_count": ms["fill_count"],
                "fill_sources": fill_sources,
                "is_open": ms["open_qty_before_terminal_close"] != "0",
            })
        return findings

    def segment_sources(self, match_id: str) -> list[dict[str, Any]]:
        """给已完赛分段与待更正分段各自留来源。"""
        spec = self.specs[match_id]
        settlement = self.settlements[match_id]
        missing_ids = {m["segment"] for m in settlement["missing_segments"]}
        rows: list[dict[str, Any]] = []
        compared = {r["segment"]: r for r in settlement["segment_comparison"]}
        for sid in settlement["required_segments"]:
            if sid in missing_ids:
                rows.append({
                    "segment": sid,
                    "state": "PENDING_CORRECTION",
                    "basis": "指定行情片段缺失或无末价：待更正，不参与胜负也不得擅自估价平仓",
                    "missing_reason": next(m["reason"] for m in settlement["missing_segments"]
                                           if m["segment"] == sid),
                })
            else:
                row = compared[sid]
                rows.append({
                    "segment": sid,
                    "state": "SETTLED",
                    "basis": "双方在该共同片段登记末价上独立结清，来源可回查",
                    "segment_end_price": row["detail_a"]["segment_end_price"],
                    "team_a_net_pnl": row["team_a_net_pnl"],
                    "team_b_net_pnl": row["team_b_net_pnl"],
                    "segment_winner": row["segment_winner"],
                })
        return rows

    # -------------------------------------------------------- voucher issue
    def issue_pending_voucher(
        self, *, match_id: str, team: str, adopted_quote_id: str | None, issued_at: str
    ) -> dict[str, Any]:
        """对缺段场的一支未平仓签发待平凭件（签封信封）。

        真打平场没有未平仓，调用本方法会直接拒绝——平局不能因此再平一次仓。
        """
        settlement = self.settlements[match_id]
        if settlement["verdict"] == "TIE":
            raise ValueError(f"对赛 {match_id} 是确实打平且已无未平仓，禁止再发待平凭件")
        if settlement["verdict"] != "MISSING_DOCUMENT":
            raise ValueError(f"对赛 {match_id} 状态 {settlement['verdict']}，不属于缺段待更正")

        finding = next(f for f in self.review_open_positions(match_id) if f["team"] == team)
        if not finding["is_open"]:
            raise ValueError(f"队伍 {team} 在 {match_id} 关赛时没有未平仓，无需凭件")

        quote_decisions = evaluate_quotes(
            self.quotes, open_qty=dec(finding["open_qty"]),
            adopted_quote_id=adopted_quote_id)
        adopted = [q for q in quote_decisions if q.usable_for_net]
        if adopted_quote_id is not None and not adopted:
            raise ValueError(f"报价 {adopted_quote_id} 未通过准用性核对，不能标为采纳")
        self._voucher_seq += 1
        payload = pending_voucher(
            voucher_id=f"PV-{match_id}-{team.upper()}-{self._voucher_seq:02d}",
            match_id=match_id, fixture_id=settlement["fixture_id"],
            season_id=self.season_id, team=team,
            instrument=self.specs[match_id].get("instrument", ""),
            open_qty=finding["open_qty"], avg_cost=finding["avg_cost"],
            booked_fees=finding["booked_fees"],
            booked_segments=[s["segment"] for s in self.segment_sources(match_id)
                             if s["state"] == "SETTLED"],
            missing_segments=settlement["missing_segments"],
            open_position_sources=[finding],
            segment_sources=self.segment_sources(match_id),
            quotes=quote_decisions, deadline=self.deadline,
        )
        payload["voucher_hash"] = voucher_hash(payload)
        return seal_envelope(payload, self.seal, issued_at=issued_at)

    def issue_tie_receipt(self, match_id: str) -> dict[str, Any]:
        settlement = self.settlements[match_id]
        if settlement["verdict"] != "TIE":
            raise ValueError(f"对赛 {match_id} 不是平局")
        return tie_slip_receipt(settlement)

    def issue_unplayed_notice(self) -> dict[str, Any]:
        return unplayed_team_notice(self.season_id, self.unplayed_teams())

    @staticmethod
    def verify_voucher(envelope: dict[str, Any], seal: Seal) -> tuple[bool, str]:
        return verify_envelope(envelope, seal)

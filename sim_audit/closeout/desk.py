"""清账岗：独立掌合成账户，消费待平凭件并实际结平到账。

清账岗不信任裁判台的口头结论，只信任：

1. 签封完好的待平凭件（验封 + 哈希）；
2. 自己从真实成交规格独立重建的合成账户（仓位、已记手续费逐笔重算）；
3. 自己持有的准用报价表与最后的测试台（截止时刻）。

两套数字必须对得上才允许平仓。平仓只能用凭件里标注 ``usable_for_net`` 的那
条报价；未采纳的报价可查但不进净额。每张凭件只结一次，重复提交（同一张凭件
已经登账）会被拒绝，钱数不可能记两遍。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..canon import content_hash
from ..settlement import dec
from ..signing import Seal, verify_envelope
from .clearing import DoubleCloseError, SyntheticAccount, voucher_hash


@dataclass
class CloseoutRecord:
    voucher_id: str
    account_id: str
    team: str
    adopted_quote_id: str
    receipt: dict[str, Any]
    final_pnl: dict[str, str]
    used_fill_ids: list[str]
    booked_fee_total: str
    voucher_envelope_hash: str


class ClearingDesk:
    def __init__(
        self,
        *,
        season_id: str,
        seal: Seal,
        quotes: dict[str, dict[str, Any]],
        specs_by_match: dict[str, dict[str, Any]],
        deadline: str,
    ):
        self.season_id = season_id
        self.seal = seal
        self.quotes = quotes
        self.specs_by_match = specs_by_match
        self.deadline = deadline
        self.accounts: dict[str, SyntheticAccount] = {}
        self.records: list[CloseoutRecord] = []
        self._consumed_voucher_hashes: set[str] = set()
        self._fill_index: dict[str, str] = {}  # fill_id -> voucher_id，全局成交号去重
        self._closed_account_keys: set[tuple[str, str]] = set()  # (match_id, team) 已结平

    # ------------------------------------------------------------- checks
    def _check_deadline(self, at: str) -> None:
        if at > self.deadline:
            raise DeadlineMissedError(
                f"平仓时刻 {at} 晚于闭幕账号截止 {self.deadline}；两个做法都必须在截止前结清")

    def _check_voucher(self, envelope: dict[str, Any]) -> dict[str, Any]:
        ok, reason = verify_envelope(envelope, self.seal)
        if not ok:
            raise VoucherRejectedError(f"待平凭件验封失败: {reason}")
        payload = envelope["payload"]
        if payload.get("voucher_kind") != "pending_close_voucher":
            raise VoucherRejectedError("凭件种类不是 pending_close_voucher")
        if payload["voucher_hash"] != voucher_hash(
            {k: v for k, v in payload.items() if k != "voucher_hash"}
        ):
            raise VoucherRejectedError("待平凭件内容哈希不符")
        env_hash = content_hash(envelope)
        if env_hash in self._consumed_voucher_hashes:
            raise DoubleCloseError("同一张待平凭件已经登账结平，更正不能把钱数再记一遍")
        if payload["closeout_deadline"] != self.deadline:
            raise VoucherRejectedError("凭件截止时刻与清账岗测试台不一致")
        return payload

    def _build_account(self, payload: dict[str, Any]) -> SyntheticAccount:
        spec = self.specs_by_match.get(payload["match_id"])
        if spec is None:
            raise VoucherRejectedError(f"清账岗没有 {payload['match_id']} 的真实成交规格，拒绝外部报数")
        account = SyntheticAccount.from_fills(
            account_id=f"ACC-{payload['match_id']}-{payload['team']}",
            team=payload["team"], instrument=payload["instrument"],
            fills=spec["fills"], fee_rate=spec.get("fee_rate", "0.0005"),
        )
        # 独立重算结果必须与凭件上的未平仓/已记费逐项对上。
        op = payload["open_position"]
        if account.open_qty != dec(op["qty"]):
            raise VoucherRejectedError(
                f"独立重建未平量 {account.open_qty} 与凭件 {op['qty']} 不符")
        if account.avg_cost != dec(op["avg_cost"]):
            raise VoucherRejectedError(
                f"独立重建平均成本 {account.avg_cost} 与凭件 {op['avg_cost']} 不符")
        if account.booked_fees != dec(op["booked_fees"]):
            raise VoucherRejectedError(
                f"独立重建已记手续费 {account.booked_fees} 与凭件 {op['booked_fees']} 不符")
        return account

    def _adopted_quote(self, payload: dict[str, Any]) -> dict[str, Any]:
        usable = [q for q in payload["quote_review"] if q["usable_for_net"]]
        if len(usable) != 1:
            raise VoucherRejectedError(
                f"凭件里可进净额的报价应有且仅有一条，实际 {len(usable)} 条")
        review = usable[0]
        quote = self.quotes.get(review["quote_id"])
        if quote is None:
            raise VoucherRejectedError(f"清账岗报价表查无 {review['quote_id']}")
        if dec(quote["price"]) != dec(review["price"]):
            raise VoucherRejectedError("准用报价价格与凭件留痕不一致")
        if dec(quote["size"]) != abs(dec(payload["open_position"]["qty"])):
            raise VoucherRejectedError("准用报价数量与未平仓不等量")
        return quote

    # ------------------------------------------------------------- close
    def close_from_voucher(self, envelope: dict[str, Any], *, at: str) -> CloseoutRecord:
        """消费一张待平凭件，实际结平到账并返回结平记录。"""
        self._check_deadline(at)
        payload = self._check_voucher(envelope)
        account_key = (payload["match_id"], payload["team"])
        if account_key in self._closed_account_keys:
            # 哪怕换一张新凭件（例如另一条报价的做法），同一支合成仓也只能结
            # 一次：这是「同张凭件已经登账，更正不能把钱数记两遍」的岗位级防线。
            raise DoubleCloseError(
                f"{payload['match_id']}/{payload['team']} 的合成仓已经结平，"
                "另一张凭件不能再次平仓")
        account = self._build_account(payload)
        quote = self._adopted_quote(payload)

        fill_id = f"FILL-CLOSE-{payload['match_id']}-{payload['team']}-{quote['quote_id']}"
        if fill_id in self._fill_index:
            raise DoubleCloseError(f"成交号 {fill_id} 已被 {self._fill_index[fill_id]} 用过，禁止重复登账")

        label = f"final_segment_close:{quote['kind']}"
        receipt = account.apply_close(
            price=quote["price"], quote_id=quote["quote_id"], fill_id=fill_id,
            evidence=quote["evidence"], label=label)
        pnl = account.final_pnl()
        if dec(pnl["final_qty"]) != 0:
            raise RuntimeError("结平后仍有残余仓位")

        env_hash = content_hash(envelope)
        self._consumed_voucher_hashes.add(env_hash)
        self._fill_index[fill_id] = payload["voucher_id"]
        self._closed_account_keys.add(account_key)
        self.accounts[account.account_id] = account
        record = CloseoutRecord(
            voucher_id=payload["voucher_id"], account_id=account.account_id,
            team=payload["team"], adopted_quote_id=quote["quote_id"],
            receipt=receipt, final_pnl=pnl, used_fill_ids=[fill_id],
            booked_fee_total=pnl["total_fees"], voucher_envelope_hash=env_hash,
        )
        self.records.append(record)
        return record

    # ------------------------------------------------------------- views
    def account_view(self, account_id: str) -> dict[str, Any]:
        account = self.accounts[account_id]
        return {
            "account_id": account.account_id,
            "team": account.team,
            "instrument": account.instrument,
            "open_qty": format(account.open_qty, "f"),
            "avg_cost": format(account.avg_cost, "f"),
            "booked_fees": format(account.booked_fees, "f"),
            "closed": account.closed,
            "closes": account.closes,
            "final_pnl": account.final_pnl() if account.closed else None,
        }

    def closeout_report(self) -> dict[str, Any]:
        """整条闭幕账号的关闭条件核对与最终台账。"""
        return {
            "season_id": self.season_id,
            "deadline": self.deadline,
            "closed_accounts": [
                {
                    "voucher_id": r.voucher_id,
                    "account_id": r.account_id,
                    "team": r.team,
                    "adopted_quote_id": r.adopted_quote_id,
                    "used_fill_ids": r.used_fill_ids,
                    "receipt": r.receipt,
                    "final_pnl": r.final_pnl,
                    "booked_fee_total": r.booked_fee_total,
                    "voucher_envelope_hash": r.voucher_envelope_hash,
                }
                for r in self.records
            ],
            "consumed_voucher_count": len(self._consumed_voucher_hashes),
        }


class VoucherRejectedError(ValueError):
    """待平凭件未通过清账岗独立核对。"""


class DeadlineMissedError(ValueError):
    """超过闭幕账号统一截止时刻。"""

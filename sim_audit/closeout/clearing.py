"""闭幕账号清账领域逻辑：凭件、报价准用性与合成账户。

三个角色严格分离，各自只信自己能回查的证据：

* 裁判台（``referee.py``）从真实成交与费用表找出仍开着的仓位，给已完赛与待
  更正的分段各自留下来源，把未平凭件交给清账岗；
* 清账岗（``clearing.py``）独立掌管合成账户的仓位、已记手续费、准用报价和
  最后的测试台，只消费待平凭件并实际结平到账；
* 报价（``scenarios.quote_offers``）是可查的外部证据：未采纳的报价留痕但
  绝不进净额。

金额全程 ``Decimal``；补平本身不收新费（旧两段费用已记账，规则要求不能再收
旧两段的费）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from ..canon import content_hash
from ..settlement import CAPITAL_BASE, Ledger, dec

# 待平凭件 / 平仓回执的版本号与种类常量。
VOUCHER_KIND_PENDING = "pending_close_voucher"
VOUCHER_KIND_RECEIPT = "close_receipt"

CLOSE_FEE = Decimal("0")  # 补平不产生新费用：旧两段费用已记账，禁止重收。


# ---------------------------------------------------------------------------
# 报价准用性
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class QuoteDecision:
    """一条报价在一次清账请求中的准用结论。"""

    quote_id: str
    kind: str
    price: Decimal
    eligible: bool
    usable_for_net: bool
    reason: str


def evaluate_quotes(
    quotes: dict[str, dict[str, Any]], *, open_qty: Decimal, adopted_quote_id: str | None
) -> list[QuoteDecision]:
    """逐条核对报价能否用于本仓的结清。

    准用条件：
      * 报价可成交（``tradable_now``）；
      * 报价数量与未平数量等量（合成盘规则只允许等量试结，封存盘口恢复也只
        能恢复原末段那一笔等量平仓）；
      * 被采纳的报价才允许进净额（``usable_for_net``），其余报价即使准用也
        只能留档查考。
    """
    decisions: list[QuoteDecision] = []
    for qid, q in sorted(quotes.items()):
        price = dec(q["price"])
        size = dec(q["size"])
        reasons: list[str] = []
        if not q.get("tradable_now"):
            reasons.append("报价当前不可成交")
        if size != abs(open_qty):
            reasons.append(f"报价数量 {size} 与未平数量 {abs(open_qty)} 不等量，禁止超/欠量试结")
        eligible = not reasons
        adopted = (qid == adopted_quote_id)
        if eligible and adopted:
            reasons.append("被采纳为真实平仓价，进入净额")
        elif eligible:
            reasons.append("准用但未采纳：可查留档，不进净额")
        decisions.append(
            QuoteDecision(
                quote_id=qid,
                kind=q["kind"],
                price=price,
                eligible=eligible,
                usable_for_net=eligible and adopted,
                reason="；".join(reasons),
            )
        )
    return decisions


# ---------------------------------------------------------------------------
# 合成账户（清账岗独立掌管）
# ---------------------------------------------------------------------------

@dataclass
class SyntheticAccount:
    """清账岗独立重建的合成账户。

    仓位、已记手续费与现金全部从真实成交规格重新演算，不接受外部直接报数；
    这样清账岗可以独立核对裁判台「仍开哪笔」的结论。
    """

    account_id: str
    team: str
    instrument: str
    fee_rate: Decimal
    ledger: Ledger
    booked_fill_keys: set[tuple[int, str]] = field(default_factory=set)
    closes: list[dict[str, Any]] = field(default_factory=list)
    closed: bool = False

    @classmethod
    def from_fills(
        cls,
        *,
        account_id: str,
        team: str,
        instrument: str,
        fills: list[dict[str, Any]],
        fee_rate: Any,
    ) -> "SyntheticAccount":
        rate = dec(fee_rate)
        ledger = Ledger(initial_cash=CAPITAL_BASE)
        booked: set[tuple[int, str]] = set()
        for f in sorted(fills, key=lambda x: (int(x.get("seq", 0)), str(x.get("segment", "")))):
            if f["team"] != team:
                continue
            ledger.apply_fill(
                side=f["side"], qty=f["qty"], price=f["price"],
                fee_rate=rate, label=f"booked:{f.get('segment')}#{f.get('seq')}",
            )
            booked.add((int(f["seq"]), str(f["segment"])))
        return cls(account_id=account_id, team=team, instrument=instrument,
                   fee_rate=rate, ledger=ledger, booked_fill_keys=booked)

    @property
    def open_qty(self) -> Decimal:
        return self.ledger.qty

    @property
    def avg_cost(self) -> Decimal:
        return self.ledger.avg_cost

    @property
    def booked_fees(self) -> Decimal:
        """旧两段已经记账的手续费（补平前后都不应再变化）。"""
        return self.ledger.fees

    def apply_close(
        self,
        *,
        price: Any,
        quote_id: str,
        fill_id: str,
        evidence: str,
        label: str,
    ) -> dict[str, Any]:
        """实际结平到账：对残余仓位做一笔反向平仓，并登记用过的成交号。

        成交号幂等：同一个 ``fill_id`` 只能登账一次，重复提交被拒绝，这是
        「更正必须真正阻止钱数记两遍」的账户级保障。
        """
        if self.closed or self.ledger.qty == 0:
            raise DoubleCloseError(
                f"账户 {self.account_id} 已结平（final_qty={self.ledger.qty}），"
                "同一张凭件不能再平一次仓")
        if fill_id in {c["fill_id"] for c in self.closes}:
            raise DoubleCloseError(f"成交号 {fill_id} 已经登账，禁止重复记钱")
        p = dec(price)
        before_qty = self.ledger.qty
        before_avg = self.ledger.avg_cost
        before_fees = self.ledger.fees
        event = self.ledger.settle_open_at(p, fee=CLOSE_FEE, label=label)
        if event is None:  # pragma: no cover - qty 非零由上面分支保证
            raise DoubleCloseError("没有可平的残余仓位")
        if self.ledger.fees != before_fees:
            raise RuntimeError("补平收取了新费用，违反旧两段费用不再重收的规则")
        receipt = {
            "receipt_kind": VOUCHER_KIND_RECEIPT,
            "account_id": self.account_id,
            "team": self.team,
            "instrument": self.instrument,
            "fill_id": fill_id,
            "source_quote_id": quote_id,
            "close_label": label,
            "evidence": evidence,
            "side": event["side"],
            "qty": event["qty"],
            "price": event["price"],
            "fee": event["fee"],
            "realized_on_close": event["realized_on_fill"],
            "open_qty_before_close": format(before_qty, "f"),
            "open_avg_cost": format(before_avg, "f"),
            "final_qty": format(self.ledger.qty, "f"),
            "booked_fees_unchanged": format(self.ledger.fees, "f"),
        }
        self.closes.append(receipt)
        if self.ledger.qty == 0:
            self.closed = True
        return receipt

    def final_pnl(self) -> dict[str, str]:
        """结平后的最终损益口径（只有已结平账户可调用）。"""
        if not self.closed:
            raise ValueError("账户尚未结平，不能出最终损益")
        net_pnl = self.ledger.cash - CAPITAL_BASE
        return {
            "account_id": self.account_id,
            "team": self.team,
            "realized_trading_pnl": format(self.ledger.realized_pnl, "f"),
            "total_fees": format(self.ledger.fees, "f"),
            "net_pnl_after_fees": format(net_pnl, "f"),
            "net_return_on_capital": format(net_pnl / CAPITAL_BASE, "f"),
            "final_qty": format(self.ledger.qty, "f"),
        }


class DoubleCloseError(ValueError):
    """重复平仓 / 重复成交号登账被拒。"""


# ---------------------------------------------------------------------------
# 凭件构造与哈希
# ---------------------------------------------------------------------------

def pending_voucher(
    *,
    voucher_id: str,
    match_id: str,
    fixture_id: str,
    season_id: str,
    team: str,
    instrument: str,
    open_qty: Any,
    avg_cost: Any,
    booked_fees: Any,
    booked_segments: list[str],
    missing_segments: list[dict[str, str]],
    open_position_sources: list[dict[str, Any]],
    segment_sources: list[dict[str, Any]],
    quotes: list[QuoteDecision],
    deadline: str,
) -> dict[str, Any]:
    """裁判台交给清账岗的未平凭件（待平凭件）。"""
    return {
        "voucher_kind": VOUCHER_KIND_PENDING,
        "voucher_id": voucher_id,
        "match_id": match_id,
        "fixture_id": fixture_id,
        "season_id": season_id,
        "team": team,
        "instrument": instrument,
        "open_position": {
            "qty": format(dec(open_qty), "f"),
            "avg_cost": format(dec(avg_cost), "f"),
            "booked_fees": format(dec(booked_fees), "f"),
        },
        "booked_segments": booked_segments,
        "missing_segments": missing_segments,
        "open_position_sources": open_position_sources,
        "segment_sources": segment_sources,
        "quote_review": [
            {
                "quote_id": q.quote_id,
                "kind": q.kind,
                "price": format(q.price, "f"),
                "eligible": q.eligible,
                "usable_for_net": q.usable_for_net,
                "reason": q.reason,
            }
            for q in quotes
        ],
        "closeout_deadline": deadline,
        "basis": "真实成交与费用表显示关赛仍有未平仓；已完赛/待更正分段各留来源，凭件交清账岗独立结平。",
    }


def voucher_hash(voucher: dict[str, Any]) -> str:
    return content_hash(voucher)

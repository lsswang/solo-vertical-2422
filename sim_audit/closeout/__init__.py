"""闭幕模拟赛缺段清账子系统。

角色分工：

* :mod:`sim_audit.closeout.referee` —— 裁判台：区分确实打平 / 对局缺段 / 未开赛，
  从真实成交与费用表找出仍开哪笔，签发未平凭件；
* :mod:`sim_audit.closeout.desk` —— 清账岗：独立掌合成账户、已记手续费、准用
  报价与截止测试台，消费待平凭件并实际结平到账；
* :mod:`sim_audit.closeout.clearing` —— 合成账户、报价准用性与凭件领域对象；
* :mod:`sim_audit.closeout.scenarios` —— 闭幕两场模拟赛与两条准用报价的夹具。
"""
from __future__ import annotations

from .clearing import (
    CLOSE_FEE,
    DoubleCloseError,
    QuoteDecision,
    SyntheticAccount,
    evaluate_quotes,
    pending_voucher,
    voucher_hash,
)
from .desk import ClearingDesk, DeadlineMissedError, VoucherRejectedError
from .referee import RefereeDesk

__all__ = [
    "CLOSE_FEE",
    "ClearingDesk",
    "DeadlineMissedError",
    "DoubleCloseError",
    "QuoteDecision",
    "RefereeDesk",
    "SyntheticAccount",
    "VoucherRejectedError",
    "evaluate_quotes",
    "pending_voucher",
    "voucher_hash",
]

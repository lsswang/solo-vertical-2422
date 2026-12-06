"""闭幕模拟赛的确定性纸面成交与准用报价。

两场结业模拟赛共用同一只模拟品 ``SIM-FIN``：

* ``M_FINAL``（缺段场）：两队都完成了同一场结业模拟赛，s1/s2 两段合成交易
  已经记账，但最后一段 s3 缺少一笔可回查的平仓，开仓买入价有争议的这支模拟
  仓到关赛时仍未平。可核对的旧模拟品价格是 9（封存盘口，经教学双方同意可按
  此恢复原末段）；独立合成盘眼下能成交的价格是 11（仅允许等量试结）。
* ``M_TIED``（真打平场）：三段齐全且双方在同一共同片段上同量同价同费，关赛
  时仓位已经平掉，没有未平仓。它是一场确实的平局，不能因为缺段流程再平一次。

所有数字都是显式纸面成交，费用与损益由结算引擎现场算出，不硬编码。
"""
from __future__ import annotations

from typing import Any

FEE_RATE = "0.0005"  # 与主剧本一致：每笔名义额 5bp，旧两段的费用已记账

# 闭幕账号的统一截止时刻：两个做法都必须在此之前结清，逾期不得入账。
CLOSEOUT_DEADLINE = "2026-12-06T18:00:00Z"
# 旧两段（s1/s2）的记账时刻，早于截止；末段补平只能在截止前发生。
BOOKED_AT = "2026-12-06T16:30:00Z"

SEASON_ID = "S-FINAL-CLOSE"
INSTRUMENT = "SIM-FIN"

# 任务给定的三个关键价格。
DISPUTED_BUY_PRICE = "10"   # 有争议的模拟仓买入价（s1 开仓）
ARCHIVED_QUOTE_PRICE = "9"  # 最后一场能核对的旧模拟品价格（封存盘口）
SYNTHETIC_QUOTE_PRICE = "11"  # 独立合成盘眼下能成交的价格（仅等量试结）


def fill(seq: int, segment: str, team: str, side: str, qty: int, price: str) -> dict[str, Any]:
    return {"seq": seq, "segment": segment, "team": team, "side": side,
            "qty": str(qty), "price": str(price)}


def final_registrations() -> list[dict[str, Any]]:
    return [
        {"fixture_id": "F_FINAL", "match_id": "M_FINAL", "pair": ["alpha", "beta"],
         "required_segments": ["s1", "s2", "s3"], "registered_at": "2026-12-06T08:00:00Z"},
        {"fixture_id": "F_TIED", "match_id": "M_TIED", "pair": ["gamma", "delta"],
         "required_segments": ["t1", "t2", "t3"], "registered_at": "2026-12-06T08:00:00Z"},
    ]


def final_roster() -> list[dict[str, str]]:
    return [
        {"team_id": "alpha", "name": "甲队"},
        {"team_id": "beta", "name": "乙队"},
        {"team_id": "gamma", "name": "丙队"},
        {"team_id": "delta", "name": "丁队"},
        # idle：登记了 F_IDLE 但从未开赛（注册簿有、成交无）；
        # ghost：在册但连一场对赛都没登记过（真正的未上场队）。
        {"team_id": "idle", "name": "待开赛队"},
        {"team_id": "ghost", "name": "未上场队"},
    ]


def match_final_missing_segment() -> dict[str, Any]:
    """缺段场：s1/s2 已记账，s3 缺一笔可回查的平仓，关赛仍有多头未平。

    有争议的模拟仓买入价是 10：alpha 在 s1 以 10 买入 1000，s2 只做了半仓
    反手调整，留 1000 多头到关赛；beta 同样留多头（不同价位），本模块的清账
    聚焦 alpha 这支争议仓。
    """
    return {
        "match_id": "M_FINAL", "fixture_id": "F_FINAL", "season_id": SEASON_ID,
        "pair": ["alpha", "beta"], "instrument": INSTRUMENT,
        "fee_rate": FEE_RATE, "fixed_fee": "0",
        # 关赛约定末价在缺段状态下不可用于真实平仓：s3 末价缺失，因此这里
        # 显式置空，结算引擎会判 MISSING_DOCUMENT 而不是偷偷用某个价结清。
        "end_price": None,
        "required_segments": ["s1", "s2", "s3"],
        "registered_at": "2026-12-06T08:00:00Z", "settled_at": BOOKED_AT,
        "segments": {
            "s1": {"end_price": "10"},
            "s2": {"end_price": "10"},
            # s3 封存盘口缺失：没有 end_price，也没有可回查的平仓成交。
        },
        "fills": [
            fill(1, "s1", "alpha", "BUY", 1000, DISPUTED_BUY_PRICE),
            fill(2, "s1", "beta", "BUY", 1000, "9"),
            # alpha 在 s2 做半仓回转：先卖 600 再买回 600，净持仓仍是 1000
            # 多头，关赛时这支争议仓仍然开着；回转同时留下已实现损益和已记
            # 手续费（旧两段的费用已经在合成账户里记账，补平不再重收）。
            fill(3, "s2", "alpha", "SELL", 600, "10"),
            fill(4, "s2", "alpha", "BUY", 600, "10"),
            fill(5, "s2", "beta", "SELL", 400, "9"),
            fill(6, "s2", "beta", "BUY", 400, "9"),
        ],
    }


def match_tied_complete() -> dict[str, Any]:
    """真打平场：三段齐全，双方同量同价同费，关赛已无未平仓。"""
    return {
        "match_id": "M_TIED", "fixture_id": "F_TIED", "season_id": SEASON_ID,
        "pair": ["gamma", "delta"], "instrument": INSTRUMENT,
        "fee_rate": FEE_RATE, "fixed_fee": "0", "end_price": "10",
        "required_segments": ["t1", "t2", "t3"],
        "registered_at": "2026-12-06T08:00:00Z", "settled_at": BOOKED_AT,
        "segments": {"t1": {"end_price": "10"}, "t2": {"end_price": "10"},
                     "t3": {"end_price": "10"}},
        "fills": [
            fill(1, "t1", "gamma", "BUY", 1000, "10"),
            fill(2, "t1", "delta", "BUY", 1000, "10"),
            fill(3, "t2", "gamma", "SELL", 1000, "10"),
            fill(4, "t2", "delta", "SELL", 1000, "10"),
            fill(5, "t3", "gamma", "BUY", 500, "10"),
            fill(6, "t3", "delta", "BUY", 500, "10"),
            fill(7, "t3", "gamma", "SELL", 500, "10"),
            fill(8, "t3", "delta", "SELL", 500, "10"),
        ],
    }


def quote_offers() -> dict[str, dict[str, Any]]:
    """两条准用报价：封存盘口（恢复原末段）与独立合成盘（等量试结）。

    两条报价都可查；只有被采纳的那条能进净额，未采纳的报价留档但净额不计。
    """
    return {
        "Q-ARCHIVED-9": {
            "quote_id": "Q-ARCHIVED-9",
            "kind": "archived_book",
            "title": "封存盘口报价（按教学双方同意恢复原末段）",
            "instrument": INSTRUMENT,
            "price": ARCHIVED_QUOTE_PRICE,
            "size": "1000",
            "evidence": "最后一场能核对的旧模拟品价格；封存盘口经教学双方同意可恢复原末段",
            "eligible_rule": "restores_original_final_segment",
            "tradable_now": True,
        },
        "Q-SYNTH-11": {
            "quote_id": "Q-SYNTH-11",
            "kind": "independent_synthetic_book",
            "title": "独立合成盘报价（仅允许等量试结）",
            "instrument": INSTRUMENT,
            "price": SYNTHETIC_QUOTE_PRICE,
            "size": "1000",
            "evidence": "规则允许在独立合成盘做等量试结；眼下能成交的价格",
            "eligible_rule": "equal_size_trial_close_only",
            "tradable_now": True,
        },
    }

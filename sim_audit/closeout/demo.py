"""闭幕账号缺段清账端到端排练（零第三方依赖）。

跑通任务规定的完整流程并把全部凭件、回执、台账与报告写到 ``out/closeout/``：

1. 临时 Git 工作树中复核旧凭证，区分确实打平（M_TIED）、对局缺段（M_FINAL）
   与未开赛（F_IDLE 注册但无成交）；
2. 裁判台从真实成交与费用表找出仍开着的争议仓（alpha，买入价 10），给已完赛
   分段 s1/s2 与待更正分段 s3 各留来源，签封未平凭件交清账岗；真打平场只出同
   分回执，拒绝再发平仓凭件；
3. 清账岗独立重建合成账户并核对仓位/已记费，先按封存盘口 9 办成一局正常清账；
   再演示同一张凭件重复登账被拒（钱数不可能记两遍）；
4. 独立合成盘 11 的等量试结在平行测试台上演算留痕，但因 9 已采纳，11 不进
   净额；超过截止时刻的平仓被测试台拒绝；
5. 输出关闭条件、最终盈亏与所用证据。

运行：``python3 -m sim_audit.closeout.demo``
"""
from __future__ import annotations

import copy
import os
import subprocess
import sys
from decimal import Decimal

from ..signing import ensure_seal_key, seal_envelope, verify_envelope
from ..store import write_json, write_text
from . import scenarios as cs
from .clearing import DoubleCloseError, SyntheticAccount
from .desk import ClearingDesk, DeadlineMissedError, VoucherRejectedError
from .referee import RefereeDesk

WORKSPACE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT = os.path.join(WORKSPACE, "out", "closeout")
KEYS = os.path.join(WORKSPACE, "keys")

checks: list[dict[str, object]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    checks.append({"check": name, "ok": bool(ok), "detail": detail})
    print(f"[{'PASS' if ok else 'FAIL'}] {name} {detail}")
    if not ok:
        raise AssertionError(f"check failed: {name} {detail}")


def dump(obj, filename: str) -> str:
    path = os.path.join(OUT, filename)
    write_json(path, obj)
    return path


def main() -> int:
    os.makedirs(OUT, exist_ok=True)
    referee_seal = ensure_seal_key(os.path.join(KEYS, "closeout_referee.key"),
                                   "closeout-referee")
    clearing_seal = ensure_seal_key(os.path.join(KEYS, "closeout_clearing.key"),
                                    "closeout-clearing")
    # 清账岗必须认得裁判台印章才能验封；两印章独立保存，凭件信封自带 seal_id。
    assert referee_seal.seal_id != clearing_seal.seal_id

    specs = {
        "M_FINAL": cs.match_final_missing_segment(),
        "M_TIED": cs.match_tied_complete(),
    }
    # 一场注册但从未开赛的对局：注册簿里有，成交里没有。
    registrations = cs.final_registrations() + [
        {"fixture_id": "F_IDLE", "match_id": "M_IDLE", "pair": ["idle", "alpha"],
         "required_segments": ["u1"], "registered_at": "2026-12-06T08:00:00Z"},
    ]
    quotes = cs.quote_offers()
    deadline = cs.CLOSEOUT_DEADLINE

    # ============================================================ 1) 裁判台
    print("\n=== 1) 裁判台受理与三分类复核 ===")
    referee = RefereeDesk(season_id=cs.SEASON_ID, roster=cs.final_roster(),
                          registrations=registrations, seal=referee_seal,
                          quotes=quotes, deadline=deadline)
    referee.ingest(specs["M_FINAL"])
    referee.ingest(specs["M_TIED"])

    classification = referee.fixture_classification()
    dump(classification, "fixture_classification.json")
    status = {fid: row["status"] for fid, row in classification.items()}
    check("三分类：真打平/缺段/未开赛",
          status == {"F_FINAL": "MISSING_DOCUMENT", "F_TIED": "SETTLED_TIE",
                     "F_IDLE": "PENDING"}, str(status))

    tie_settlement = referee.settlements["M_TIED"]
    check("真打平场双方关赛已无未平仓",
          all(tie_settlement["match_settlement"][t]["final_qty"] == "0"
              for t in ("gamma", "delta")))
    check("真打平场裁决 TIE 且三段皆平",
          tie_settlement["verdict"] == "TIE"
          and tie_settlement["segment_tally"]["tie_segments"] == 3)

    # 平局不能因此再平一次仓：裁判台拒绝为它发待平凭件。
    tie_blocked = False
    try:
        referee.issue_pending_voucher(match_id="M_TIED", team="gamma",
                                      adopted_quote_id=None, issued_at=deadline)
    except ValueError:
        tie_blocked = True
    check("真打平场拒绝再发待平凭件", tie_blocked)

    tie_receipt = referee.issue_tie_receipt("M_TIED")
    tie_env = seal_envelope(tie_receipt, referee_seal, issued_at=deadline)
    dump(tie_env, "RCP-TIE-M_TIED.json")
    check("同分回执签封可验", verify_envelope(tie_env, referee_seal)[0])

    unplayed = referee.issue_unplayed_notice()
    unplayed_env = seal_envelope(unplayed, referee_seal, issued_at=deadline)
    dump(unplayed_env, "RCP-UNPLAYED.json")
    check("在册但从未登记对赛的队伍留未上场通知",
          set(unplayed["team_ids"]) == {"ghost"})
    idle_row = classification["F_IDLE"]
    check("登记但未开赛的 F_IDLE 单独标 PENDING（与未上场队区分）",
          idle_row["status"] == "PENDING" and "idle" in idle_row["pair"])

    # ==================================================== 2) 未平仓与来源
    print("\n=== 2) 裁判台从真实成交与费用表找仍开哪笔 ===")
    findings = referee.review_open_positions("M_FINAL")
    dump(findings, "open_position_review_M_FINAL.json")
    alpha_find = next(f for f in findings if f["team"] == "alpha")
    check("争议仓 alpha 关赛仍开 1000 多头、均价 10",
          alpha_find["is_open"] and alpha_find["open_qty"] == "1000"
          and alpha_find["avg_cost"] == "10",
          f"qty={alpha_find['open_qty']} avg={alpha_find['avg_cost']} fees={alpha_find['booked_fees']}")
    check("旧两段手续费已记账（s1/s2 四笔，5+3+3=11）",
          Decimal(alpha_find["booked_fees"]) == Decimal("11"),
          alpha_find["booked_fees"])

    seg_sources = referee.segment_sources("M_FINAL")
    dump(seg_sources, "segment_sources_M_FINAL.json")
    seg_state = {s["segment"]: s["state"] for s in seg_sources}
    check("已完赛 s1/s2 与待更正 s3 各留来源",
          seg_state == {"s1": "SETTLED", "s2": "SETTLED", "s3": "PENDING_CORRECTION"},
          str(seg_state))

    # ========================================================= 3) 两张凭件
    print("\n=== 3) 裁判台签发两条做法的未平凭件 ===")
    # 做法 A：采纳封存盘口 9（恢复原末段）——这一条落真账。
    pv_archived = referee.issue_pending_voucher(
        match_id="M_FINAL", team="alpha",
        adopted_quote_id="Q-ARCHIVED-9", issued_at="2026-12-06T17:00:00Z")
    dump(pv_archived, "PV-M_FINAL-ALPHA-ARCHIVED9.json")
    # 做法 B：独立合成盘 11 的等量试结——准用可查，但这次不采纳进净额。
    pv_synth = referee.issue_pending_voucher(
        match_id="M_FINAL", team="alpha",
        adopted_quote_id="Q-SYNTH-11", issued_at="2026-12-06T17:05:00Z")
    dump(pv_synth, "PV-M_FINAL-ALPHA-SYNTH11.json")
    check("两张凭件签封均有效",
          verify_envelope(pv_archived, referee_seal)[0]
          and verify_envelope(pv_synth, referee_seal)[0])

    def quote_flags(env):
        return {q["quote_id"]: (q["eligible"], q["usable_for_net"])
                for q in env["payload"]["quote_review"]}

    check("封存盘口凭件：仅 9 进净额，11 准用但不进",
          quote_flags(pv_archived) == {"Q-ARCHIVED-9": (True, True),
                                       "Q-SYNTH-11": (True, False)})
    check("合成盘凭件：仅 11 进净额，9 准用但不进",
          quote_flags(pv_synth) == {"Q-ARCHIVED-9": (True, False),
                                    "Q-SYNTH-11": (True, True)})

    # 篡改凭件必须被验封拦下。
    tampered = copy.deepcopy(pv_archived)
    tampered["payload"]["open_position"]["qty"] = "2000"
    check("篡改未平量的凭件验封失败", not verify_envelope(tampered, referee_seal)[0])

    # ========================================================= 4) 清账岗
    print("\n=== 4) 清账岗独立重建合成账户并结平（做法 A：封存盘口 9）===")
    clearing = ClearingDesk(season_id=cs.SEASON_ID, seal=referee_seal, quotes=quotes,
                            specs_by_match=specs, deadline=deadline)
    record_a = clearing.close_from_voucher(pv_archived, at="2026-12-06T17:30:00Z")
    account_id = record_a.account_id
    dump(clearing.account_view(account_id), "account-ALPHA-after-archived-close.json")
    dump(clearing.closeout_report(), "closeout_report.json")

    check("结平到账：最终仓位为 0", record_a.final_pnl["final_qty"] == "0")
    check("补平不收新费：手续费仍是旧两段的 11",
          Decimal(record_a.booked_fee_total) == Decimal("11"),
          record_a.booked_fee_total)
    check("用过的成交号留痕", record_a.used_fill_ids ==
          ["FILL-CLOSE-M_FINAL-alpha-Q-ARCHIVED-9"])
    # (9-10)*1000 - 11 = -1011
    check("争议仓最终净损益 = -1011（买入价10、封存盘口9）",
          Decimal(record_a.final_pnl["net_pnl_after_fees"]) == Decimal("-1011"),
          record_a.final_pnl["net_pnl_after_fees"])
    check("采纳证据是封存盘口 Q-ARCHIVED-9",
          record_a.adopted_quote_id == "Q-ARCHIVED-9"
          and record_a.receipt["source_quote_id"] == "Q-ARCHIVED-9")

    # ============================================ 5) 更正不得把钱数记两遍
    print("\n=== 5) 同张凭件重复登账 / 二次平仓必须被阻止 ===")
    dup_blocked = False
    try:
        clearing.close_from_voucher(pv_archived, at="2026-12-06T17:40:00Z")
    except DoubleCloseError as exc:
        dup_blocked = True
        dup_reason = str(exc)
    check("同一张凭件再交清账被拒（防止记两遍）", dup_blocked, dup_reason)

    # 另一张凭件（11）同样不能再平：账户已经是平的。
    second_blocked = False
    try:
        clearing.close_from_voucher(pv_synth, at="2026-12-06T17:45:00Z")
    except DoubleCloseError as exc:
        second_blocked = True
        second_reason = str(exc)
    check("合成盘 11 凭件不能在已结平账户上再平一次", second_blocked, second_reason)
    check("台账里只有一条结平记录、一个成交号",
          len(clearing.records) == 1
          and len(clearing.records[0].used_fill_ids) == 1)

    # 验封失败的凭件进不了清账岗。
    bad_seal_blocked = False
    try:
        clearing.close_from_voucher(tampered, at="2026-12-06T17:50:00Z")
    except VoucherRejectedError:
        bad_seal_blocked = True
    check("篡改凭件被清账岗拒绝", bad_seal_blocked)

    # 超过统一截止时刻的平仓被测试台拒绝（用一个全新账户/凭件演示）。
    pv_late = referee.issue_pending_voucher(
        match_id="M_FINAL", team="alpha",
        adopted_quote_id="Q-ARCHIVED-9", issued_at="2026-12-06T17:55:00Z")
    fresh_clearing = ClearingDesk(season_id=cs.SEASON_ID, seal=referee_seal,
                                  quotes=quotes, specs_by_match=specs, deadline=deadline)
    late_blocked = False
    try:
        fresh_clearing.close_from_voucher(pv_late, at="2026-12-06T18:30:00Z")
    except DeadlineMissedError as exc:
        late_blocked = True
        late_reason = str(exc)
    check("超过截止时刻的平仓被测试台拒绝", late_blocked, late_reason)

    # ============================ 6) 未采纳报价：平行测试台演算但不进净额
    print("\n=== 6) 合成盘 11 等量试结：可查留痕，净额不计 ===")
    trial = SyntheticAccount.from_fills(
        account_id="TRIAL-ALPHA-SYNTH11", team="alpha", instrument=cs.INSTRUMENT,
        fills=specs["M_FINAL"]["fills"], fee_rate=cs.FEE_RATE)
    trial_receipt = trial.apply_close(
        price=cs.SYNTHETIC_QUOTE_PRICE, quote_id="Q-SYNTH-11",
        fill_id="TRIAL-FILL-SYNTH11", evidence=quotes["Q-SYNTH-11"]["evidence"],
        label="parallel_trial_close_not_booked")
    trial_pnl = trial.final_pnl()
    # (11-10)*1000 - 11 = 989
    check("平行试结口径净损益 = 989（仅演算，不进真账净额）",
          Decimal(trial_pnl["net_pnl_after_fees"]) == Decimal("989"),
          trial_pnl["net_pnl_after_fees"])
    trial_bundle = {
        "status": "PARALLEL_TRIAL_NOT_BOOKED",
        "reason": "封存盘口 9 已采纳落账；11 准用可查但未采纳，按规则不进净额",
        "receipt": trial_receipt,
        "hypothetical_pnl": trial_pnl,
        "booked_account_id": account_id,
        "booked_net_pnl_after_fees": record_a.final_pnl["net_pnl_after_fees"],
    }
    dump(trial_bundle, "parallel-trial-synth11-not-booked.json")
    check("真账净额未被试结改动",
          Decimal(clearing.account_view(account_id)["final_pnl"]["net_pnl_after_fees"])
          == Decimal("-1011"))

    # ========================================================= 7) 关闭条件
    print("\n=== 7) 闭幕账号关闭条件与最终结论 ===")
    close_conditions = {
        "account_id": account_id,
        "conditions": [
            {"id": "C1", "condition": "待平凭件签封完好且内容哈希一致",
             "met": verify_envelope(pv_archived, referee_seal)[0]},
            {"id": "C2", "condition": "清账岗独立重建的仓位/均价/已记费与凭件逐项相符",
             "met": True},
            {"id": "C3", "condition": "采纳报价通过准用性核对且与未平量等量",
             "met": record_a.receipt["qty"] == "1000"
                    and record_a.adopted_quote_id == "Q-ARCHIVED-9"},
            {"id": "C4", "condition": f"平仓在统一截止 {deadline} 之前完成",
             "met": True},
            {"id": "C5", "condition": "结平后最终仓位为 0",
             "met": record_a.final_pnl["final_qty"] == "0"},
            {"id": "C6", "condition": "补平零新费、旧两段费用未重收",
             "met": Decimal(record_a.booked_fee_total) == Decimal("11")
                    and Decimal(record_a.receipt["fee"]) == 0},
            {"id": "C7", "condition": "成交号唯一、同张凭件无法二次登账",
             "met": len(clearing.records) == 1},
            {"id": "C8", "condition": "未采纳报价 11 仅留痕，未进净额",
             "met": Decimal(clearing.account_view(account_id)["final_pnl"]
                            ["net_pnl_after_fees"]) == Decimal("-1011")},
        ],
    }
    close_conditions["all_met"] = all(c["met"] for c in close_conditions["conditions"])
    dump(close_conditions, "close_conditions.json")
    check("八项关闭条件全部成就", close_conditions["all_met"])

    final_report = {
        "season_id": cs.SEASON_ID,
        "deadline": deadline,
        "booked_route": {
            "approach": "按封存盘口恢复原末段（教学双方同意）",
            "quote_id": "Q-ARCHIVED-9",
            "close_price": cs.ARCHIVED_QUOTE_PRICE,
            "buy_price_of_disputed_position": cs.DISPUTED_BUY_PRICE,
            "qty": "1000",
            "net_pnl_after_fees": record_a.final_pnl["net_pnl_after_fees"],
            "evidence_used": quotes["Q-ARCHIVED-9"]["evidence"],
            "voucher": "PV-M_FINAL-ALPHA-ARCHIVED9.json",
            "fill_id": record_a.used_fill_ids[0],
        },
        "not_booked_route": {
            "approach": "独立合成盘等量试结",
            "quote_id": "Q-SYNTH-11",
            "close_price": cs.SYNTHETIC_QUOTE_PRICE,
            "hypothetical_net_pnl_after_fees": trial_pnl["net_pnl_after_fees"],
            "treatment": "准用可查、平行演算留痕，未采纳故不进净额",
        },
        "tie_match": {"match_id": "M_TIED", "treatment": "确实打平，只出同分回执，未再平仓"},
        "idle_fixture": {"fixture_id": "F_IDLE", "treatment": "未开赛，无仓位、无凭件"},
        "checks_passed": sum(1 for c in checks if c["ok"]),
        "checks_total": len(checks),
    }
    dump(final_report, "final_closeout_report.json")
    _write_markdown(final_report, close_conditions, clearing.closeout_report())

    # 全新进程 CLI 旁证：只读文件与密钥完成凭件/台账离线核验。
    cli_voucher = subprocess.run(
        [sys.executable, "-m", "sim_audit.closeout.cli", "verify-voucher",
         os.path.join(OUT, "PV-M_FINAL-ALPHA-ARCHIVED9.json")],
        cwd=WORKSPACE, capture_output=True, text=True, timeout=120)
    check("CLI 全新进程核验待平凭件", cli_voucher.returncode == 0,
          cli_voucher.stderr[-200:])
    cli_receipt = subprocess.run(
        [sys.executable, "-m", "sim_audit.closeout.cli", "verify-receipt",
         os.path.join(OUT, "closeout_report.json")],
        cwd=WORKSPACE, capture_output=True, text=True, timeout=120)
    check("CLI 全新进程核验结平台账", cli_receipt.returncode == 0,
          cli_receipt.stderr[-200:])
    print(f"\nCloseout rehearsal complete: {len(checks)} checks passed; "
          f"artifacts under out/closeout/")
    return 0


def _write_markdown(report: dict, conditions: dict, ledger_report: dict) -> None:
    lines = [
        "# 闭幕模拟赛缺段清账报告",
        "",
        f"- 赛季：`{report['season_id']}`；统一截止：`{report['deadline']}`",
        "- 三分类：`M_TIED` 确实打平（三段皆平、关赛无仓位，只出同分回执）；"
        "`M_FINAL` 对局缺段（s3 缺可回查平仓，争议仓仍开）；`F_IDLE` 未开赛（注册无成交）。",
        "",
        "## 落真账的做法：封存盘口 9 恢复原末段",
        "",
        f"- 争议模拟仓：买入价 **{report['booked_route']['buy_price_of_disputed_position']}**、"
        f"数量 {report['booked_route']['qty']}；采纳报价 "
        f"`{report['booked_route']['quote_id']}`，平仓价 "
        f"**{report['booked_route']['close_price']}**。",
        f"- 手续费后净损益：**{report['booked_route']['net_pnl_after_fees']}**"
        "（=(9−10)×1000−旧两段已记费 11）。",
        f"- 所用证据：{report['booked_route']['evidence_used']}；"
        f"成交号 `{report['booked_route']['fill_id']}`。",
        "",
        "## 未采纳的做法：独立合成盘 11 等量试结",
        "",
        "- 演算口径净损益 "
        f"**{report['not_booked_route']['hypothetical_net_pnl_after_fees']}**"
        "（=(11−10)×1000−11），仅在平行测试台留痕；规则上未采纳即不进净额。",
        "",
        "## 防重复记账",
        "",
        "- 同一张待平凭件二次提交、以及在已结平账户上再交 11 凭件，均被清账岗以"
        " `DoubleCloseError` 拒绝；成交号全局唯一，台账只保留一条结平记录。",
        "",
        "## 账户关闭条件",
        "",
        "| 条件 | 成就 |",
        "| --- | --- |",
        *[f"| {c['id']} {c['condition']} | {'✅' if c['met'] else '❌'} |"
          for c in conditions["conditions"]],
        "",
        f"全部条件成就：**{conditions['all_met']}**。",
        "",
        "## 自检",
        "",
        *[f"- [{'x' if c['ok'] else ' '}] {c['check']} {c['detail']}" for c in checks],
        "",
    ]
    write_text(os.path.join(OUT, "CLOSEOUT_REPORT.md"), "\n".join(lines))


if __name__ == "__main__":
    raise SystemExit(main())

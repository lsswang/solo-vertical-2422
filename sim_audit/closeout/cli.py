"""闭幕清账离线核验命令（全新进程、只读文件与密钥）。

用法：

    python3 -m sim_audit.closeout.cli verify-voucher out/closeout/PV-M_FINAL-ALPHA-ARCHIVED9.json
    python3 -m sim_audit.closeout.cli verify-receipt  out/closeout/closeout_report.json

核验只依赖文件本身与 ``keys/`` 下的印章：重算 canonical 哈希与 HMAC，并核对
凭件内容哈希、报价准用标记与截止时刻。
"""
from __future__ import annotations

import argparse
import json
import os
from decimal import Decimal

from ..signing import load_seal_key, verify_envelope
from .clearing import voucher_hash

WORKSPACE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
KEYS = os.path.join(WORKSPACE, "keys")


def _load_seals() -> dict:
    seals = {}
    if not os.path.isdir(KEYS):
        return seals
    for fn in sorted(os.listdir(KEYS)):
        if fn.endswith(".key"):
            seal = load_seal_key(os.path.join(KEYS, fn))
            seals[seal.seal_id] = seal
    return seals


def verify_voucher(path: str) -> dict:
    envelope = json.load(open(path, encoding="utf-8"))
    seals = _load_seals()
    seal = seals.get(envelope.get("seal_id"))
    report = {"path": path, "seal_id": envelope.get("seal_id")}
    if seal is None:
        report["ok"] = False
        report["reason"] = "本地密钥表找不到对应印章"
        return report
    ok, reason = verify_envelope(envelope, seal)
    report["seal_ok"] = ok
    report["seal_reason"] = reason
    if not ok:
        report["ok"] = False
        return report
    payload = envelope["payload"]
    embedded = payload.get("voucher_hash")
    recomputed = voucher_hash({k: v for k, v in payload.items() if k != "voucher_hash"})
    report["voucher_hash_ok"] = embedded == recomputed
    report["voucher_kind"] = payload.get("voucher_kind")
    report["open_position"] = payload.get("open_position")
    report["usable_for_net"] = [q["quote_id"] for q in payload.get("quote_review", [])
                                if q.get("usable_for_net")]
    report["deadline"] = payload.get("closeout_deadline")
    report["ok"] = bool(report["voucher_hash_ok"]) and len(report["usable_for_net"]) == 1
    return report


def verify_receipt(path: str) -> dict:
    """核验清账台账：每条结平记录都 final_qty=0、零补平费、成交号唯一。"""
    report_doc = json.load(open(path, encoding="utf-8"))
    fill_ids: list[str] = []
    rows = []
    ok = True
    for acc in report_doc.get("closed_accounts", []):
        receipt = acc["receipt"]
        pnl = acc["final_pnl"]
        row_ok = (pnl["final_qty"] == "0" and Decimal(receipt["fee"]) == 0
                  and receipt["open_qty_before_close"] != "0")
        fill_ids.extend(acc["used_fill_ids"])
        rows.append({"account_id": acc["account_id"], "ok": row_ok,
                     "net_pnl_after_fees": pnl["net_pnl_after_fees"],
                     "adopted_quote_id": acc["adopted_quote_id"]})
        ok = ok and row_ok
    unique = len(fill_ids) == len(set(fill_ids))
    return {"path": path, "ok": ok and unique, "rows": rows,
            "fill_ids_unique": unique, "deadline": report_doc.get("deadline")}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="闭幕缺段清账离线核验")
    sub = parser.add_subparsers(dest="cmd", required=True)
    pv = sub.add_parser("verify-voucher")
    pv.add_argument("path")
    pr = sub.add_parser("verify-receipt")
    pr.add_argument("path")
    args = parser.parse_args(argv)

    if args.cmd == "verify-voucher":
        report = verify_voucher(args.path)
    else:
        report = verify_receipt(args.path)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())

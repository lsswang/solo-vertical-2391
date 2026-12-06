#!/usr/bin/env python3
"""一键跑完全部剧情的本地回放，打印中文摘要并写出 output/report.{json,md}。

用法：
    python3 run_demo.py            # 跑全部剧情 + 落盘报告
    python3 run_demo.py --no-write # 只打印，不写文件
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from lending_desk.scenarios import build_results  # noqa: E402
from lending_desk.report import write_outputs  # noqa: E402
from lending_desk.model import clock  # noqa: E402
from lending_desk.service_scenarios import run_service_scenarios  # noqa: E402


def print_console_summary(results) -> None:
    print("=" * 78)
    print("借券核定间 × 模拟卖单台 —— 仅假行情 · 整段本地回放")
    print("=" * 78)
    for r in results:
        sr = r.source_report
        print(f"\n■ {r.scenario_id}  {r.title}")
        print(f"  事件步数 {len(r.engine.step_audits)} | 审计违规 {len(r.engine.violations)} | "
              f"两遍回放一致 {'是' if r.replay_digest_match else '否'} | "
              f"券源不重复 {'通过' if sr['all_no_double_support'] else '失败'}")
        print(f"  锁券: 确认 {sr['total_confirmed_lots']} 手 / 收回 {sr['total_recalled_lots']} 手 / "
              f"落地成交 {sr['total_landed_lots']} 手 / 终点未回委托占用 {sr['total_open_reserved_lots']} 手")
        insp = r.inspect
        if r.scenario_id == "S0-ledger-room":
            g = insp.get("reference_guard", {})
            print(f"  参考量护栏: 确认前两客户可调用段={g.get('segments_before_confirm')}；"
                  f"超分拦截={g.get('overreserve_blocked')}；同段第二客户拦截={g.get('same_segment_second_client_blocked')}")
            for e in insp.get("ledger_events", []):
                print(f"    [{clock(e['ts'])}] {e['message']}")
        else:
            for t in insp.get("targets", []):
                print(f"  目标 {t['target_id']}({t['client_id']}/{t['symbol']} 限价{t['limit_price']} "
                      f"冻结@{t['freeze_clock']}/{t['tif']}): 目标 {t['desired_lots']} -> "
                      f"已成交 {t['filled_lots']}，未成交短仓意向 {t['intention_remaining_lots']}，"
                      f"未回委托 {t['open_order_lots']} 手 {t['open_order_ids']}")
            for f in insp.get("fills", []):
                print(f"  成交 {f['fill_id']} @{f['clock']} {f['venue']} {f['price']}元 "
                      f"{f['lots']}手 <- {f['target_id']} / 锁段 {f['lock_id']} "
                      f"({f['lender_id']}/{f['alias_id']}/{f['batch_id']})")
            for o in insp.get("orders", []):
                if o["status"] != "FILLED":
                    print(f"  委托 {o['order_id']} @{o['clock']} {o['venue']} {o['tif']} "
                          f"发{o['qty']} 成{o['filled']} 未回{o['remaining']} "
                          f"状态{o['status']} 锁段{o['lock_id']}")
            for c in insp.get("coverage", []):
                filled = sum(x["lots"] for x in c["covered_fills"])
                print(f"  承诺 {c['commitment_id']}: 报价{c['quoted_lots']} 锁{c['locked_lots']} "
                      f"收回{c['recalled_lots']} 覆盖成交{filled} 预留{c['reserved_lots']} "
                      f"余可用{c['available_lots']} -> 成交单 "
                      f"{[x['fill_id'] for x in c['covered_fills']]}")
        if r.engine.violations:
            for v in r.engine.violations:
                print(f"  ❌ VIOLATION: {v}")
    print("\n" + "=" * 78)
    ok = all(
        not r.engine.violations and r.replay_digest_match
        and r.source_report["all_no_double_support"]
        for r in results
    )
    print("总核验：" + ("全部通过 ✅（券源无重复支撑，回放确定可复现）" if ok else "存在失败 ❌"))
    print("=" * 78)


def print_service_hall_summary(service_results) -> None:
    print("\n" + "=" * 78)
    print("交易厅服务时钟 —— 临时缩窗 / 再开放 / 通行票 / 服务时长切片（合成盘口）")
    print("=" * 78)
    for sid, title, eng, insp in service_results:
        print(f"\n■ {sid}  {title}")
        print(f"  审计违规 {len(eng.violations)} | 开放时段 "
              f"{[(s['venue'], s['open_clock'] + '~' + s['close_clock']) for s in insp['sessions']]}")
        print(f"  关厅等待裁出 {insp['suspended_seconds']} 秒（不计入任何一期服务时长）")
        for d in insp["duration"]["by_venue_contract"]:
            print(f"  切片 {d['venue']}/{d['commitment_id']}（客户 {d['client_id']}）: "
                  f"服务 {d['open_minutes']} 分钟 / {d['lot_seconds']} 手·秒，委托 {d['order_ids']}")
        for e in insp["timeline"]:
            if e["kind"] in ("CANCELLED", "TRANSFERRED", "REOPENED",
                             "HALL_SUSPENDED", "HALL_RESUMED"):
                print(f"    时点 {e['clock']} {e['kind']} 委托{e['order_id']} "
                      f"场{e['venue']} {e['lots']}手 - {e['detail']}")
        for p in insp["passes"]:
            print(f"  通行票 {p['pass_id']}: {p['start_clock']}~{p['end_clock']} "
                  f"现状{p['status']} 曾处置{p['end_state']} 占用{p['used_order_ids']}")
        if eng.violations:
            for v in eng.violations:
                print(f"  ❌ VIOLATION: {v}")


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    write = "--no-write" not in argv
    results = build_results()
    print_console_summary(results)
    service_results = run_service_scenarios()
    print_service_hall_summary(service_results)
    if write:
        json_path, md_path = write_outputs(
            results, ROOT / "output", service_results=service_results,
        )
        print(f"\n报告已写出:\n  {md_path}\n  {json_path}")
    ok = all(
        not r.engine.violations and r.replay_digest_match
        and r.source_report["all_no_double_support"]
        for r in results
    ) and all(not eng.violations for _, _, eng, _ in service_results)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

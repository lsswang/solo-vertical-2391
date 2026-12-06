"""四个剧情的确定性事件脚本。

S0 ledger_mechanism : 核定间机制——同一出借方两别名共享批次、报价 vs 锁券、收回时刻、参考量护栏
S1 normal_fill      : 普通业务——一笔锁券遇上两处足量买盘，分场真实卖出 4 手
S2 no_buyer_no_sale : 只有额度没有市场买家——0 成交、不记卖出、释放未用锁
S3 partial_recall   : 只撤部分锁券 -> 首次少发 -> 同批次第二别名更新确认 -> 复办一次达标
S4 venue_removed    : 只拿掉一处场所买盘 -> 首次部分成交并释放 -> 买盘恢复后复办达标
S5 contention       : 另一段时窗——两组同价各至少 1 手、仅 3 手锁、早买盘快撤、
                      第二家出借人最后才正式锁；采用「按每次已确认锁量分段发单」
"""

from __future__ import annotations

from typing import Any, Callable

from .engine import Simulation
from .ledger import LendingRoom
from .model import (
    Event, EventType, P, T, Quote, DeskError, clock, yuan,
)


def E(ts: str, etype: EventType, eid: str, **payload: Any) -> Event:
    return Event(ts=T(ts), type=etype, eid=eid, payload=payload)


# ============================================================ S0 核定间机制
def ledger_events() -> list[Event]:
    return [
        E("09:10", EventType.QUOTE, "S0-Q1",
          commitment_id="C-LED-A", lender_id="L1", alias_id="L1-A",
          batch_id="B-LED-600000", symbol="600000.SH", client_id="R-LED-1",
          ref_lots=5, valid_until=T("12:00"),
          note="别名 A 先报参考量 5 手"),
        E("09:15", EventType.QUOTE, "S0-Q2",
          commitment_id="C-LED-B", lender_id="L1", alias_id="L1-B",
          batch_id="B-LED-600000", symbol="600000.SH", client_id="R-LED-2",
          ref_lots=4, valid_until=T("12:00"),
          note="同出借方另一接单别名 B 对同一共享批次报参考 4 手"),
        E("09:20", EventType.CONFIRM, "S0-C1",
          lock_id="LK-LED-1", commitment_id="C-LED-A", confirm_id="CF-LED-1",
          lender_id="L1", alias_id="L1-A", batch_id="B-LED-600000",
          symbol="600000.SH", client_id="R-LED-1", lots=3,
          valid_until=T("12:00"), dispatch=False),
        E("09:30", EventType.CONFIRM, "S0-C2",
          lock_id="LK-LED-2", commitment_id="C-LED-B", confirm_id="CF-LED-2",
          lender_id="L1", alias_id="L1-B", batch_id="B-LED-600000",
          symbol="600000.SH", client_id="R-LED-2", lots=3,
          valid_until=T("12:00"), dispatch=False,
          note="两份确认引用同一批次，批次确认量 3->6 更新"),
        E("09:40", EventType.RECALL, "S0-R1",
          lock_id="LK-LED-1", lots=1, reason="出借方尾盘前部分收回"),
        E("09:45", EventType.RECALL, "S0-R2",
          lock_id="LK-LED-2", lots=3, reason="出借方全额收回该别名锁段"),
        E("10:00", EventType.CLOSE, "S0-END"),
    ]


def reference_guard_demo() -> dict[str, Any]:
    """独立小账本演示：未兑现参考量不能给两个客户充当可靠券源。"""
    room = LendingRoom()
    room.add_quote(Quote(
        commitment_id="C-REF", lender_id="L9", alias_id="L9-A",
        batch_id="B-REF-1", symbol="700000.SH", client_id="R-X",
        ref_lots=10, ts=T("09:00"), valid_until=T("15:00"),
    ))
    before_confirm = {
        "R-X": [l.lock_id for l in room.segments_for("R-X", "700000.SH", T("09:05"))],
        "R-Y": [l.lock_id for l in room.segments_for("R-Y", "700000.SH", T("09:05"))],
    }
    room.confirm_lock(
        lock_id="LK-REF", commitment_id="C-REF", confirm_id="CF-REF",
        lender_id="L9", alias_id="L9-A", batch_id="B-REF-1",
        symbol="700000.SH", client_id="POOL", lots=2,
        ts=T("09:10"), valid_until=T("15:00"),
    )
    lock = room.locks["LK-REF"]
    overreserve_blocked = False
    overreserve_message = ""
    try:
        room.reserve_at(lock, 3, T("09:11"), "O-OVER")  # 只有 2 手
    except DeskError as exc:
        overreserve_blocked = True
        overreserve_message = str(exc)
    # 两个客户同时想把同一批已锁量各当可靠券源：串行预留，第二次必被余量挡住。
    room.reserve_at(lock, 2, T("09:12"), "O-CLIENT-A")
    second_blocked = False
    try:
        room.reserve_at(lock, 1, T("09:13"), "O-CLIENT-B")
    except DeskError as exc:
        second_blocked = True
        overreserve_message = overreserve_message + " | " + str(exc)
    return {
        "quote_ref_lots": 10,
        "segments_before_confirm": before_confirm,
        "principle": "报价参考量不进入可分配池；同一锁段的成交覆盖+在途预留不得超过有效锁量",
        "overreserve_blocked": overreserve_blocked,
        "same_segment_second_client_blocked": second_blocked,
        "guard_message": overreserve_message,
    }


def inspect_ledger(eng: Simulation) -> dict[str, Any]:
    return {
        "room_snapshot": eng.room.snapshot(eng.end_ts),
        "ledger_events": eng.room.ledger_events,
        "reference_guard": reference_guard_demo(),
    }


# ============================================================ S1 普通成交
def normal_fill_events() -> list[Event]:
    return [
        E("09:15", EventType.REGISTER_TARGET, "S1-T",
          target_id="T-S1", client_id="R1", symbol="600000.SH",
          desired_lots=4, limit_cents=P("10.00"), freeze_at=T("09:30"),
          tif="IOC", venues=["V1", "V2"], priority=1, name="研究柜R1-600000目标卖4手"),
        E("09:16", EventType.QUOTE, "S1-Q",
          commitment_id="C-S1", lender_id="L2", alias_id="L2-A",
          batch_id="B-L2-600000", symbol="600000.SH", client_id="R1",
          ref_lots=4, valid_until=T("15:00")),
        E("09:20", EventType.CONFIRM, "S1-C",
          lock_id="LK-S1", commitment_id="C-S1", confirm_id="CF-S1",
          lender_id="L2", alias_id="L2-A", batch_id="B-L2-600000",
          symbol="600000.SH", client_id="R1", lots=4,
          valid_until=T("15:00"), dispatch=False),
        E("09:31", EventType.BID_ADD, "S1-B1",
          bid_id="B-S1-V1", venue="V1", symbol="600000.SH",
          price_cents=P("10.00"), lots=2),
        E("09:31", EventType.BID_ADD, "S1-B2",
          bid_id="B-S1-V2", venue="V2", symbol="600000.SH",
          price_cents=P("10.00"), lots=2),
        E("09:35", EventType.RUN_TARGET, "S1-RUN",
          target_id="T-S1", run_id="S1-RUN1"),
        E("09:40", EventType.CLOSE, "S1-END"),
    ]


# ============================================================ S2 有额度无买家
def no_buyer_events() -> list[Event]:
    return [
        E("09:15", EventType.REGISTER_TARGET, "S2-T",
          target_id="T-A2", client_id="R2", symbol="600002.SH",
          desired_lots=2, limit_cents=P("20.00"), freeze_at=T("09:30"),
          tif="IOC", venues=["V1", "V2"], priority=1,
          name="研究柜R2-600002目标卖2手（买价低于限价）"),
        E("09:16", EventType.QUOTE, "S2-Q",
          commitment_id="C-A2", lender_id="L3", alias_id="L3-A",
          batch_id="B-L3-600002", symbol="600002.SH", client_id="R2",
          ref_lots=2, valid_until=T("15:00")),
        E("09:20", EventType.CONFIRM, "S2-C",
          lock_id="LK-A2", commitment_id="C-A2", confirm_id="CF-A2",
          lender_id="L3", alias_id="L3-A", batch_id="B-L3-600002",
          symbol="600002.SH", client_id="R2", lots=2,
          valid_until=T("15:00"), dispatch=False),
        E("09:31", EventType.BID_ADD, "S2-B1",
          bid_id="B-A2-V1", venue="V1", symbol="600002.SH",
          price_cents=P("19.90"), lots=2,
          note="买价 19.90 < 卖单限价 20.00，不满足限价条件"),
        E("09:35", EventType.RUN_TARGET, "S2-RUN",
          target_id="T-A2", run_id="A2-RUN1"),
        E("09:40", EventType.CLOSE, "S2-END"),
    ]


# ============================================================ S3 只撤部分锁券 + 复办
def partial_recall_events() -> list[Event]:
    return [
        E("09:05", EventType.REGISTER_TARGET, "S3-T",
          target_id="T-S3", client_id="R-S3", symbol="600003.SH",
          desired_lots=6, limit_cents=P("10.00"), freeze_at=T("10:00"),
          tif="IOC", venues=["V1", "V2"], priority=1,
          name="R-S3 / 600003 目标卖6手"),
        E("09:40", EventType.QUOTE, "S3-QA",
          commitment_id="C-S3-A", lender_id="L1", alias_id="L1-A",
          batch_id="B-L1-600003", symbol="600003.SH", client_id="R-S3",
          ref_lots=6, valid_until=T("15:00")),
        E("09:47", EventType.QUOTE, "S3-QB",
          commitment_id="C-S3-B", lender_id="L1", alias_id="L1-B",
          batch_id="B-L1-600003", symbol="600003.SH", client_id="R-S3",
          ref_lots=2, valid_until=T("15:00"),
          note="同出借方第二别名引用同一共享批次"),
        E("09:50", EventType.CONFIRM, "S3-CA",
          lock_id="LK-S3", commitment_id="C-S3-A", confirm_id="CF-S3-A",
          lender_id="L1", alias_id="L1-A", batch_id="B-L1-600003",
          symbol="600003.SH", client_id="R-S3", lots=6,
          valid_until=T("15:00"), dispatch=False),
        E("09:56", EventType.BID_ADD, "S3-B1",
          bid_id="B-S3-V1", venue="V1", symbol="600003.SH",
          price_cents=P("10.00"), lots=3),
        E("09:57", EventType.BID_ADD, "S3-B2",
          bid_id="B-S3-V2", venue="V2", symbol="600003.SH",
          price_cents=P("10.00"), lots=3),
        E("09:59", EventType.RECALL, "S3-R",
          lock_id="LK-S3", lots=2, reason="扰动：只撤部分锁券（6手撤回2手）"),
        E("10:01", EventType.RUN_TARGET, "S3-RUN1",
          target_id="T-S3", run_id="S3-RUN1",
          note="部分撤锁后首次执行：有效锁仅4手"),
        E("10:04", EventType.CONFIRM, "S3-CB",
          lock_id="LK-S3B", commitment_id="C-S3-B", confirm_id="CF-S3-B",
          lender_id="L1", alias_id="L1-B", batch_id="B-L1-600003",
          symbol="600003.SH", client_id="R-S3", lots=2,
          valid_until=T("15:00"), dispatch=False,
          note="两份确认之间批次数量更新：6 -> 8"),
        E("10:05", EventType.RUN_TARGET, "S3-RERUN",
          target_id="T-S3", run_id="S3-RERUN-1",
          note="对同一已有策略目标复办一次"),
        E("10:10", EventType.CLOSE, "S3-END"),
    ]


# ============================================================ S4 只拿掉场所买盘 + 复办
def venue_removed_events() -> list[Event]:
    return [
        E("09:05", EventType.REGISTER_TARGET, "S4-T",
          target_id="T-S4", client_id="R-S4", symbol="600004.SH",
          desired_lots=6, limit_cents=P("10.00"), freeze_at=T("10:00"),
          tif="IOC", venues=["V1", "V2"], priority=1,
          name="R-S4 / 600004 目标卖6手"),
        E("09:40", EventType.QUOTE, "S4-Q",
          commitment_id="C-S4", lender_id="L4", alias_id="L4-A",
          batch_id="B-L4-600004", symbol="600004.SH", client_id="R-S4",
          ref_lots=6, valid_until=T("15:00")),
        E("09:50", EventType.CONFIRM, "S4-C",
          lock_id="LK-S4", commitment_id="C-S4", confirm_id="CF-S4",
          lender_id="L4", alias_id="L4-A", batch_id="B-L4-600004",
          symbol="600004.SH", client_id="R-S4", lots=6,
          valid_until=T("15:00"), dispatch=False),
        E("09:56", EventType.BID_ADD, "S4-B1",
          bid_id="B-S4-V1", venue="V1", symbol="600004.SH",
          price_cents=P("10.00"), lots=2),
        E("09:57", EventType.BID_ADD, "S4-B2",
          bid_id="B-S4-V2", venue="V2", symbol="600004.SH",
          price_cents=P("10.00"), lots=4),
        E("10:00", EventType.BID_CANCEL, "S4-CANCEL-V2",
          bid_id="B-S4-V2", note="扰动：只拿掉 V2 场所的买盘（4手）"),
        E("10:01", EventType.RUN_TARGET, "S4-RUN1",
          target_id="T-S4", run_id="S4-RUN1",
          note="V2 买盘已拿掉：V1 仅承接2手，余4手 IOC 未成交并释放锁"),
        E("10:04", EventType.BID_ADD, "S4-B1NEW",
          bid_id="B-S4-V1-NEW", venue="V1", symbol="600004.SH",
          price_cents=P("10.00"), lots=4,
          note="市场在 V1 补来4手买盘（市场事件，非台内扰动）"),
        E("10:05", EventType.RUN_TARGET, "S4-RERUN",
          target_id="T-S4", run_id="S4-RERUN-1",
          note="复办同一目标：复用已释放回池的4手锁段成交"),
        E("10:10", EventType.CLOSE, "S4-END"),
    ]


# ============================================================ S5 时窗竞争（主剧情）
def contention_events() -> list[Event]:
    return [
        E("09:25", EventType.REGISTER_TARGET, "S5-TG1",
          target_id="T-D1", client_id="RD-G1", symbol="600010.SH",
          desired_lots=1, limit_cents=P("10.00"), freeze_at=T("09:30"),
          tif="IOC", venues=["V1", "V2"], priority=1,
          name="第一组 G1：同价 10.00 至少卖 1 手（目标1手，IOC）"),
        E("09:26", EventType.REGISTER_TARGET, "S5-TG2",
          target_id="T-D2", client_id="RD-G2", symbol="600010.SH",
          desired_lots=2, limit_cents=P("10.00"), freeze_at=T("09:30"),
          tif="DAY", venues=["V1", "V2"], priority=2,
          name="第二组 G2：同价 10.00 至少卖 1 手（目标2手，余量挂 DAY）"),
        E("09:31", EventType.BID_ADD, "S5-BEARLY",
          bid_id="B-EARLY", venue="V1", symbol="600010.SH",
          price_cents=P("10.05"), lots=3, cancel_at=T("09:32:30"),
          note="容易成交的价优买盘先到（10.05×3），却很快撤"),
        E("09:32", EventType.QUOTE, "S5-Q1",
          commitment_id="C-D1", lender_id="L1", alias_id="L1-A",
          batch_id="B-D-L1-600010", symbol="600010.SH", client_id="POOL",
          ref_lots=3, valid_until=T("10:10"),
          note="出借人 L1 先报参考3手（未兑现，不可靠）"),
        E("09:32:30", EventType.BID_CANCEL, "S5-CANCEL-EARLY",
          bid_id="B-EARLY", note="早买盘在锁券确认前撤掉"),
        E("09:33", EventType.CONFIRM, "S5-C1",
          lock_id="LK-D1", commitment_id="C-D1", confirm_id="CF-D1",
          lender_id="L1", alias_id="L1-A", batch_id="B-D-L1-600010",
          symbol="600010.SH", client_id="POOL", lots=1,
          valid_until=T("10:10"), dispatch=False,
          note="L1 第一批正式锁券仅1手（全窗口共3手可锁）"),
        E("09:33:30", EventType.RUN_TARGET, "S5-R1",
          target_id="T-D1", run_id="D-STEP1-G1",
          note="分段发单第1段：G1 用 LK-D1 的1手发 IOC；早买盘已撤、两场无合格买盘"),
        E("09:40", EventType.QUOTE, "S5-Q2",
          commitment_id="C-D2", lender_id="L2", alias_id="L2-B",
          batch_id="B-D-L2-600010", symbol="600010.SH", client_id="POOL",
          ref_lots=2, valid_until=T("10:10"),
          note="第二家出借人 L2 此时仍只有参考报价"),
        E("09:42", EventType.BID_ADD, "S5-BV2",
          bid_id="B-V2", venue="V2", symbol="600010.SH",
          price_cents=P("10.00"), lots=2,
          note="V2 持久买盘 10.00×2 到达"),
        E("09:45", EventType.RUN_WAITING, "S5-SCAN",
          label="D-SCAN-0945",
          note="整段扫描：G1 复办，使用 09:33 释放回池的 LK-D1 那1手在 V2 成交"),
        E("10:05", EventType.CONFIRM, "S5-C2",
          lock_id="LK-D2", commitment_id="C-D2", confirm_id="CF-D2",
          lender_id="L2", alias_id="L2-B", batch_id="B-D-L2-600010",
          symbol="600010.SH", client_id="POOL", lots=2,
          valid_until=T("10:10"), dispatch=False,
          note="第二家出借人最后才转为正式锁券（2手）"),
        E("10:06", EventType.RUN_TARGET, "S5-R2",
          target_id="T-D2", run_id="D-STEP3-G2",
          note="分段发单第2段：G2 按 LK-D2 已确认2手发 DAY 单；V2 先成1手，余1手挂 V1 未回"),
        E("10:10", EventType.CLOSE, "S5-END"),
    ]


# ============================================================ 核查视图
def coverage_detail(eng: Simulation) -> list[dict[str, Any]]:
    rows = []
    for cid in sorted(eng.room.commitments):
        view = eng.room.commitment_view(cid, eng.end_ts)
        fills = [
            {
                "fill_id": f.fill_id, "order_id": f.order_id,
                "target_id": f.target_id, "client_id": f.client_id,
                "venue": f.venue, "bid_id": f.bid_id,
                "price": yuan(f.price_cents), "lots": f.lots,
                "clock": clock(f.ts), "lock_id": f.lock_id,
            }
            for f in eng.desk.fills if f.commitment_id == cid
        ]
        orders = [
            {
                "order_id": o.order_id, "target_id": o.target_id,
                "venue": o.venue, "qty": o.qty, "filled": o.filled,
                "remaining": o.remaining, "status": o.status.value,
                "clock": clock(o.created_ts), "lock_id": o.lock_id,
                "tif": o.tif,
            }
            for o in eng.desk.orders.values() if o.commitment_id == cid
        ]
        d = {
            "commitment_id": view.commitment_id,
            "lender_id": view.lender_id,
            "alias_ids": view.alias_ids,
            "batch_id": view.batch_id,
            "symbol": view.symbol,
            "client_id": view.client_id,
            "quoted_lots": view.quoted_lots,
            "locked_lots": view.locked_lots,
            "recalled_lots": view.recalled_lots,
            "filled_lots": view.filled_lots,
            "reserved_lots": view.reserved_lots,
            "available_lots": view.available_lots,
            "recall_clocks": [clock(t) for t in view.recall_times],
            "lock_ids": view.lock_ids,
            "covered_fills": fills,
            "orders": orders,
        }
        rows.append(d)
    return rows


def inspect_common(eng: Simulation) -> dict[str, Any]:
    return {
        "coverage": coverage_detail(eng),
        "targets": eng.desk.target_summaries(),
        "runs": [
            {
                "run_id": r.run_id, "target_id": r.target_id,
                "clock": clock(r.ts), "status": r.status, "kind": r.kind,
                "filled_lots": r.filled_lots, "released_lots": r.released_lots,
                "order_ids": r.order_ids, "fill_ids": r.fill_ids,
                "allocated": r.allocated, "message": r.message,
            }
            for r in eng.desk.runs
        ],
        "orders": [
            {
                "order_id": o.order_id, "target_id": o.target_id, "run_id": o.run_id,
                "client_id": o.client_id, "symbol": o.symbol, "venue": o.venue,
                "limit": yuan(o.limit_cents), "qty": o.qty, "filled": o.filled,
                "remaining": o.remaining, "status": o.status.value,
                "tif": o.tif, "clock": clock(o.created_ts),
                "terminal_clock": clock(o.terminal_ts) if o.terminal_ts else None,
                "lock_id": o.lock_id, "commitment_id": o.commitment_id,
                "lender_id": o.lender_id, "alias_id": o.alias_id,
                "batch_id": o.batch_id, "fill_ids": o.fill_ids,
            }
            for o in sorted(eng.desk.orders.values(), key=lambda o: o.order_id)
        ],
        "fills": [
            {
                "fill_id": f.fill_id, "order_id": f.order_id, "target_id": f.target_id,
                "client_id": f.client_id, "symbol": f.symbol, "venue": f.venue,
                "bid_id": f.bid_id, "price": yuan(f.price_cents), "lots": f.lots,
                "clock": clock(f.ts), "lock_id": f.lock_id,
                "commitment_id": f.commitment_id, "lender_id": f.lender_id,
                "alias_id": f.alias_id, "batch_id": f.batch_id,
            }
            for f in eng.desk.fills
        ],
        "room_snapshot": eng.room.snapshot(eng.end_ts),
    }


def inspect_contention(eng: Simulation) -> dict[str, Any]:
    """S5 专属：所选分段策略的结论 + 备选「独占足额」策略的对照回放。"""
    from .engine import Auditor
    base = inspect_common(eng)
    sr = Auditor.source_report(eng, eng.end_ts)
    alt = Simulation(contention_events(), policy="exclusive").run()
    alt_problems = Auditor.audit(alt, alt.end_ts)
    base["strategy_choice"] = {
        "chosen": "segmented-on-confirm",
        "rationale": (
            "锁券分批到达（L1 09:33 仅 1 手、L2 10:05 才锁 2 手），"
            "按每次已确认锁量分段发单，可让先到的锁立即接受卖出、"
            "并把早买盘撤单后松开的券源及时转给等待组；"
            "另支持 exclusive（独占足额后再接受卖出）策略。"
        ),
        "required_outcomes": {
            "both_groups_at_least_one_lot": all(
                t["filled_lots"] >= 1 for t in base["targets"]
                if t["target_id"] in ("T-D1", "T-D2")
            ),
            "total_confirmed_lock_lots": sr["total_confirmed_lots"],
            "real_fills_lots": sr["total_landed_lots"],
            "unfilled_short_intention_lots": sum(
                t["intention_remaining_lots"] for t in base["targets"]
            ),
            "outstanding_order_lots": sr["total_open_reserved_lots"],
            "no_double_support": sr["all_no_double_support"],
        },
        "released_coupon_who_uses_it": (
            "LK-D1 的 1 手在 09:33 因早买盘已撤、IOC 零成交而释放；"
            "09:45 扫描中由优先级更高的 G1（RD-G1）复办并在 V2 成交。"
        ),
        "alternative_exclusive_replay": {
            "violations": alt.violations + alt_problems,
            "landed_lots": sum(f.lots for f in alt.desk.fills),
            "open_reserved_lots": sum(
                o.remaining for o in alt.desk.orders.values() if o.is_open
            ),
            "targets": alt.desk.target_summaries(),
            "audit_clean": not alt.violations and not alt_problems,
        },
    }
    return base


# (id, 标题, 说明, 事件构造, 策略, 额外 inspect)
SPECS: list[tuple[str, str, str, Callable[[], list[Event]], str, Any]] = [
    (
        "S0-ledger-room",
        "S0 借券核定间：承诺报价 / 共享批次 / 锁券归属 / 收回时刻",
        "多家出借方经接单别名报有限期参考承诺，后正式锁券；同出借方两个别名共享批次，"
        "两份确认更新批次数量；账本区分报价、为谁锁、未调用可用量与收回时间；参考量不可作可靠券源。",
        ledger_events, "segmented", inspect_ledger,
    ),
    (
        "S1-normal-fill",
        "S1 普通业务：一笔锁券 + 两处足量买盘 → 分场真实卖出 4 手",
        "已核锁 4 手，V1/V2 各有 10.00×2 买盘；按整手限价发单并按场所深度拆分，"
        "得到两张分场成交；委托人可查承诺覆盖的成交与余额。",
        normal_fill_events, "segmented", inspect_common,
    ),
    (
        "S2-no-buyer",
        "S2 有额度无买家：不记实际卖出，未用锁量释放",
        "已核锁 2 手但唯一买盘报价 19.90 低于限价 20.00；纸面卖单 0 成交，"
        "IOC 撤单并释放锁量；不产生任何真实成交。",
        no_buyer_events, "segmented", inspect_common,
    ),
    (
        "S3-partial-recall-rerun",
        "S3 只撤部分锁券 → 首次少发，共享批次更新补量 → 复办同一目标达标",
        "目标 6 手、锁 6 手；09:59 出借方仅撤回 2 手（记录收回时刻）；"
        "10:01 首次按有效 4 手发单并分场成交 4；10:04 第二别名对同一批次确认 +2；"
        "10:05 对同一已有策略目标复办，补齐剩余 2 手。",
        partial_recall_events, "segmented", inspect_common,
    ),
    (
        "S4-venue-removed-rerun",
        "S4 只拿掉场所买盘 → 首次部分成交并释放 4 手 → 买盘恢复后复办达标",
        "目标 6 手、锁 6 手、V1×2 与 V2×4 两处买盘；10:00 仅撤销 V2 买盘；"
        "首次 V1 成交 2、余 4 手 IOC 未成交并释放回锁池；10:04 V1 新到 4 手买盘；"
        "10:05 复办同一目标，复用已释放的同一锁段成交 4。",
        venue_removed_events, "segmented", inspect_common,
    ),
    (
        "S5-contention-window",
        "S5 时窗竞争：两组同价各至少 1 手、仅 3 手锁、早买盘快撤、L2 最后锁",
        "采用「按每次已确认锁量分段发单」：09:31 价优买盘 10.05×3 先到、09:32:30 撤；"
        "L1 参考 3 手后 09:33 仅正式锁 1 手，G1 首段 IOC 因无买盘未成交并释放；"
        "09:42 V2 到 10.00×2，09:45 扫描中 G1 复用松开的 1 手成交；"
        "L2 直到 10:05 才正式锁 2 手，10:06 G2 分段发 DAY 单，V2 成 1、V1 余 1 未回；"
        "终点留存真实成交 2 手、G2 尚未成交的短仓意向 1 手、发出未回委托 1 手。",
        contention_events, "segmented", inspect_contention,
    ),
]


def build_results():
    from .engine import run_scenario
    results = []
    for sid, title, desc, builder, policy, inspect_fn in SPECS:
        events = builder()
        result = run_scenario(sid, title, desc, events, policy=policy, inspect_fn=inspect_fn)
        results.append(result)
    return results

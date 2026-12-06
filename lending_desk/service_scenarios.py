"""S6 交易厅临时缩窗：未还原挂单计入哪一期服务时长。

三套确定性事件脚本，全部用合成盘口做秩序校验，回答题面的每一个动作：

- ``service_hall_events``（主剧情，**保留至安全关闭**路线）：
  A 场半日缩窗（临时关厅 -> 再开放，同一批历史），在 A 已挂的 DAY 委托
  按真实状态跨度切片，关厅等待被裁掉、不计入任何一期服务时长；
  先正常发一张占用时段通行票并验证下一意向能进入纸面回放，
  再只改一笔在途单的真实撤销点。
- ``shrink_pass_events``：挂单材料完全不变，只把授权时窗缩短，
  看谁还能完成后段（窗内的成，窗外的意向被通行票闸门挡住）。
- ``transfer_events``（**合同迁移**路线）：尚无成交的可转服务时长
  按合同迁到备用场 B 的备用时段；已部分成交者先分离——成交部分留在 A 场，
  仅未回余量迁移并占用一个备用时段。

所有结论都由委托状态机的原始时点（``TimelineEvent``）与厅开放区间求交得到，
不以收市后的汇总账单代替等待状态。
"""

from __future__ import annotations

from typing import Any

from .engine import Simulation
from .model import Event, EventType, P, T, clock


def E(ts: str, etype: EventType, eid: str, **payload: Any) -> Event:
    return Event(ts=T(ts), type=etype, eid=eid, payload=payload)


SYMBOL = "600016.SH"
# A 场临时关厅 / 再开放的真实起止（半日缩窗）。
A_CLOSE = T("11:00")
A_REOPEN = T("13:00")
DAY_END = T("15:00")
# 运营台处置一笔在途单的真实撤销点。
CANCEL_TS = T("13:30")
# 通行票（授权时窗）。
PASS_END = T("14:30")
SHRUNK_END = T("10:45")
# 备用场 B 的备用时段。
B_OPEN = T("12:30")
B_CLOSE = T("14:00")


def _common_setup(prefix: str, *, run_targets: bool = True) -> list[Event]:
    """两个客户合约、两把已核锁、A 场一张先到的买盘。

    run_targets=False 时只登记目标/锁券/买盘，不发单（交由主剧情在发票后发单）。
    """
    events = [
        E("09:20", EventType.REGISTER_TARGET, f"{prefix}-TA",
          target_id="T-A", client_id="R-A", symbol=SYMBOL,
          desired_lots=2, limit_cents=P("10.00"), freeze_at=T("09:30"),
          tif="DAY", venues=["A"], priority=1, name="A 客户合约：DAY 挂 2 手"),
        E("09:21", EventType.REGISTER_TARGET, f"{prefix}-TB",
          target_id="T-B", client_id="R-B", symbol=SYMBOL,
          desired_lots=2, limit_cents=P("10.00"), freeze_at=T("09:30"),
          tif="DAY", venues=["A"], priority=2, name="B 客户合约：DAY 挂 2 手"),
        E("09:25", EventType.QUOTE, f"{prefix}-QA",
          commitment_id="C-A", lender_id="L1", alias_id="L1-A",
          batch_id="B-S6-1", symbol=SYMBOL, client_id="R-A",
          ref_lots=2, valid_until=DAY_END),
        E("09:26", EventType.QUOTE, f"{prefix}-QB",
          commitment_id="C-B", lender_id="L2", alias_id="L2-A",
          batch_id="B-S6-2", symbol=SYMBOL, client_id="R-B",
          ref_lots=2, valid_until=DAY_END),
        E("09:28", EventType.CONFIRM, f"{prefix}-LA",
          lock_id="LK-A", commitment_id="C-A", confirm_id="CF-A",
          lender_id="L1", alias_id="L1-A", batch_id="B-S6-1",
          symbol=SYMBOL, client_id="R-A", lots=2,
          valid_until=DAY_END, dispatch=False),
        E("09:29", EventType.CONFIRM, f"{prefix}-LB",
          lock_id="LK-B", commitment_id="C-B", confirm_id="CF-B",
          lender_id="L2", alias_id="L2-A", batch_id="B-S6-2",
          symbol=SYMBOL, client_id="R-B", lots=2,
          valid_until=DAY_END, dispatch=False),
        # A 场早买盘只够 1 手：T-A 先成 1、余 1（部分成交）；T-B 整张挂空（未成交）。
        E("09:31", EventType.BID_ADD, f"{prefix}-BID1",
          bid_id="B-A1", venue="A", symbol=SYMBOL,
          price_cents=P("10.00"), lots=1),
    ]
    if run_targets:
        events += [
            E("09:35", EventType.RUN_TARGET, f"{prefix}-RUN-A",
              target_id="T-A", run_id=f"{prefix}-RA"),
            E("09:36", EventType.RUN_TARGET, f"{prefix}-RUN-B",
              target_id="T-B", run_id=f"{prefix}-RB"),
        ]
    return events


# ============================================================ 主剧情：保留至安全关闭
def service_hall_events() -> list[Event]:
    p = "S6"
    # 先正常发一张占用时段通行票（授权时窗 09:40-14:30），再让下一意向凭票发单。
    events = _common_setup(p, run_targets=False)
    events += [
        E("09:40", EventType.ISSUE_PASS, f"{p}-PASS",
          pass_id="PASS-A", venue="A", client_id="R-A", target_id="T-A",
          end_ts=PASS_END, permit_id="PERMIT-OPEN-1"),
        # 验证下一意向凭票进入实际纸面回放：T-A 发 DAY 单，吃 1 手买盘成 1、余 1 续挂，
        # 通行票回写占用；T-B 无票但同样可发（票闸门只管领过票的目标）。
        E("09:42", EventType.RUN_TARGET, f"{p}-RUN-A",
          target_id="T-A", run_id=f"{p}-RA"),
        E("09:43", EventType.RUN_TARGET, f"{p}-RUN-B",
          target_id="T-B", run_id=f"{p}-RB"),
        # 门厅仅给一次半日缩窗：11:00 临时关厅（停开许可/公告/开放合同独立留档）。
        E("11:00", EventType.HALL_CLOSE, f"{p}-CLOSE",
          venue="A", permit_id="PERMIT-HALT-1",
          announcement_id="ANN-HALF-DAY", contract_id="OPEN-CONTRACT-A",
          reason="交易厅临时缩短营业（半日缩窗）"),
        # 13:00 再开放：同一批历史恢复，挂单不撤、不还原。
        E("13:00", EventType.HALL_REOPEN, f"{p}-REOPEN",
          venue="A", rematch=False),
        # 只改一笔在途单的真实撤销点：13:30 撤掉尚无成交的 T-B 整张。
        E("13:30", EventType.ORDER_CANCEL, f"{p}-CANCEL-B",
          target_id="T-B",
          reason="运营台按真实起止处置在途单"),
        # 再开放后 A 场补来买盘：T-A 的剩余 1 手在通行票窗内成交。
        E("13:45", EventType.BID_ADD, f"{p}-BID2",
          bid_id="B-A2", venue="A", symbol=SYMBOL,
          price_cents=P("10.01"), lots=1),
        E("15:00", EventType.CLOSE, f"{p}-END"),
    ]
    return _bind_cancel_order(events)


def _bind_cancel_order(events: list[Event]) -> list[Event]:
    """ORDER_CANCEL 用 target_id 语义定位在途单，回放前解析成真实 order_id。

    预回放只取撤销点之前的事件（含关厅/再开放，不含其后的补盘买盘），
    保证定位到的正是撤销一刻仍在途的那张委托。
    """
    cancel_ev = next(e for e in events if e.type == EventType.ORDER_CANCEL)
    pre = [e for e in events
           if e.ts < cancel_ev.ts and e.type != EventType.ORDER_CANCEL]
    eng = Simulation(pre).run()
    for e in events:
        if e.type == EventType.ORDER_CANCEL:
            target_id = e.payload.get("target_id", "T-B")
            matches = [o for o in eng.desk.orders.values()
                       if o.target_id == target_id and o.is_open]
            if len(matches) != 1:
                raise RuntimeError(
                    f"撤销定位失败：target={target_id} 在途单 {len(matches)} 张"
                )
            e.payload["order_id"] = matches[0].order_id
            e.payload.pop("target_id", None)
    return events


# ============================================================ 反事实一：只缩授权时窗，挂单材料不变
def shrink_pass_events() -> list[Event]:
    p = "S6S"
    events = _common_setup(p)
    # 同一挂单材料（同样的锁、目标、委托、买盘），通行票时窗缩到 10:45。
    events += [
        E("09:40", EventType.ISSUE_PASS, f"{p}-PASS",
          pass_id="PASS-S", venue="A", client_id="R-A", target_id="T-A",
          end_ts=PASS_END, permit_id="PERMIT-OPEN-1"),
        E("10:40", EventType.SHRINK_PASS, f"{p}-SHRINK",
          pass_id="PASS-S", new_end_ts=SHRUNK_END,
          reason="以不变的挂单材料缩掉授权时窗"),
        E("11:00", EventType.HALL_CLOSE, f"{p}-CLOSE",
          venue="A", permit_id="PERMIT-HALT-1",
          announcement_id="ANN-HALF-DAY", contract_id="OPEN-CONTRACT-A"),
        E("13:00", EventType.HALL_REOPEN, f"{p}-REOPEN",
          venue="A", rematch=False),
        # 13:15 的意向落在缩窗之后：T-A 后段被通行票闸门挡住，不能进回放。
        E("13:15", EventType.RUN_TARGET, f"{p}-RUN-A-LATE",
          target_id="T-A", run_id=f"{p}-RA-LATE"),
        # T-B 从未领票，其挂单不受闸门影响，13:45 买盘到达照常补撮合完成。
        E("13:45", EventType.BID_ADD, f"{p}-BID2",
          bid_id="B-A2", venue="A", symbol=SYMBOL,
          price_cents=P("10.00"), lots=2),
        E("15:00", EventType.CLOSE, f"{p}-END"),
    ]
    return events


# ============================================================ 反事实二：可转服务时长迁移到备用场
def transfer_events() -> list[Event]:
    p = "S6T"
    events = _common_setup(p)
    events += [
        E("11:00", EventType.HALL_CLOSE, f"{p}-CLOSE",
          venue="A", permit_id="PERMIT-HALT-1",
          announcement_id="ANN-HALF-DAY", contract_id="OPEN-CONTRACT-A"),
        # 备用场 B 的备用时段 12:30-14:00（早开也不提前占用 A 场节拍）。
        E("12:30", EventType.HALL_REOPEN, f"{p}-B-OPEN",
          venue="B", backup_session=True, end_ts=B_CLOSE,
          session_id="B-BACKUP-1", rematch=False),
        # 尚无成交的 T-B（2 手 NEW）整张可转；T-A 已部分成交，仅余 1 手迁移，
        # 成交的 1 手留在 A 场合约切片里完成分离。
        E("12:35", EventType.TRANSFER_ORDER, f"{p}-TX-A",
          target_id="T-A", to_venue="B", to_session_id="B-BACKUP-1"),
        E("12:36", EventType.TRANSFER_ORDER, f"{p}-TX-B",
          target_id="T-B", to_venue="B", to_session_id="B-BACKUP-1"),
        # B 场备用时段买盘：承接迁移过来的未回余量。
        E("12:40", EventType.BID_ADD, f"{p}-BID-B",
          bid_id="B-B1", venue="B", symbol=SYMBOL,
          price_cents=P("10.00"), lots=3),
        # A 场 13:00 再开放（同一批历史：A 场已无在途单，只剩成交记录）。
        E("13:00", EventType.HALL_REOPEN, f"{p}-A-REOPEN",
          venue="A", rematch=False),
        E("15:00", EventType.CLOSE, f"{p}-END"),
    ]
    return _bind_transfer_orders(events)


def _bind_transfer_orders(events: list[Event]) -> list[Event]:
    """TRANSFER_ORDER 用 target_id 语义定位在途单，回放前解析真实 order_id。

    预回放截至首个迁移事件之前（含 B 场备用时段开放），定位 A 场仍在途的委托。
    """
    first_tx = min(e.ts for e in events if e.type == EventType.TRANSFER_ORDER)
    pre = [e for e in events
           if e.ts < first_tx and e.type != EventType.TRANSFER_ORDER]
    eng = Simulation(pre).run()
    for e in events:
        if e.type == EventType.TRANSFER_ORDER:
            target_id = e.payload["target_id"]
            matches = [o for o in eng.desk.orders.values()
                       if o.target_id == target_id and o.is_open]
            if len(matches) != 1:
                raise RuntimeError(
                    f"迁移定位失败：target={target_id} 在途单 {len(matches)} 张"
                )
            e.payload["order_id"] = matches[0].order_id
            e.payload.pop("target_id", None)
    return events


# ============================================================ 核查视图
def inspect_service_hall(eng: Simulation) -> dict[str, Any]:
    hall = eng.hall
    orders = list(eng.desk.orders.values())
    slices = hall.build_slices(orders, eng.end_ts)
    return {
        "sessions": hall.sessions_view(),
        "closures": [
            {"venue": c.venue, "close_clock": clock(c.close_ts),
             "reopen_clock": clock(c.reopen_ts) if c.reopen_ts else None,
             "permit_id": c.permit_id, "announcement_id": c.announcement_id,
             "contract_id": c.contract_id, "reason": c.reason}
            for c in hall.closures
        ],
        "timeline": hall.timeline_view(),
        "passes": hall.passes_view(),
        "transfers": [
            {"order_id": t.order_id, "new_order_id": t.new_order_id,
             "from_venue": t.from_venue, "to_venue": t.to_venue,
             "lots": t.lots, "clock": clock(t.ts),
             "from_session_id": t.from_session_id,
             "to_session_id": t.to_session_id}
            for t in hall.transfers
        ],
        "service_slices": [
            {"order_id": s.order_id, "client_id": s.client_id,
             "commitment_id": s.commitment_id, "venue": s.venue,
             "session_id": s.session_id, "start_clock": clock(s.start_ts),
             "end_clock": clock(s.end_ts), "seconds": s.seconds,
             "minutes": s.minutes, "lots": s.lots,
             "status_at_end": s.status_at_end}
            for s in slices
        ],
        "duration": hall.duration_by_venue_contract(slices),
        "suspended_seconds": hall.suspended_seconds(orders, eng.end_ts),
        "orders": [
            {"order_id": o.order_id, "target_id": o.target_id,
             "client_id": o.client_id, "venue": o.venue,
             "origin_venue": o.origin_venue, "transfer_of": o.transfer_of,
             "qty": o.qty, "filled": o.filled, "remaining": o.remaining,
             "status": o.status.value, "created_clock": clock(o.created_ts),
             "terminal_clock": clock(o.terminal_ts) if o.terminal_ts else None,
             "commitment_id": o.commitment_id, "lock_id": o.lock_id}
            for o in sorted(orders, key=lambda o: o.order_id)
        ],
        "fills": [
            {"fill_id": f.fill_id, "order_id": f.order_id,
             "target_id": f.target_id, "venue": f.venue,
             "lots": f.lots, "clock": clock(f.ts), "lock_id": f.lock_id}
            for f in eng.desk.fills
        ],
    }


def run_service_scenarios() -> list[tuple[str, str, Simulation, dict[str, Any]]]:
    """独立回放三条服务厅脚本并返回（id、标题、引擎、核查视图）。"""
    builders = [
        ("S6-hall-halfday-retain", "半日缩窗·保留至安全关闭（真实状态跨度切片）",
         service_hall_events),
        ("S6-shrink-pass", "挂单材料不变·只缩授权时窗（谁能完成后段）",
         shrink_pass_events),
        ("S6-transfer-backup", "可转服务时长迁移备用场（部分成交先分离）",
         transfer_events),
    ]
    out = []
    for sid, title, builder in builders:
        eng = Simulation(builder()).run()
        out.append((sid, title, eng, inspect_service_hall(eng)))
    return out

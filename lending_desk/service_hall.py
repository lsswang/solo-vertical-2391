"""交易厅服务时钟：临时关厅 / 再开放 / 通行票（授权时窗）/ 服务时长切片。

与借券核定间、模拟卖单台并列的第三套柜台，只回答一个问题：

    仿真交易厅临时缩短营业后，未还原的挂单该计入哪一期服务时长？

回答方式（全部可从事件原始记录回读，不用收市后的汇总账单代替等待状态）：

1. **专用时钟按真实起止生效**：厅的开放区间由 ``HALL_CLOSE`` / ``HALL_REOPEN``
   事件切出，关厅期间挂单原样保留但不撮合、服务计时暂停；再开放时仍是同一批历史。
2. **委托状态机留痕**：每张委托的挂出、部分成交、撤销、关厅暂停、再开放、
   迁移、备用场再开放都记一条带时刻的 ``TimelineEvent``。
3. **服务时长切片**：把每张委托在途的真实状态跨度与厅开放区间求交，
   按「分场 × 客户合约（承诺）」切成 ``ServiceSlice``；关厅区间被裁掉，
   绝不计入任何一期服务时长。切片按在途手数计，部分成交后剩余手数续切。
4. **通行票（授权时窗）**：先正常发票并验证下一意向能进入纸面回放；
   支持只改一笔在途单的真实撤销点、以不变的挂单材料缩窗，看谁还能完成后段。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from .model import (
    DeskError, HallClosure, HallInterval, OrderStatus, SellOrder, ServicePass,
    ServiceSlice, TimelineEvent, TimelineKind, TransferRecord, clock,
)


class ServiceHall:
    """按真实起止驱动的交易厅服务时钟与服务时长台账。"""

    def __init__(self, venues: tuple[str, ...] = ("V1", "V2"),
                 regular_open: int = 9 * 3600 + 30 * 60,
                 regular_close: int = 15 * 3600,
                 regular_venues: Optional[tuple[str, ...]] = None) -> None:
        self.regular_open = regular_open
        self.regular_close = regular_close
        # 只有常规开放的分场才默认建 REGULAR 段；备用场经 add_backup_session 引入。
        regular_venues = regular_venues or venues
        self.sessions: dict[str, list[HallInterval]] = {
            v: [HallInterval(venue=v, session_id=f"{v}-REGULAR",
                             open_ts=regular_open, close_ts=regular_close,
                             kind="REGULAR")]
            for v in regular_venues
        }
        self.closures: list[HallClosure] = []
        self.timeline: list[TimelineEvent] = []
        self.passes: dict[str, ServicePass] = {}
        self.transfers: list[TransferRecord] = []
        self._seq = 0
        self._suspended: dict[str, list[str]] = {}   # venue -> 暂停中的 order_id

    def _new_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{self._seq:04d}"

    # ============================================================ 开放区间
    def close_hall(self, venue: str, ts: int, *, permit_id: str,
                   announcement_id: str, contract_id: str,
                   reason: str = "") -> HallClosure:
        """临时关厅：把当前开放段在 ts 收口；留痕停开许可/公告/开放合同。"""
        if not self.is_open(venue, ts):
            raise DeskError(
                f"分场 {venue} 在 {clock(ts)} 未开放，不能重复关厅"
            )
        current = self.sessions[venue][-1]
        current.close_ts = ts
        closure = HallClosure(
            venue=venue, close_ts=ts, reopen_ts=None,
            permit_id=permit_id, announcement_id=announcement_id,
            contract_id=contract_id, reason=reason,
        )
        self.closures.append(closure)
        self._suspended.setdefault(venue, [])
        return closure

    def reopen_hall(self, venue: str, reopen_ts: int,
                    closure: Optional[HallClosure] = None,
                    kind: str = "REOPENED") -> HallInterval:
        """再开放：新开一段 session；同一批挂单历史原样保留，只恢复计时。"""
        if self.is_open(venue, reopen_ts):
            raise DeskError(
                f"分场 {venue} 在 {clock(reopen_ts)} 仍开放，不能再开放"
            )
        if closure is not None and closure.reopen_ts is None:
            closure.reopen_ts = reopen_ts
        sid = self._new_id(f"{venue}-SESS")
        interval = HallInterval(
            venue=venue, session_id=sid, open_ts=reopen_ts,
            close_ts=self.regular_close, kind=kind,
        )
        self.sessions[venue].append(interval)
        self._suspended.pop(venue, None)
        return interval

    def add_backup_session(self, venue: str, open_ts: int, close_ts: int,
                           *, session_id: Optional[str] = None) -> HallInterval:
        """登记备用场/备用时段（迁移目标）。"""
        sid = session_id or self._new_id(f"{venue}-BACKUP")
        interval = HallInterval(
            venue=venue, session_id=sid, open_ts=open_ts,
            close_ts=close_ts, kind="BACKUP",
        )
        self.sessions.setdefault(venue, []).append(interval)
        return interval

    def is_open(self, venue: str, ts: int) -> bool:
        """该分场在 ts 是否处于开放服务状态。"""
        return any(s.open_ts <= ts <= s.close_ts for s in self.sessions.get(venue, []))

    def open_intervals(self, venue: str) -> list[tuple[int, int, str]]:
        return [(s.open_ts, s.close_ts, s.session_id)
                for s in self.sessions.get(venue, [])]

    def session_at(self, venue: str, ts: int) -> Optional[HallInterval]:
        for s in self.sessions.get(venue, []):
            if s.open_ts <= ts <= s.close_ts:
                return s
        return None

    # ============================================================ 状态时点
    def record(self, ts: int, kind: TimelineKind, order: SellOrder,
               detail: str = "", lots: int = 0) -> TimelineEvent:
        ev = TimelineEvent(
            ts=ts, kind=kind, order_id=order.order_id, venue=order.venue,
            detail=detail, lots=lots or order.remaining,
        )
        self.timeline.append(ev)
        return ev

    def events_of(self, order_id: str) -> list[TimelineEvent]:
        """回读一张委托（含其迁移续段）的全部真实状态时点。"""
        ids = {order_id}
        for tr in self.transfers:
            if tr.order_id == order_id:
                ids.add(tr.new_order_id)
            if tr.new_order_id == order_id:
                ids.add(tr.order_id)
        return [e for e in self.timeline if e.order_id in ids]

    def suspend_open_orders(self, venue: str, ts: int,
                            orders: list[SellOrder]) -> None:
        """关厅一刻：在场未回委托逐条记暂停时点（委托不撤、不还原、不重写）。"""
        paused = self._suspended.setdefault(venue, [])
        for o in orders:
            if o.venue == venue and o.is_open and o.order_id not in paused:
                self.record(ts, TimelineKind.HALL_SUSPENDED, o,
                            detail="临时关厅：挂单保留，服务计时暂停",
                            lots=o.remaining)
                paused.append(o.order_id)

    def resume_open_orders(self, venue: str, ts: int,
                           orders: list[SellOrder]) -> None:
        """再开放一刻：同一批历史逐条记恢复时点。"""
        for o in orders:
            if o.venue == venue and o.is_open:
                self.record(ts, TimelineKind.HALL_RESUMED, o,
                            detail="再开放：同一批历史恢复服务计时",
                            lots=o.remaining)

    # ============================================================ 通行票（授权时窗）
    def issue_pass(self, *, pass_id: str, venue: str, client_id: str,
                   target_id: str, start_ts: int, end_ts: int, issued_ts: int,
                   permit_id: str = "") -> ServicePass:
        if pass_id in self.passes:
            raise DeskError(f"通行票重复签发: {pass_id}")
        if end_ts <= start_ts:
            raise DeskError("通行票授权时窗必须为正跨度")
        p = ServicePass(
            pass_id=pass_id, venue=venue, client_id=client_id,
            target_id=target_id, start_ts=start_ts, end_ts=end_ts,
            issued_ts=issued_ts, permit_id=permit_id,
        )
        self.passes[pass_id] = p
        return p

    def pass_for(self, target_id: str, venue: str, ts: int) -> Optional[ServicePass]:
        """下一意向进入纸面回放前核验：是否有覆盖该时刻/分场的有效通行票。"""
        for p in self.passes.values():
            if (p.target_id == target_id and p.venue == venue
                    and p.covers(ts)):
                return p
        return None

    def mark_pass_used(self, pass_id: str, order_id: str) -> None:
        p = self.passes.get(pass_id)
        if p is None:
            raise DeskError(f"通行票不存在: {pass_id}")
        p.used_order_ids.append(order_id)

    def shrink_pass(self, pass_id: str, new_end_ts: int, ts: int,
                    reason: str = "") -> ServicePass:
        """以不变的挂单材料缩掉授权时窗：只改时窗右端，挂单本身不动。"""
        p = self.passes.get(pass_id)
        if p is None:
            raise DeskError(f"通行票不存在: {pass_id}")
        if new_end_ts >= p.end_ts:
            raise DeskError("缩窗只能把授权结束时刻提前")
        if new_end_ts < p.start_ts:
            raise DeskError("缩窗后时窗不能短于起点")
        old_end = p.end_ts
        p.end_ts = new_end_ts
        p.status = "SHRUNK"
        p.end_state = "SHRUNK"
        p.shrink_history.append({
            "ts": ts, "clock": clock(ts), "old_end_ts": old_end,
            "old_end_clock": clock(old_end), "new_end_ts": new_end_ts,
            "new_end_clock": clock(new_end_ts), "reason": reason,
        })
        return p

    def expire_passes(self, ts: int) -> list[str]:
        """终点把已过窗的票置为 EXPIRED，返回受影响票号。"""
        out = []
        for p in self.passes.values():
            if p.status in ("ISSUED", "SHRUNK") and ts > p.end_ts:
                p.status = "EXPIRED"
                out.append(p.pass_id)
        return out

    # ============================================================ 迁移
    def transfer_open_order(self, *, order: SellOrder, to_venue: str,
                            ts: int, to_session_id: str,
                            new_order_id: str) -> TransferRecord:
        """把尚无成交（或仅部分成交）的可转服务时长迁到备用场。

        原场单标记 TRANSFERRED 并终结其原场服务；备用场续段复用同一锁券/合约链，
        记 TRANSFERRED + REOPENED 两个时点，历史不重写。
        """
        if not order.is_open:
            raise DeskError(
                f"委托 {order.order_id} 已终结，无可转服务时长"
            )
        if order.remaining <= 0:
            raise DeskError(f"委托 {order.order_id} 无在途余量可迁移")
        from_session = self.session_at(order.venue, ts)
        rec = TransferRecord(
            order_id=order.order_id, from_venue=order.venue,
            to_venue=to_venue, lots=order.remaining, ts=ts,
            from_session_id=from_session.session_id if from_session else "",
            to_session_id=to_session_id, new_order_id=new_order_id,
        )
        self.transfers.append(rec)
        order.transfers.append(rec)
        order.status = OrderStatus.TRANSFERRED
        order.terminal_ts = ts
        self.record(ts, TimelineKind.TRANSFERRED, order,
                    detail=f"可转服务时长 {order.remaining} 手迁向 {to_venue}",
                    lots=order.remaining)
        return rec

    def record_reopen(self, ts: int, new_order: SellOrder,
                      transfer: TransferRecord) -> None:
        """备用场续段再开放时点。"""
        self.record(ts, TimelineKind.REOPENED, new_order,
                    detail=(f"原场 {transfer.from_venue} 委托 {transfer.order_id} "
                            f"的续段在 {new_order.venue} 再开放"),
                    lots=new_order.remaining)

    # ============================================================ 服务时长切片
    def _intersect_open(self, venue: str, start: int,
                        end: int) -> list[tuple[int, int, str]]:
        """把 [start, end] 与该分场开放区间求交（关厅部分被裁掉）。"""
        out = []
        for o0, o1, sid in self.open_intervals(venue):
            lo, hi = max(start, o0), min(end, o1)
            if hi > lo:
                out.append((lo, hi, sid))
        return out

    def build_slices(self, orders: list[SellOrder], end_ts: int) -> list[ServiceSlice]:
        """按分场 × 客户合约切出每张委托的真实开放服务时长切片。

        切片来源是委托状态机的原始时点（挂出/部分成交/撤销/迁移/再开放/终点），
        不是收市后的汇总账单；关厅区间经 ``_intersect_open`` 自动裁掉。
        """
        slices: list[ServiceSlice] = []
        order_map = {o.order_id: o for o in orders}

        # 部分成交点：把一张单的在途跨度按剩余手数切成多段。
        def partial_points(oid: str) -> list[tuple[int, int]]:
            pts = [(e.ts, e.lots) for e in self.timeline
                   if e.order_id == oid
                   and e.kind == TimelineKind.PARTIAL_FILL]
            return sorted(pts)

        for o in sorted(orders, key=lambda x: x.order_id):
            span_end = o.terminal_ts or end_ts
            # 该单在各时点之后的在途手数：发单时 qty，每次部分成交后扣减。
            cuts = [(o.created_ts, o.qty)] + partial_points(o.order_id)
            for idx, (seg_start, lots) in enumerate(cuts):
                seg_end = cuts[idx + 1][0] if idx + 1 < len(cuts) else span_end
                if seg_end <= seg_start or lots <= 0:
                    continue
                for lo, hi, sid in self._intersect_open(o.venue, seg_start, seg_end):
                    slices.append(ServiceSlice(
                        order_id=o.order_id, target_id=o.target_id,
                        client_id=o.client_id, commitment_id=o.commitment_id,
                        venue=o.venue, session_id=sid, start_ts=lo, end_ts=hi,
                        lots=lots, status_at_end=o.status.value,
                        seconds=hi - lo,
                    ))
        slices.sort(key=lambda s: (s.client_id, s.commitment_id, s.venue,
                                   s.start_ts, s.order_id))
        return slices

    def duration_by_venue_contract(self, slices: list[ServiceSlice]) -> dict[str, Any]:
        """汇总：按分场 × 客户合约的实际服务时长（秒）与手·秒，及关厅被裁时长。"""
        groups: dict[tuple, dict[str, Any]] = {}
        for s in slices:
            key = (s.venue, s.commitment_id)
            g = groups.setdefault(key, {
                "venue": s.venue, "commitment_id": s.commitment_id,
                "client_id": s.client_id, "open_seconds": 0,
                "lot_seconds": 0, "slices": 0, "order_ids": set(),
            })
            g["open_seconds"] += s.seconds
            g["lot_seconds"] += s.seconds * s.lots
            g["slices"] += 1
            g["order_ids"].add(s.order_id)
        rows = []
        for g in groups.values():
            rows.append({
                **{k: v for k, v in g.items() if k != "order_ids"},
                "open_minutes": g["open_seconds"] // 60,
                "order_ids": sorted(g["order_ids"]),
            })
        return {"by_venue_contract": sorted(
                    rows, key=lambda r: (r["venue"], r["commitment_id"])),
                "total_open_seconds": sum(r["open_seconds"] for r in rows)}

    def suspended_seconds(self, orders: list[SellOrder], end_ts: int) -> int:
        """在途挂单落在关厅区间、被裁掉不计费的等待秒数。

        口径：只统计真正跨越了关厅区间的挂单（有关厅暂停时点者）；
        迁移续段在备用场单独计时，原场单在迁移点即终结，不重复计等待。
        """
        suspended_orders = {
            e.order_id for e in self.timeline
            if e.kind == TimelineKind.HALL_SUSPENDED
        }
        total = 0
        for o in orders:
            if o.order_id not in suspended_orders:
                continue
            span_end = o.terminal_ts or end_ts
            open_secs = sum(
                hi - lo for lo, hi, _ in self._intersect_open(
                    o.venue, o.created_ts, span_end)
            )
            total += max(0, span_end - o.created_ts) - open_secs
        return total

    # ============================================================ 回读视图
    def timeline_view(self) -> list[dict[str, Any]]:
        return [
            {"ts": e.ts, "clock": clock(e.ts), "kind": e.kind.value,
             "order_id": e.order_id, "venue": e.venue, "lots": e.lots,
             "detail": e.detail}
            for e in self.timeline
        ]

    def sessions_view(self) -> list[dict[str, Any]]:
        out = []
        for venue, sess in self.sessions.items():
            for s in sess:
                out.append({
                    "venue": venue, "session_id": s.session_id, "kind": s.kind,
                    "open_ts": s.open_ts, "open_clock": clock(s.open_ts),
                    "close_ts": s.close_ts, "close_clock": clock(s.close_ts),
                    "open_seconds": s.close_ts - s.open_ts,
                })
        return sorted(out, key=lambda r: (r["venue"], r["open_ts"]))

    def passes_view(self) -> list[dict[str, Any]]:
        return [
            {"pass_id": p.pass_id, "venue": p.venue, "client_id": p.client_id,
             "target_id": p.target_id, "issued_clock": clock(p.issued_ts),
             "start_clock": clock(p.start_ts), "end_clock": clock(p.end_ts),
             "status": p.status, "end_state": p.end_state,
             "permit_id": p.permit_id,
             "used_order_ids": list(p.used_order_ids),
             "shrink_history": list(p.shrink_history)}
            for p in sorted(self.passes.values(), key=lambda p: p.pass_id)
        ]

"""模拟卖单台：持有策略目标与冻结时刻，据已核锁券证据发整手限价纸面卖单。

关键语义：
- 发单量 = min(目标剩余敞口, 已核可用锁量)，绝不使用参考报价；
- 一段锁按 FIFO 分配；一段锁可按场所买盘深度拆成多张场所子单，
  但每张子单都绑定同一 lock_id，券源链可逐笔回溯；
- IOC 单即时撮合，未成交部分立即撤单并把预留锁量释放回核定间；
- DAY 单未成交部分继续挂簿，作为「发出未回的委托」持续占用锁量，
  后续买盘到达时可再次撮合；
- 同一目标可被重复执行（复办）：已落地成交从目标需求中扣减，
  释放回来的锁段只有在原预留终结后才能被再次分配，杜绝重复支撑。
"""

from __future__ import annotations

from typing import Optional

from .ledger import LendingRoom
from .market import Market
from .model import (
    DeskError, Fill, OrderStatus, RunRecord, SellOrder, Target,
    TimelineKind, TransferRecord, clock,
)


class ExecutionDesk:
    def __init__(self, room: LendingRoom, market: Market,
                 hall: Optional["ServiceHall"] = None) -> None:
        self.room = room
        self.market = market
        self.hall = hall
        self.targets: dict[str, Target] = {}
        self.orders: dict[str, SellOrder] = {}
        self.fills: list[Fill] = []
        self.runs: list[RunRecord] = []
        self._counters: dict[str, int] = {}
        self._run_seq = 0

    def new_id(self, prefix: str) -> str:
        self._counters[prefix] = self._counters.get(prefix, 0) + 1
        return f"{prefix}-{self._counters[prefix]:04d}"

    def new_batch_label(self) -> str:
        self._run_seq += 1
        return f"DISP-{self._run_seq:04d}"

    # ------------------------------------------------------------ 目标
    def add_target(self, t: Target) -> None:
        if t.target_id in self.targets:
            raise DeskError(f"目标重复登记: {t.target_id}")
        if t.desired_lots <= 0:
            raise DeskError(f"目标卖空手数必须为正: {t.target_id}")
        if not t.venues:
            raise DeskError(f"目标未配置场所: {t.target_id}")
        if not t.short_allowed:
            raise DeskError(
                f"目标 {t.target_id} 的标的 {t.symbol} 不在客户 {t.client_id} "
                "的允许卖空名单内，拒绝登记"
            )
        self.targets[t.target_id] = t

    def filled_for_target(self, target_id: str) -> int:
        return sum(f.lots for f in self.fills if f.target_id == target_id)

    def intention_remaining(self, target_id: str) -> int:
        """目标层面尚未落地的短仓意向（含已发未回委托与根本无券的部分）。"""
        t = self.targets[target_id]
        return max(0, t.desired_lots - self.filled_for_target(target_id))

    # ------------------------------------------------------------ 路由
    def route(self, t: Target, qty: int, ts: int) -> list[tuple[str, int]]:
        """把 qty 手按各场所当前合格买盘深度分配；不足余量挂优先场所。"""
        plan: list[tuple[str, int]] = []
        rem = qty
        for venue_id in t.venues:
            depth = self.market.eligible_depth(
                venue_id, t.symbol, t.limit_cents, ts
            )
            take = min(rem, depth)
            if take > 0:
                plan.append((venue_id, take))
                rem -= take
        if rem > 0:
            plan.append((t.venues[0], rem))
        # 合并同场所相邻分配（理论上不会重复，保险起见）。
        merged: dict[str, int] = {}
        order: list[str] = []
        for v, q in plan:
            if v not in merged:
                order.append(v)
                merged[v] = 0
            merged[v] += q
        return [(v, merged[v]) for v in order]

    # ------------------------------------------------------------ 下单
    def _make_order(
        self, *, target: Target, lock, venue: str, qty: int,
        ts: int, run_id: str,
    ) -> SellOrder:
        return SellOrder(
            order_id=self.new_id("O"),
            target_id=target.target_id,
            run_id=run_id,
            client_id=target.client_id,
            symbol=target.symbol,
            lock_id=lock.lock_id,
            commitment_id=lock.commitment_id,
            lender_id=lock.lender_id,
            alias_id=lock.alias_id,
            batch_id=lock.batch_id,
            venue=venue,
            limit_cents=target.limit_cents,
            qty=qty,
            tif=target.tif,
            created_ts=ts,
            note=f"限价 {target.limit_cents / 100:.2f} 元/股",
            origin_venue=venue,
        )

    def _hall_open(self, venue: str, ts: int) -> bool:
        return self.hall is None or self.hall.is_open(venue, ts)

    def _submit(self, order: SellOrder, lock, ts: int, rec: RunRecord) -> list[Fill]:
        # 1) 先占用已核锁段（超分直接抛错，回放立即失败）。
        self.room.reserve_at(lock, order.qty, ts, order.order_id)
        self.orders[order.order_id] = order
        if self.hall is not None:
            self.hall.record(ts, TimelineKind.SUBMITTED, order,
                             detail="委托已挂出并占用锁券，进入纸面回放",
                             lots=order.qty)
        if self.hall is not None:
            gate = self.hall.pass_for(order.target_id, order.venue, ts)
            if gate is None:
                # 通行票按目标发放、可跨该目标配置的任一分场使用。
                gate = next(
                    (p for p in self.hall.passes.values()
                     if p.target_id == order.target_id and p.covers(ts)),
                    None,
                )
            if gate is not None and order.order_id not in gate.used_order_ids:
                self.hall.mark_pass_used(gate.pass_id, order.order_id)

        # 2) 即时撮合（关厅期间不撮合：挂单保留，等再开放后由补撮合接手）。
        new_fills: list[Fill] = []
        if self._hall_open(order.venue, ts):
            new_fills = self._match_and_settle(order, lock, ts)

        # 3) 订单终结与未用锁释放。
        if order.remaining == 0:
            order.status = OrderStatus.FILLED
            order.terminal_ts = ts
            if self.hall is not None:
                self.hall.record(ts, TimelineKind.FILLED, order,
                                 detail="全部成交", lots=0)
        elif order.tif == "IOC":
            # 关厅期间 IOC 同样不允许在关闭场撮合；未成交即撤并释放。
            order.status = OrderStatus.CANCELLED
            order.terminal_ts = ts
            self.room.release(lock, order.remaining)
            if self.hall is not None:
                self.hall.record(
                    ts, TimelineKind.CANCELLED, order,
                    detail="IOC 未成交即时撤销（真实撤销点）",
                    lots=order.qty - order.filled,
                )
        else:
            order.status = OrderStatus.PARTIAL if order.filled > 0 else OrderStatus.NEW
        return new_fills

    def _match_and_settle(self, order: SellOrder, lock, ts: int) -> list[Fill]:
        """在当前开放场对一张在途卖单撮合，并把成交/部分成交时点写入状态机。"""
        matches = self.market.match_sell(order, ts)
        new_fills: list[Fill] = []
        for m in matches:
            f = Fill(
                fill_id=self.new_id("F"),
                order_id=order.order_id,
                target_id=order.target_id,
                run_id=order.run_id,
                client_id=order.client_id,
                symbol=order.symbol,
                venue=order.venue,
                bid_id=m.bid.bid_id,
                lock_id=lock.lock_id,
                commitment_id=lock.commitment_id,
                lender_id=lock.lender_id,
                alias_id=lock.alias_id,
                batch_id=lock.batch_id,
                price_cents=m.bid.price_cents,
                lots=m.lots,
                ts=ts,
            )
            self.fills.append(f)
            new_fills.append(f)
            order.filled += m.lots
            order.fill_ids.append(f.fill_id)
            # 成交把预留转为覆盖。
            self.room.settle_fill(lock, m.lots)
        if self.hall is not None and matches:
            kind = (TimelineKind.FILLED if order.remaining == 0
                    else TimelineKind.PARTIAL_FILL)
            self.hall.record(
                ts, kind, order,
                detail=("全部成交" if order.remaining == 0
                        else f"部分成交 {sum(m.lots for m in matches)} 手，剩余续挂"),
                lots=order.remaining,
            )
        return new_fills

    def rematch_venue(self, venue_id: str, symbol: str, ts: int) -> list[Fill]:
        """新买盘到达后，对该场所上的 DAY 在途卖单补撮合（关厅期间暂停）。"""
        if self.hall is not None and not self.hall.is_open(venue_id, ts):
            return []
        produced: list[Fill] = []
        open_orders = [
            o for o in self.orders.values()
            if o.venue == venue_id and o.symbol == symbol and o.is_open
            and o.created_ts <= ts
        ]
        open_orders.sort(key=lambda o: (o.created_ts, o.order_id))
        for order in open_orders:
            lock = self.room.locks[order.lock_id]
            # FILLED/PARTIAL_FILL 时点已在 _match_and_settle 记录，这里只收口订单状态。
            produced.extend(self._match_and_settle(order, lock, ts))
            if order.remaining == 0:
                order.status = OrderStatus.FILLED
                order.terminal_ts = ts
            elif order.filled > 0:
                order.status = OrderStatus.PARTIAL
        return produced

    # ------------------------------------------------------------ 服务厅操作
    def cancel_open_order(self, order_id: str, ts: int,
                          reason: str = "") -> SellOrder:
        """只改一笔在途单的真实撤销点：未成交余量撤销并把预留锁量释放回池。"""
        order = self.orders.get(order_id)
        if order is None:
            raise DeskError(f"撤销目标委托不存在: {order_id}")
        if not order.is_open:
            raise DeskError(
                f"委托 {order_id} 已终结（{order.status.value}），不能再撤销"
            )
        lock = self.room.locks[order.lock_id]
        remaining = order.remaining
        order.status = OrderStatus.CANCELLED
        order.terminal_ts = ts
        self.room.release(lock, remaining)
        if self.hall is not None:
            self.hall.record(
                ts, TimelineKind.CANCELLED, order,
                detail=f"运营台真实撤销点（{reason or '未注明'}），释放 {remaining} 手预留",
                lots=remaining,
            )
        return order

    def transfer_order(self, order_id: str, to_venue: str, ts: int,
                       to_session_id: str) -> SellOrder:
        """把一张在途单的可转服务时长迁到备用场，返回备用场续段委托。

        原场单置 TRANSFERRED（其原场服务到此终结），续段复用同一锁券/承诺/批次链，
        剩余手数仍由同一锁段预留，不发生双重预留；迁移与再开放各留一个真实时点。
        """
        if self.hall is None:
            raise DeskError("未启用服务大厅，不能迁移委托")
        order = self.orders.get(order_id)
        if order is None:
            raise DeskError(f"迁移目标委托不存在: {order_id}")
        if not order.is_open:
            raise DeskError(f"委托 {order_id} 已终结，无可转服务时长")
        new_id = self.new_id("O")
        transfer = self.hall.transfer_open_order(
            order=order, to_venue=to_venue, ts=ts,
            to_session_id=to_session_id, new_order_id=new_id,
        )
        lock = self.room.locks[order.lock_id]
        cont = SellOrder(
            order_id=new_id, target_id=order.target_id, run_id=order.run_id,
            client_id=order.client_id, symbol=order.symbol,
            lock_id=order.lock_id, commitment_id=order.commitment_id,
            lender_id=order.lender_id, alias_id=order.alias_id,
            batch_id=order.batch_id, venue=to_venue,
            limit_cents=order.limit_cents, qty=order.remaining,
            tif=order.tif, created_ts=ts, status=OrderStatus.REOPENED,
            note=f"由 {order_id} 迁移的备用场续段", origin_venue=order.origin_venue,
            transfer_of=order.order_id,
        )
        cont.filled = 0
        self.orders[new_id] = cont
        # 预留仍挂在同一锁段上：原单已不再 is_open，续段接棒，锁量不重复占用。
        self.hall.record_reopen(ts, cont, transfer)
        return cont

    def rematch_after_reopen(self, venue_id: str, ts: int) -> list[Fill]:
        """再开放后对该场全部在途委托补撮合（含备用场迁移续段）。"""
        produced: list[Fill] = []
        open_orders = [
            o for o in self.orders.values()
            if o.venue == venue_id and o.is_open and o.created_ts <= ts
        ]
        open_orders.sort(key=lambda o: (o.created_ts, o.order_id))
        for order in open_orders:
            lock = self.room.locks[order.lock_id]
            # FILLED/PARTIAL_FILL 时点已在 _match_and_settle 记录，这里只收口订单状态。
            produced.extend(self._match_and_settle(order, lock, ts))
            if order.remaining == 0:
                order.status = OrderStatus.FILLED
                order.terminal_ts = ts
            elif order.filled > 0:
                order.status = OrderStatus.PARTIAL
        return produced

    # ------------------------------------------------------------ 策略执行
    def run_target(
        self,
        target_id: str,
        ts: int,
        run_id: Optional[str] = None,
        policy: str = "segmented",
        cause: str = "RUN_TARGET",
    ) -> RunRecord:
        target = self.targets.get(target_id)
        if target is None:
            raise DeskError(f"目标不存在: {target_id}")
        label = run_id or self.new_batch_label()
        rec = RunRecord(
            run_id=label, target_id=target_id, ts=ts, kind=cause, status="EXECUTED",
        )
        self.runs.append(rec)

        if ts < target.freeze_at:
            rec.status = "BEFORE_FREEZE"
            rec.message = f"当前 {clock(ts)} 早于冻结时刻 {clock(target.freeze_at)}，目标未生效"
            return rec

        already = self.filled_for_target(target_id)
        want = target.desired_lots - already
        if want <= 0:
            rec.status = "TARGET_DONE"
            rec.message = f"目标 {target_id} 已成交 {already} 手，敞口达成，不再发单"
            return rec

        # 服务厅通行票闸门：仅当该目标领过占用时段通行票时才校验授权时窗。
        # 先于锁量判断——缩窗后即使锁仍在途，窗外意向也不能进入纸面回放。
        if self.hall is not None and any(
            p.target_id == target_id for p in self.hall.passes.values()
        ):
            gate_venue = next(
                (v for v in target.venues
                 if self.hall.pass_for(target_id, v, ts) is not None),
                None,
            )
            if gate_venue is None:
                rec.status = "PASS_WINDOW_CLOSED"
                rec.message = (
                    f"授权时窗已在 {clock(ts)} 前关闭（通行票缩窗/到期），"
                    "挂单材料不变但后段意向不能再进入纸面回放"
                )
                return rec

        segs = self.room.segments_for(target.client_id, target.symbol, ts)
        avail_total = sum(l.uncovered_at(ts) for l in segs)
        if avail_total <= 0:
            rec.status = "NO_LOCK"
            rec.message = (
                f"目标尚缺 {want} 手，但已核可调用锁量为 0"
                "（报价参考量不计入），不发纸面卖单"
            )
            return rec

        if policy == "exclusive" and avail_total < want:
            rec.status = "WAITING_EXCLUSIVE"
            rec.message = (
                f"独占足额策略：目标尚缺 {want} 手，已核可用仅 {avail_total} 手，"
                "暂不接受卖出，继续等锁券足额"
            )
            return rec

        callable_lots = min(want, avail_total)
        rec.message = (
            f"目标尚缺 {want} 手；按已核锁证据可发 {callable_lots} 手"
            f"（可用锁 {avail_total} 手，策略={policy}，TIF={target.tif}）"
        )

        # 按 FIFO 锁段切分本次发单量。
        seg_plans: list[tuple] = []
        left = callable_lots
        for lock in segs:
            if left <= 0:
                break
            take = min(left, lock.uncovered_at(ts))
            if take > 0:
                seg_plans.append((lock, take))
                left -= take

        for lock, lots in seg_plans:
            rec.allocated.append({
                "lock_id": lock.lock_id,
                "commitment_id": lock.commitment_id,
                "lender_id": lock.lender_id,
                "alias_id": lock.alias_id,
                "batch_id": lock.batch_id,
                "client_id": lock.client_id,
                "lots": lots,
            })
            for venue_id, vqty in self.route(target, lots, ts):
                order = self._make_order(
                    target=target, lock=lock, venue=venue_id, qty=vqty,
                    ts=ts, run_id=label,
                )
                rec.order_ids.append(order.order_id)
                self._submit(order, lock, ts, rec)

        rec.filled_lots = sum(
            self.orders[oid].filled for oid in rec.order_ids
        )
        rec.released_lots = sum(
            o.qty - o.filled
            for oid in rec.order_ids
            if (o := self.orders[oid]).status == OrderStatus.CANCELLED
        )
        if rec.filled_lots == 0:
            rec.status = "NO_FILL"
        elif rec.filled_lots < callable_lots:
            rec.status = "PARTIAL_FILL"
        else:
            rec.status = "FILLED"
        return rec

    def dispatch_waiting(
        self,
        ts: int,
        label: Optional[str] = None,
        policy: str = "segmented",
        cause: str = "DISPATCH",
    ) -> list[RunRecord]:
        """按优先级/登记顺序扫描所有目标，逐组按当前已确认锁量分段发单。"""
        batch = label or self.new_batch_label()
        targets = sorted(
            self.targets.values(),
            key=lambda t: (t.priority, t.registered_ts, t.target_id),
        )
        records: list[RunRecord] = []
        for t in targets:
            if ts < t.freeze_at:
                continue
            rec = self.run_target(
                t.target_id, ts,
                run_id=f"{batch}:{t.target_id}",
                policy=policy, cause=cause,
            )
            records.append(rec)
        return records

    # ------------------------------------------------------------ 汇总
    def target_summaries(self) -> list[dict]:
        out = []
        for t in sorted(self.targets.values(), key=lambda x: x.target_id):
            fills = [f for f in self.fills if f.target_id == t.target_id]
            open_orders = [
                o for o in self.orders.values()
                if o.target_id == t.target_id and o.is_open
            ]
            out.append({
                "target_id": t.target_id,
                "name": t.name,
                "client_id": t.client_id,
                "symbol": t.symbol,
                "short_allowed": t.short_allowed,
                "desired_lots": t.desired_lots,
                "limit_cents": t.limit_cents,
                "limit_price": f"{t.limit_cents / 100:.2f}",
                "freeze_at": t.freeze_at,
                "freeze_clock": clock(t.freeze_at),
                "tif": t.tif,
                "venues": t.venues,
                "filled_lots": sum(f.lots for f in fills),
                "fill_ids": [f.fill_id for f in fills],
                "intention_remaining_lots": self.intention_remaining(t.target_id),
                "open_order_lots": sum(o.remaining for o in open_orders),
                "open_order_ids": [o.order_id for o in open_orders],
            })
        return out

"""本地整段回放引擎：把事件脚本逐条应用，逐步审计券源不变量。

一次 ``Simulation(events).run()`` 就是一次完整本地回放；
``run_scenario`` 会独立回放两遍并比对状态摘要，验证确定性，
再用审计器从订单/成交原始记录独立重算券源覆盖，
核「同一次券源不能重复支撑落地成交及发出未回的委托」。
"""

from __future__ import annotations

import dataclasses
import json
from typing import Any, Optional

from .desk import ExecutionDesk
from .ledger import LendingRoom
from .market import Market
from .model import (
    Bid, Event, EventType, Fill, OrderStatus, Quote, Target, clock, yuan,
)


def to_jsonable(obj: Any) -> Any:
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {k: to_jsonable(v) for k, v in dataclasses.asdict(obj).items()}
    if isinstance(obj, dict):
        return {str(k): to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [to_jsonable(v) for v in obj]
    if hasattr(obj, "value"):  # Enum
        return obj.value
    return obj


def state_digest(eng: "Simulation") -> str:
    payload = {
        "locks": [to_jsonable(l) for l in eng.room.locks.values()],
        "batches": [to_jsonable(b) for b in eng.room.batches.values()],
        "quotes": [to_jsonable(q) for q in eng.room.quotes.values()],
        "orders": [to_jsonable(o) for o in eng.desk.orders.values()],
        "fills": [to_jsonable(f) for f in eng.desk.fills],
        "runs": [to_jsonable(r) for r in eng.desk.runs],
        "targets": [to_jsonable(t) for t in eng.desk.targets.values()],
        "bids": [
            to_jsonable(b)
            for v in eng.market.venues.values() for b in v.bids.values()
        ],
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)


class Auditor:
    """从当前状态 + 原始订单/成交记录独立核验券源覆盖。"""

    @staticmethod
    def audit(eng: "Simulation", ts: int) -> list[str]:
        problems: list[str] = []
        room, desk = eng.room, eng.desk

        landed: dict[str, int] = {}
        for f in desk.fills:
            landed[f.lock_id] = landed.get(f.lock_id, 0) + f.lots
            if f.lots <= 0:
                problems.append(f"成交 {f.fill_id} 手数非正")
            if f.lock_id not in room.locks:
                problems.append(f"成交 {f.fill_id} 引用了不存在的锁段 {f.lock_id}")

        outstanding: dict[str, int] = {}
        for o in desk.orders.values():
            if o.lock_id not in room.locks:
                problems.append(f"订单 {o.order_id} 引用不存在的锁段 {o.lock_id}")
                continue
            if o.qty <= 0:
                problems.append(f"订单 {o.order_id} 数量非正")
            if o.filled > o.qty:
                problems.append(f"订单 {o.order_id} 成交超过委托量")
            if o.is_open:
                outstanding[o.lock_id] = outstanding.get(o.lock_id, 0) + o.remaining

        for lid, lock in room.locks.items():
            active = lock.active_at(ts)
            if lock.filled != landed.get(lid, 0):
                problems.append(
                    f"锁段 {lid} 台账成交 {lock.filled} 与成交记录重算 "
                    f"{landed.get(lid, 0)} 不一致"
                )
            if lock.reserved != outstanding.get(lid, 0):
                problems.append(
                    f"锁段 {lid} 台账预留 {lock.reserved} 与在途订单重算 "
                    f"{outstanding.get(lid, 0)} 不一致"
                )
            covered = lock.filled + lock.reserved
            if covered > active:
                problems.append(
                    f"券源重复/超分：锁段 {lid} 有效 {active} 手，"
                    f"成交覆盖 {lock.filled} + 在途预留 {lock.reserved} = {covered}"
                )
            if lock.filled > lock.lots:
                problems.append(f"锁段 {lid} 累计成交超过确认量")
            for r in lock.recalls:
                if r.lots > lock.lots:
                    problems.append(f"锁段 {lid} 收回量超过确认量")

        # 报价参考量永远不得出现在订单/成交的来源链里（订单只可能引用 Lock）。
        quote_ids = set(room.quotes)
        for o in desk.orders.values():
            if o.commitment_id in quote_ids and o.lock_id not in room.locks:
                problems.append(f"订单 {o.order_id} 疑似直接使用报价承诺")
        return problems

    @staticmethod
    def source_report(eng: "Simulation", ts: int) -> dict[str, Any]:
        """逐锁段给出券源去向：落地成交 / 在途未回 / 已释放 / 收回。"""
        desk, room = eng.desk, eng.room
        landed: dict[str, list[dict]] = {}
        for f in desk.fills:
            landed.setdefault(f.lock_id, []).append({
                "fill_id": f.fill_id, "order_id": f.order_id,
                "target_id": f.target_id, "client_id": f.client_id,
                "venue": f.venue, "bid_id": f.bid_id,
                "price": yuan(f.price_cents), "lots": f.lots,
                "ts": f.ts, "clock": clock(f.ts),
            })
        open_orders: dict[str, list[dict]] = {}
        released: dict[str, int] = {}
        for o in desk.orders.values():
            if o.is_open:
                open_orders.setdefault(o.lock_id, []).append({
                    "order_id": o.order_id, "target_id": o.target_id,
                    "client_id": o.client_id, "venue": o.venue,
                    "limit": yuan(o.limit_cents), "qty": o.qty,
                    "filled": o.filled, "remaining": o.remaining,
                    "status": o.status.value, "created_clock": clock(o.created_ts),
                })
            if o.status == OrderStatus.CANCELLED:
                released[o.lock_id] = released.get(o.lock_id, 0) + (o.qty - o.filled)
        rows = []
        for lid, l in sorted(room.locks.items()):
            rows.append({
                "lock_id": lid,
                "commitment_id": l.commitment_id,
                "lender_id": l.lender_id,
                "alias_id": l.alias_id,
                "batch_id": l.batch_id,
                "symbol": l.symbol,
                "client_id": l.client_id,
                "confirmed_lots": l.lots,
                "recalled_lots": l.recalled_at(ts),
                "active_lots": l.active_at(ts),
                "landed_lots": l.filled,
                "open_reserved_lots": l.reserved,
                "released_lots": released.get(lid, 0),
                "uncovered_available_lots": l.uncovered_at(ts),
                "fills": landed.get(lid, []),
                "open_orders": open_orders.get(lid, []),
                "no_double_support": l.filled + l.reserved <= l.active_at(ts),
            })
        return {
            "end_ts": ts, "end_clock": clock(ts),
            "locks": rows,
            "total_confirmed_lots": sum(l.lots for l in room.locks.values()),
            "total_recalled_lots": sum(l.recalled_at(ts) for l in room.locks.values()),
            "total_landed_lots": sum(f.lots for f in desk.fills),
            "total_open_reserved_lots": sum(
                o.remaining for o in desk.orders.values() if o.is_open
            ),
            "all_no_double_support": all(r["no_double_support"] for r in rows),
        }


class Simulation:
    """事件脚本 -> 状态。可重复构造以做独立回放比对。"""

    def __init__(self, events: list[Event], policy: str = "segmented",
                 venues: tuple[str, ...] = ("V1", "V2")) -> None:
        self.events = sorted(events, key=lambda e: e.ts)  # 稳定排序保留同刻 authored 顺序
        self.policy = policy
        self.room = LendingRoom()
        self.market = Market(venues)
        self.desk = ExecutionDesk(self.room, self.market)
        self.step_audits: list[dict[str, Any]] = []
        self.violations: list[str] = []
        self.end_ts = 0
        self.sequence: list[dict[str, Any]] = []

    def run(self) -> "Simulation":
        for idx, ev in enumerate(self.events, start=1):
            self.end_ts = max(self.end_ts, ev.ts)
            before_orders = set(self.desk.orders)
            before_fill_ids = {f.fill_id for f in self.desk.fills}
            before_runs = len(self.desk.runs)
            self._apply(ev)
            problems = Auditor.audit(self, ev.ts)
            new_orders = [
                o.order_id for o in self.desk.orders.values() if o.order_id not in before_orders
            ]
            new_fills = [
                f.fill_id for f in self.desk.fills if f.fill_id not in before_fill_ids
            ]
            new_runs = [r.run_id for r in self.desk.runs[before_runs:]]
            self.step_audits.append({
                "seq": idx, "eid": ev.eid, "ts": ev.ts, "clock": clock(ev.ts),
                "type": ev.type.value, "problems": problems,
                "new_orders": new_orders, "new_fills": new_fills, "new_runs": new_runs,
            })
            if problems:
                self.violations.extend(
                    f"[{ev.eid or ev.type.value}@{clock(ev.ts)}] {p}" for p in problems
                )
        # 终点再按最后时刻审计一次（CLOSE 或最后事件时刻）。
        final_problems = Auditor.audit(self, self.end_ts)
        if final_problems:
            self.violations.extend(f"[END@{clock(self.end_ts)}] {p}" for p in final_problems)
        return self

    # ------------------------------------------------------------ 事件分发
    def _apply(self, ev: Event) -> None:
        p = ev.payload
        et = ev.type
        if et == EventType.QUOTE:
            self.room.add_quote(Quote(
                commitment_id=p["commitment_id"], lender_id=p["lender_id"],
                alias_id=p["alias_id"], batch_id=p["batch_id"], symbol=p["symbol"],
                client_id=p["client_id"], ref_lots=p["ref_lots"], ts=ev.ts,
                valid_until=p["valid_until"], note=p.get("note", ""),
            ))
        elif et == EventType.CONFIRM:
            lock = self.room.confirm_lock(
                lock_id=p["lock_id"], commitment_id=p["commitment_id"],
                confirm_id=p["confirm_id"], lender_id=p["lender_id"],
                alias_id=p["alias_id"], batch_id=p["batch_id"], symbol=p["symbol"],
                client_id=p["client_id"], lots=p["lots"], ts=ev.ts,
                valid_until=p["valid_until"],
            )
            if p.get("dispatch", True):
                label = p.get("label") or f"AUTO-{lock.lock_id}"
                self.desk.dispatch_waiting(
                    ev.ts, label=label, policy=p.get("policy", self.policy),
                    cause="CONFIRM_LOCK",
                )
        elif et == EventType.RECALL:
            self.room.recall(
                p["lock_id"], p["lots"], ev.ts, p.get("reason", ""),
            )
        elif et == EventType.BID_ADD:
            bid = Bid(
                bid_id=p["bid_id"], venue=p["venue"], symbol=p["symbol"],
                price_cents=p["price_cents"], lots=p["lots"], arrive_ts=ev.ts,
                cancel_at=p.get("cancel_at"),
            )
            self.market.add_bid(bid)
            self.desk.rematch_venue(p["venue"], p["symbol"], ev.ts)
        elif et == EventType.BID_CANCEL:
            self.market.cancel_bid(p["bid_id"], ev.ts)
        elif et == EventType.REGISTER_TARGET:
            self.desk.add_target(Target(
                target_id=p["target_id"], client_id=p["client_id"], symbol=p["symbol"],
                desired_lots=p["desired_lots"], limit_cents=p["limit_cents"],
                freeze_at=p["freeze_at"], tif=p.get("tif", "IOC"),
                venues=p.get("venues", ["V1", "V2"]),
                priority=p.get("priority", 10), registered_ts=ev.ts,
                name=p.get("name", ""), short_allowed=p.get("short_allowed", True),
            ))
        elif et == EventType.RUN_TARGET:
            self.desk.run_target(
                p["target_id"], ev.ts,
                run_id=p.get("run_id"), policy=p.get("policy", self.policy),
                cause="RUN_TARGET",
            )
        elif et == EventType.RUN_WAITING:
            self.desk.dispatch_waiting(
                ev.ts, label=p.get("label"),
                policy=p.get("policy", self.policy), cause="RUN_WAITING",
            )
        elif et == EventType.CLOSE:
            pass


@dataclasses.dataclass
class ScenarioResult:
    scenario_id: str
    title: str
    description: str
    engine: Simulation
    replay_digest_match: bool
    digest_a: str
    digest_b: str
    source_report: dict[str, Any]
    inspect: dict[str, Any]


def run_scenario(
    scenario_id: str,
    title: str,
    description: str,
    events: list[Event],
    policy: str = "segmented",
    inspect_fn=None,
) -> ScenarioResult:
    eng = Simulation(events, policy=policy).run()
    replay = Simulation(events, policy=policy).run()
    da, db = state_digest(eng), state_digest(replay)
    report = Auditor.source_report(eng, eng.end_ts)
    inspect = inspect_fn(eng) if inspect_fn else {}
    return ScenarioResult(
        scenario_id=scenario_id, title=title, description=description,
        engine=eng, replay_digest_match=(da == db),
        digest_a=da, digest_b=db, source_report=report, inspect=inspect,
    )

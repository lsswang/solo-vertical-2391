"""借券核定间：承诺报价 -> 正式锁券 -> 为客户归属 -> 覆盖/预留/释放 -> 收回。

铁律：
1. Quote 的参考量永远不进入可分配池，不能充当可靠券源；
2. 每一段 Lock 的 ``成交覆盖 + 在途预留`` 不得超过其当前有效锁量；
3. 收回只能作用于尚未被成交/在途义务占用的余量，且必须留下时刻；
4. 同出借方不同别名引用同一 Batch 时，批次确认量随确认事件更新，
   但每把 Lock 仍保留各自的客户与来源别名/确认。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .model import (
    Batch, BatchUpdate, DeskError, Lock, Quote, Recall, clock, yuan,
)


@dataclass
class CoverageRow:
    """一笔承诺（或一把锁）的覆盖查询视图。"""

    commitment_id: str
    lender_id: str
    alias_ids: list[str]
    batch_id: str
    symbol: str
    client_id: str
    quoted_lots: int
    locked_lots: int
    recalled_lots: int
    filled_lots: int          # 已落地成交覆盖
    reserved_lots: int       # 发出未回委托占用
    available_lots: int      # 还没调用的可用量（有效锁 - 成交 - 在途预留）
    recall_times: list[int]
    lock_ids: list[str]
    fill_ids: list[str]


class LendingRoom:
    def __init__(self) -> None:
        self.quotes: dict[str, Quote] = {}
        self.commitments: dict[str, list[str]] = {}   # commitment_id -> lock_ids
        self.locks: dict[str, Lock] = {}
        self.batches: dict[str, Batch] = {}
        self.recall_log: list[Recall] = []
        self.ledger_events: list[dict] = []           # 核定间自身的流水（含批次更新）

    # ---------------------------------------------------------------- 报价
    def add_quote(self, q: Quote) -> None:
        if q.ref_lots <= 0:
            raise DeskError(f"参考量必须为正手数: {q.commitment_id}")
        self.quotes[q.commitment_id] = q
        self.commitments.setdefault(q.commitment_id, [])
        batch = self._ensure_batch(q.batch_id, q.lender_id, q.symbol)
        batch.aliases.add(q.alias_id)
        self.ledger_events.append({
            "ts": q.ts, "kind": "QUOTE", "commitment_id": q.commitment_id,
            "lender_id": q.lender_id, "alias_id": q.alias_id,
            "batch_id": q.batch_id, "client_id": q.client_id,
            "ref_lots": q.ref_lots, "valid_until": q.valid_until,
            "message": f"收到参考报价 {q.ref_lots} 手（仅报价，未锁，不可作可靠券源）",
        })

    # ---------------------------------------------------------------- 锁券
    def confirm_lock(
        self,
        *,
        lock_id: str,
        commitment_id: str,
        confirm_id: str,
        lender_id: str,
        alias_id: str,
        batch_id: str,
        symbol: str,
        client_id: str,
        lots: int,
        ts: int,
        valid_until: int,
    ) -> Lock:
        if lots <= 0:
            raise DeskError(f"确认锁券量必须为正: {lock_id}")
        if lock_id in self.locks:
            raise DeskError(f"锁段 id 重复: {lock_id}")
        q = self.quotes.get(commitment_id)
        if q is not None:
            # 确认的标的/出借方/批次必须与报价承诺一致（客户可以在确认时明确）。
            if q.batch_id != batch_id or q.lender_id != lender_id or q.symbol != symbol:
                raise DeskError(
                    f"确认与报价来源不一致: commitment={commitment_id} "
                    f"quote=({q.lender_id},{q.batch_id},{q.symbol}) "
                    f"confirm=({lender_id},{batch_id},{symbol})"
                )
        batch = self._ensure_batch(batch_id, lender_id, symbol)
        before = batch.confirmed_lots
        lock = Lock(
            lock_id=lock_id, commitment_id=commitment_id, confirm_id=confirm_id,
            lender_id=lender_id, alias_id=alias_id, batch_id=batch_id,
            symbol=symbol, client_id=client_id, lots=lots,
            locked_at=ts, valid_until=valid_until,
        )
        self.locks[lock_id] = lock
        self.commitments.setdefault(commitment_id, []).append(lock_id)
        batch.aliases.add(alias_id)
        batch.confirm_ids.append(confirm_id)
        batch.confirmed_lots = before + lots
        batch.updates.append(BatchUpdate(
            ts=ts, alias_id=alias_id, confirm_id=confirm_id,
            lots_added=lots, before=before, after=batch.confirmed_lots,
        ))
        self.ledger_events.append({
            "ts": ts, "kind": "CONFIRM", "lock_id": lock_id,
            "commitment_id": commitment_id, "confirm_id": confirm_id,
            "lender_id": lender_id, "alias_id": alias_id, "batch_id": batch_id,
            "client_id": client_id, "lots": lots,
            "batch_before": before, "batch_after": batch.confirmed_lots,
            "message": (
                f"正式锁券 {lots} 手归属 {client_id}（{lender_id}/{alias_id}/"
                f"{batch_id}）；批次确认量 {before}->{batch.confirmed_lots} 手"
            ),
        })
        return lock

    # ---------------------------------------------------------------- 收回
    def recall(self, lock_id: str, lots: int, ts: int, reason: str = "") -> Recall:
        lock = self.locks.get(lock_id)
        if lock is None:
            raise DeskError(f"收回目标锁段不存在: {lock_id}")
        if lots <= 0:
            raise DeskError("收回手数必须为正")
        already = lock.recalled_at(ts)
        active = lock.lots - already
        uncovered = lock.uncovered_at(ts)
        if lots > active:
            raise DeskError(
                f"收回 {lots} 手超过有效锁量 {active}（{lock_id}，时刻 {clock(ts)}）"
            )
        if lots > uncovered:
            raise DeskError(
                f"只能收回未被成交/在途占用的余量：{lock_id} 申请收回 {lots} 手，"
                f"当前未覆盖余量仅 {uncovered} 手"
                f"（成交覆盖 {lock.filled}、在途预留 {lock.reserved}）"
            )
        rec = Recall(lock_id=lock_id, ts=ts, lots=lots, reason=reason)
        lock.recalls.append(rec)
        self.recall_log.append(rec)
        self.ledger_events.append({
            "ts": ts, "kind": "RECALL", "lock_id": lock_id,
            "commitment_id": lock.commitment_id, "lender_id": lock.lender_id,
            "alias_id": lock.alias_id, "batch_id": lock.batch_id,
            "client_id": lock.client_id, "lots": lots, "reason": reason,
            "active_after": lock.active_at(ts),
            "message": (
                f"出借方于 {clock(ts)} 部分收回 {lock_id} {lots} 手"
                f"（{reason or '未注明原因'}），收回后有效锁 {lock.active_at(ts)} 手"
            ),
        })
        return rec

    # ------------------------------------------------------- 分配与覆盖记账
    def reserve_at(self, lock: Lock, lots: int, ts: int, order_id: str) -> None:
        if lots <= 0:
            raise DeskError("预留手数必须为正")
        avail = lock.uncovered_at(ts)
        if lots > avail:
            raise DeskError(
                f"券源超分：{lock.lock_id} 可分配 {avail} 手，"
                f"订单 {order_id} 申请预留 {lots} 手"
            )
        lock.reserved += lots

    def settle_fill(self, lock: Lock, lots: int) -> None:
        """成交落地：把对应预留转为已覆盖。"""
        if lots <= 0:
            return
        if lots > lock.reserved:
            raise DeskError(
                f"成交结算超出在途预留：{lock.lock_id} reserved={lock.reserved}，"
                f"fill={lots}"
            )
        lock.reserved -= lots
        lock.filled += lots

    def release(self, lock: Lock, lots: int) -> None:
        """订单未成交终结：释放其预留，回到可分配池。"""
        if lots <= 0:
            return
        if lots > lock.reserved:
            raise DeskError(
                f"释放超出预留：{lock.lock_id} reserved={lock.reserved} release={lots}"
            )
        lock.reserved -= lots

    # ---------------------------------------------------------------- 查询
    def segments_for(self, client_id: str, symbol: str, ts: int) -> list[Lock]:
        """某客户（或核定间 POOL 池）在 ts 可调用的已核锁段，FIFO 排序。"""
        out = []
        for lock in self.locks.values():
            if lock.symbol != symbol:
                continue
            if lock.client_id != client_id and lock.client_id != "POOL":
                continue
            if not lock.in_valid_window(ts):
                continue
            if lock.uncovered_at(ts) <= 0:
                continue
            out.append(lock)
        out.sort(key=lambda l: (l.locked_at, l.lock_id))
        return out

    def commitment_view(self, commitment_id: str, ts: int = 10**9) -> CoverageRow:
        q = self.quotes.get(commitment_id)
        lock_ids = list(self.commitments.get(commitment_id, []))
        locks = [self.locks[i] for i in lock_ids if i in self.locks]
        quoted = q.ref_lots if q is not None else 0
        if q is not None:
            batch_id, symbol, lender_id, client_id = q.batch_id, q.symbol, q.lender_id, q.client_id
        elif locks:
            l0 = locks[0]
            batch_id, symbol, lender_id, client_id = l0.batch_id, l0.symbol, l0.lender_id, l0.client_id
        else:
            batch_id = symbol = lender_id = client_id = ""
        alias_ids = sorted({l.alias_id for l in locks} | ({q.alias_id} if q else set()))
        recall_times = sorted({r.ts for l in locks for r in l.recalls})
        return CoverageRow(
            commitment_id=commitment_id,
            lender_id=lender_id,
            alias_ids=alias_ids,
            batch_id=batch_id,
            symbol=symbol,
            client_id=client_id,
            quoted_lots=quoted,
            locked_lots=sum(l.lots for l in locks),
            recalled_lots=sum(l.recalled_at(ts) for l in locks),
            filled_lots=sum(l.filled for l in locks),
            reserved_lots=sum(l.reserved for l in locks),
            available_lots=sum(l.active_at(ts) - l.filled - l.reserved for l in locks),
            recall_times=recall_times,
            lock_ids=lock_ids,
            fill_ids=[],
        )

    def all_commitment_views(self, ts: int = 10**9) -> list[CoverageRow]:
        return [self.commitment_view(cid, ts) for cid in sorted(self.commitments)]

    def snapshot(self, ts: int) -> dict:
        return {
            "ts": ts,
            "clock": clock(ts),
            "batches": [
                {
                    "batch_id": b.batch_id,
                    "lender_id": b.lender_id,
                    "symbol": b.symbol,
                    "aliases": sorted(b.aliases),
                    "confirmed_lots": b.confirmed_lots,
                    "updates": [
                        {"ts": u.ts, "clock": clock(u.ts), "alias_id": u.alias_id,
                         "confirm_id": u.confirm_id, "lots_added": u.lots_added,
                         "before": u.before, "after": u.after}
                        for u in b.updates
                    ],
                }
                for b in sorted(self.batches.values(), key=lambda b: b.batch_id)
            ],
            "commitments": [self._view_dict(v, ts) for v in self.all_commitment_views()],
            "locks": [
                {
                    "lock_id": l.lock_id,
                    "commitment_id": l.commitment_id,
                    "lender_id": l.lender_id,
                    "alias_id": l.alias_id,
                    "batch_id": l.batch_id,
                    "symbol": l.symbol,
                    "client_id": l.client_id,
                    "lots": l.lots,
                    "locked_at": l.locked_at,
                    "locked_clock": clock(l.locked_at),
                    "valid_until": l.valid_until,
                    "recalled": l.recalled_at(ts),
                    "active": l.active_at(ts),
                    "filled": l.filled,
                    "reserved": l.reserved,
                    "available_uncalled": l.uncovered_at(ts),
                    "recalls": [
                        {"ts": r.ts, "clock": clock(r.ts), "lots": r.lots, "reason": r.reason}
                        for r in l.recalls
                    ],
                }
                for l in sorted(self.locks.values(), key=lambda l: l.lock_id)
            ],
        }

    @staticmethod
    def _view_dict(v: CoverageRow, ts: int) -> dict:
        return {
            "commitment_id": v.commitment_id,
            "lender_id": v.lender_id,
            "alias_ids": v.alias_ids,
            "batch_id": v.batch_id,
            "symbol": v.symbol,
            "client_id": v.client_id,
            "quoted_lots": v.quoted_lots,
            "locked_lots": v.locked_lots,
            "recalled_lots": v.recalled_lots,
            "filled_lots": v.filled_lots,
            "reserved_lots": v.reserved_lots,
            "available_lots": v.available_lots,
            "recall_times": [{"ts": t, "clock": clock(t)} for t in v.recall_times],
            "lock_ids": v.lock_ids,
        }

    def _ensure_batch(self, batch_id: str, lender_id: str, symbol: str) -> Batch:
        b = self.batches.get(batch_id)
        if b is None:
            b = Batch(batch_id=batch_id, lender_id=lender_id, symbol=symbol)
            self.batches[batch_id] = b
        else:
            if b.lender_id != lender_id or b.symbol != symbol:
                raise DeskError(
                    f"批次 {batch_id} 来源冲突: 已有 "
                    f"({b.lender_id},{b.symbol})，新事件 "
                    f"({lender_id},{symbol})"
                )
        return b

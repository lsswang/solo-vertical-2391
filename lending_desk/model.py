"""借券核定间 + 模拟卖单台（仅假行情、本地整段回放）。

单位约定：
- 数量一律以「手」(lot) 为整数单位，1 手 = LOT_SIZE 股（A 股口径）。
- 价格一律以「分」为整数单位（1000 == 10.00 元/股），避免浮点误差。
- 时间一律为当天秒数（HH:MM:SS -> int），事件按 (ts, seq) 确定性排序。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional

LOT_SIZE = 100


def yuan(cents: int) -> str:
    """分 -> '10.00' 字符串。"""
    return f"{cents / 100:.2f}"


def P(text: str) -> int:
    """'10.00' -> 1000（分）。"""
    return int(round(float(text) * 100))


def T(text: str) -> int:
    """'09:33:00' / '09:33' -> 当天秒数。"""
    parts = [int(x) for x in text.split(":")]
    while len(parts) < 3:
        parts.append(0)
    h, m, s = parts[:3]
    return h * 3600 + m * 60 + s


def clock(ts: int) -> str:
    h, rem = divmod(ts, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


class EventType(str, Enum):
    QUOTE = "QUOTE"                       # 出借方报参考量（报价，未锁）
    CONFIRM = "CONFIRM"                   # 正式确认锁券（产生 Lock）
    RECALL = "RECALL"                     # 出借方收回（部分/全部）
    BID_ADD = "BID_ADD"                  # 场所模拟买盘到达
    BID_CANCEL = "BID_CANCEL"             # 场所买盘撤销
    REGISTER_TARGET = "REGISTER_TARGET"   # 登记研究组合策略目标
    RUN_TARGET = "RUN_TARGET"             # 对单个已有目标执行一次（含复办）
    RUN_WAITING = "RUN_WAITING"           # 扫描全部等待目标并执行
    CLOSE = "CLOSE"                       # 时窗结束（快照回放终点）


@dataclass
class Event:
    """一条可回放的本地事件。payload 字段由各处理器解释。"""

    ts: int
    type: EventType
    eid: str = ""
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass
class Quote:
    """可借承诺的报价阶段：只有参考量，不是可靠券源。"""

    commitment_id: str
    lender_id: str
    alias_id: str            # 接单别名
    batch_id: str            # 共享可锁批次（同出借方两个别名可指向同一批次）
    symbol: str
    client_id: str           # 承诺对象（客户/研究柜）
    ref_lots: int
    ts: int
    valid_until: int
    note: str = ""


@dataclass
class Recall:
    lock_id: str
    ts: int
    lots: int
    reason: str = ""


@dataclass
class Lock:
    """一笔已正式确认、归属明确的锁券段（核定时的可靠券源证据）。"""

    lock_id: str
    commitment_id: str
    confirm_id: str
    lender_id: str
    alias_id: str
    batch_id: str
    symbol: str
    client_id: str           # 已经为谁锁（具体研究柜）；"POOL" 表示核定间可分配池
    lots: int                # 确认锁定手数
    locked_at: int
    valid_until: int
    recalls: list[Recall] = field(default_factory=list)
    # 覆盖台账（由执行台/成交驱动）：
    filled: int = 0          # 已被落地成交覆盖的手数
    reserved: int = 0       # 已被发出但未终结的卖单占用的手数

    def recalled_at(self, ts: int) -> int:
        return sum(r.lots for r in self.recalls if r.ts <= ts)

    def active_at(self, ts: int) -> int:
        """截至 ts 仍有效的锁量 = 原始确认 - 已生效收回。"""
        return self.lots - self.recalled_at(ts)

    def uncovered_at(self, ts: int) -> int:
        """还没被成交覆盖、也没被在途委托预留的可用手数。"""
        return self.active_at(ts) - self.filled - self.reserved

    def in_valid_window(self, ts: int) -> bool:
        return self.locked_at <= ts <= self.valid_until


@dataclass
class BatchUpdate:
    ts: int
    alias_id: str
    confirm_id: str
    lots_added: int
    before: int
    after: int


@dataclass
class Batch:
    """同一出借方、同一股票的共享可锁批次；多个接单别名的确认都更新它。"""

    batch_id: str
    lender_id: str
    symbol: str
    aliases: set[str] = field(default_factory=set)
    confirm_ids: list[str] = field(default_factory=list)
    confirmed_lots: int = 0
    updates: list[BatchUpdate] = field(default_factory=list)


@dataclass
class Bid:
    """一处模拟买盘（限价买订单）。"""

    bid_id: str
    venue: str
    symbol: str
    price_cents: int
    lots: int
    arrive_ts: int
    cancel_at: Optional[int] = None
    remaining: int = 0
    cancelled: bool = False

    def alive_at(self, ts: int) -> bool:
        if self.cancelled or self.remaining <= 0:
            return False
        if self.cancel_at is not None and ts >= self.cancel_at:
            return False
        return self.arrive_ts <= ts


class OrderStatus(str, Enum):
    NEW = "NEW"                       # 已发出，0 成交，仍在簿
    PARTIAL = "PARTIALLY_FILLED"      # 部分成交，剩余未回
    FILLED = "FILLED"                 # 全部成交
    CANCELLED = "CANCELLED"           # 未成交部分被撤销（IOC 或风控撤单）


@dataclass
class SellOrder:
    """纸面限价卖单（整手）。一张单只引用一段锁券，保证券源链可核。"""

    order_id: str
    target_id: str
    run_id: str
    client_id: str
    symbol: str
    lock_id: str
    commitment_id: str
    lender_id: str
    alias_id: str
    batch_id: str
    venue: str
    limit_cents: int
    qty: int
    tif: str                           # "IOC" 即时未成交即撤并释放；"DAY" 挂单等买盘
    created_ts: int
    filled: int = 0
    status: OrderStatus = OrderStatus.NEW
    terminal_ts: Optional[int] = None
    fill_ids: list[str] = field(default_factory=list)
    note: str = ""

    @property
    def remaining(self) -> int:
        return self.qty - self.filled

    @property
    def is_open(self) -> bool:
        return self.status in (OrderStatus.NEW, OrderStatus.PARTIAL)


@dataclass
class Fill:
    """一张分场成交记录，带完整券源来源链。"""

    fill_id: str
    order_id: str
    target_id: str
    run_id: str
    client_id: str
    symbol: str
    venue: str
    bid_id: str
    lock_id: str
    commitment_id: str
    lender_id: str
    alias_id: str
    batch_id: str
    price_cents: int
    lots: int
    ts: int


@dataclass
class Target:
    """研究组合的策略目标：目标卖空手数、允许卖空的股票、冻结时刻、场所。"""

    target_id: str
    client_id: str
    symbol: str
    desired_lots: int
    limit_cents: int
    freeze_at: int
    tif: str = "IOC"
    venues: list[str] = field(default_factory=lambda: ["V1", "V2"])
    priority: int = 10
    registered_ts: int = 0
    name: str = ""
    short_allowed: bool = True   # 该股票是否在本研究组合的允许卖空名单内


@dataclass
class RunRecord:
    """一次策略执行（含复办）的完整留痕。"""

    run_id: str
    target_id: str
    ts: int
    kind: str                         # RUN_TARGET / DISPATCH
    status: str                       # EXECUTED / BEFORE_FREEZE / NO_LOCK / TARGET_DONE / WAITING_EXCLUSIVE
    allocated: list[dict[str, Any]] = field(default_factory=list)
    order_ids: list[str] = field(default_factory=list)
    fill_ids: list[str] = field(default_factory=list)
    filled_lots: int = 0
    released_lots: int = 0
    message: str = ""


class DeskError(RuntimeError):
    """业务规则被违反（如券源超分、参考量被当作可靠券源）。"""

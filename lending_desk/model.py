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
    # ---- 交易厅服务时钟（S6 临时关厅 / 再开放 / 授权时窗 / 迁移）----
    HALL_CLOSE = "HALL_CLOSE"           # 运营台临时关厅（含停开许可号，期间不撮合、计时暂停）
    HALL_REOPEN = "HALL_REOPEN"         # 按真实起止再开放（同批历史原样保留）
    ISSUE_PASS = "ISSUE_PASS"           # 发占用时段通行票（授权时窗），回读可核验
    ORDER_CANCEL = "ORDER_CANCEL"       # 只改一笔在途单的真实撤销点
    SHRINK_PASS = "SHRINK_PASS"         # 以不变的挂单材料缩掉授权时窗
    TRANSFER_ORDER = "TRANSFER_ORDER"   # 把可转服务时长迁移到备用场/备用时段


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
    TRANSFERRED = "TRANSFERRED"       # 未成交可转时长已迁移到备用场（原场服务终结）
    REOPENED = "REOPENED"             # 迁移后在备用场再开放（同一委托的续段，仍在途）


@dataclass
class TransferRecord:
    """一次「可转服务时长迁移」的完整留痕：原场剩余服务续到备用场，历史不重写。"""

    order_id: str
    from_venue: str
    to_venue: str
    lots: int
    ts: int
    from_session_id: str
    to_session_id: str
    new_order_id: str                 # 备用场续段委托号（同券源链、同客户合约）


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
    # 服务厅扩展：迁移链（原场单 -> 备用场续段）与最初发单场所。
    origin_venue: str = ""
    transfer_of: str = ""              # 非空表示本单是某原场单的备用场续段
    transfers: list[TransferRecord] = field(default_factory=list)

    @property
    def remaining(self) -> int:
        return self.qty - self.filled

    @property
    def is_open(self) -> bool:
        return self.status in (
            OrderStatus.NEW, OrderStatus.PARTIAL, OrderStatus.REOPENED,
        )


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


# ============================================================ 交易厅服务时钟
class TimelineKind(str, Enum):
    """委托真实状态机的可回读时点（等待状态以原始时点为准，不用收市账单代替）。"""

    SUBMITTED = "SUBMITTED"             # 已挂出（已占用锁券、进入纸面回放）
    PARTIAL_FILL = "PARTIAL_FILL"       # 部分成交时点
    FILLED = "FILLED"                   # 全部成交时点
    CANCELLED = "CANCELLED"             # 真实撤销点（含临时关厅/运营台改单）
    HALL_SUSPENDED = "HALL_SUSPENDED"   # 关厅：挂单保留但服务计时暂停
    HALL_RESUMED = "HALL_RESUMED"       # 再开放：同一批历史恢复计时
    TRANSFERRED = "TRANSFERRED"         # 可转服务时长迁移到备用场/备用时段
    REOPENED = "REOPENED"               # 迁移后在备用场再开放（同一 order_id 的续段）


@dataclass
class TimelineEvent:
    """委托状态机上的一个真实时点；每张未成交/部分成交/撤销/再开放都可回读。"""

    ts: int
    kind: TimelineKind
    order_id: str
    venue: str
    detail: str = ""
    lots: int = 0                       # 该时点涉及的手数（成交/撤销/迁移量）


@dataclass
class ServiceSlice:
    """服务时长切片：按分场 × 客户合约（承诺）切出的一段真实开放服务跨度。

    - 起止取委托真实状态时点（SUBMITTED/迁移 -> 成交/撤销/再开放/终点）；
    - 只统计落在厅开放区间内的部分，关厅区间自动裁掉（承诺时长按真实状态跨度）；
    - 跨关厅的挂单会被切成两片，关厅时长不计入任何一期服务时长。
    """

    order_id: str
    target_id: str
    client_id: str
    commitment_id: str
    venue: str
    session_id: str
    start_ts: int
    end_ts: int
    lots: int                           # 该切片占用的在途手数（部分成交后按剩余手数切片）
    status_at_end: str
    seconds: int = 0

    @property
    def minutes(self) -> int:
        return self.seconds // 60


@dataclass
class HallInterval:
    """一段厅开放区间（分场）。临时关厅/再开放会把一个场切成多个 session。"""

    venue: str
    session_id: str
    open_ts: int
    close_ts: int                       # 该段的真实关闭时刻（常规收市或临时关厅）
    kind: str = "REGULAR"               # REGULAR 常规 / REOPENED 再开放 / BACKUP 备用时段


@dataclass
class HallClosure:
    """一次经许可的临时关厅留痕（停开许可号、公告、开放合同独立留档）。"""

    venue: str
    close_ts: int
    reopen_ts: Optional[int]
    permit_id: str
    announcement_id: str
    contract_id: str
    reason: str = ""


@dataclass
class ServicePass:
    """占用时段通行票（授权时窗）：先发票验证下一意向能进入纸面回放，再可被缩窗。"""

    pass_id: str
    venue: str
    client_id: str
    target_id: str
    start_ts: int
    end_ts: int
    issued_ts: int
    permit_id: str = ""
    status: str = "ISSUED"              # ISSUED / SHRUNK / EXHAUSTED / EXPIRED（生命周期现状）
    end_state: str = "ISSUED"           # 曾发生过的处置：ISSUED / SHRUNK（不被到期覆盖）
    shrink_history: list[dict[str, Any]] = field(default_factory=list)
    used_order_ids: list[str] = field(default_factory=list)

    def covers(self, ts: int) -> bool:
        return self.start_ts <= ts <= self.end_ts and self.status in ("ISSUED", "SHRUNK")

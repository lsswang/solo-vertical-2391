"""两处模拟买盘（V1/V2）与确定性限价撮合。

规则（纸面假行情）：
- 卖单带限价 limit_cents：只有 bid.price >= limit 的买盘可成交；
- 买盘按 价格优先（价高在前）、时间优先（到达早在前）排序；
- 成交价取买方报价（吃单价格），因此更优买价会给卖单更好成交；
- 买盘可带 cancel_at，也可由 BID_CANCEL 事件显式撤销；
- 撮合只返回成交配对，Fill 的创建与券源记账由 ExecutionDesk 完成。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .model import Bid, SellOrder


@dataclass
class Match:
    bid: Bid
    lots: int


class VenueMarket:
    def __init__(self, venue_id: str) -> None:
        self.venue_id = venue_id
        self.bids: dict[str, Bid] = {}

    def add_bid(self, bid: Bid) -> None:
        if bid.venue != self.venue_id:
            raise ValueError(f"买盘 {bid.bid_id} 不属于场所 {self.venue_id}")
        bid.remaining = bid.lots
        self.bids[bid.bid_id] = bid

    def cancel_bid(self, bid_id: str, ts: int) -> Optional[Bid]:
        bid = self.bids.get(bid_id)
        if bid is None:
            return None
        bid.cancelled = True
        bid.remaining = 0
        return bid

    def bids_for(self, symbol: str) -> list[Bid]:
        return [b for b in self.bids.values() if b.symbol == symbol]

    def eligible(self, symbol: str, limit_cents: int, ts: int) -> list[Bid]:
        out = [
            b for b in self.bids_for(symbol)
            if b.alive_at(ts) and b.price_cents >= limit_cents
        ]
        out.sort(key=lambda b: (-b.price_cents, b.arrive_ts, b.bid_id))
        return out

    def eligible_depth(self, symbol: str, limit_cents: int, ts: int) -> int:
        return sum(b.remaining for b in self.eligible(symbol, limit_cents, ts))

    def match_sell(self, order: SellOrder, ts: int) -> list[Match]:
        """对一张卖单在本场所即时撮合，返回实际成交配对（已更新 bid 余量）。"""
        matches: list[Match] = []
        remaining = order.remaining
        if remaining <= 0:
            return matches
        for bid in self.eligible(order.symbol, order.limit_cents, ts):
            if remaining <= 0:
                break
            take = min(remaining, bid.remaining)
            if take <= 0:
                continue
            bid.remaining -= take
            remaining -= take
            matches.append(Match(bid=bid, lots=take))
        return matches


class Market:
    """聚合多个模拟场所（题目固定两处：V1、V2）。"""

    def __init__(self, venues: tuple[str, ...] = ("V1", "V2")) -> None:
        self.venues: dict[str, VenueMarket] = {v: VenueMarket(v) for v in venues}

    def venue(self, venue_id: str) -> VenueMarket:
        if venue_id not in self.venues:
            self.venues[venue_id] = VenueMarket(venue_id)
        return self.venues[venue_id]

    def add_bid(self, bid: Bid) -> None:
        self.venue(bid.venue).add_bid(bid)

    def cancel_bid(self, bid_id: str, ts: int) -> Optional[Bid]:
        for v in self.venues.values():
            if bid_id in v.bids:
                return v.cancel_bid(bid_id, ts)
        return None

    def eligible_depth(self, venue_id: str, symbol: str, limit_cents: int, ts: int) -> int:
        return self.venue(venue_id).eligible_depth(symbol, limit_cents, ts)

    def match_sell(self, order: SellOrder, ts: int) -> list[Match]:
        return self.venue(order.venue).match_sell(order, ts)

    def open_orders_at_venue(self, orders: list[SellOrder], venue_id: str, symbol: str, ts: int) -> list[SellOrder]:
        """买盘到达后，重新撮合该场所上仍未回的卖单（按发单先后）。"""
        return [
            o for o in orders
            if o.venue == venue_id and o.symbol == symbol and o.is_open
            and o.created_ts <= ts
        ]

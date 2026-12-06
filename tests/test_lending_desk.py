"""借券核定间 + 模拟卖单台 的不变量与剧情断言（纯标准库）。

运行：
    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from lending_desk.engine import Auditor, Simulation, state_digest  # noqa: E402
from lending_desk.ledger import LendingRoom  # noqa: E402
from lending_desk.model import (  # noqa: E402
    Event, EventType, P, T, Quote, Target, DeskError, OrderStatus, LOT_SIZE,
)
from lending_desk.scenarios import (  # noqa: E402
    SPECS, build_results, contention_events, ledger_events,
    normal_fill_events, no_buyer_events, partial_recall_events,
    venue_removed_events, reference_guard_demo,
)
from lending_desk.report import write_outputs  # noqa: E402


def run(events, policy="segmented"):
    return Simulation(events, policy=policy).run()


def by_id(seq, key):
    return {getattr(o, key): o for o in seq}


class TestUnitConstantsAndGuards(unittest.TestCase):
    def test_lot_is_100_shares_and_prices_integer_cents(self):
        self.assertEqual(LOT_SIZE, 100)
        self.assertEqual(P("10.00"), 1000)
        self.assertEqual(P("10.05"), 1005)
        self.assertEqual(T("09:33:30"), 9 * 3600 + 33 * 60 + 30)

    def test_reference_quote_is_never_a_allocatable_segment(self):
        room = LendingRoom()
        room.add_quote(Quote(
            commitment_id="C1", lender_id="L", alias_id="A", batch_id="B",
            symbol="600000.SH", client_id="R1", ref_lots=10,
            ts=T("09:00"), valid_until=T("15:00"),
        ))
        self.assertEqual(room.segments_for("R1", "600000.SH", T("09:05")), [])
        self.assertEqual(room.segments_for("R2", "600000.SH", T("09:05")), [])

    def test_overreserve_and_double_client_blocked(self):
        guard = reference_guard_demo()
        self.assertTrue(guard["overreserve_blocked"])
        self.assertTrue(guard["same_segment_second_client_blocked"])
        self.assertEqual(guard["segments_before_confirm"],
                         {"R-X": [], "R-Y": []})

    def test_recall_cannot_touch_covered_or_over_active(self):
        room = LendingRoom()
        room.confirm_lock(
            lock_id="LK1", commitment_id="C1", confirm_id="CF1",
            lender_id="L", alias_id="A", batch_id="B", symbol="S",
            client_id="R1", lots=3, ts=T("09:00"), valid_until=T("15:00"),
        )
        lock = room.locks["LK1"]
        room.reserve_at(lock, 2, T("09:01"), "O1")
        # 可自由收回余量只有 1 手
        with self.assertRaises(DeskError):
            room.recall("LK1", 2, T("09:02"), "too much")
        rec = room.recall("LK1", 1, T("09:03"), "partial")
        self.assertEqual(rec.ts, T("09:03"))
        self.assertEqual(lock.active_at(T("09:04")), 2)  # 3 - 1
        # 已被在途占用的 2 手不能收回
        with self.assertRaises(DeskError):
            room.recall("LK1", 2, T("09:05"), "cannot recall reserved")

    def test_short_allowed_flag_enforced_at_registration(self):
        eng = Simulation([])
        t = Target(
            target_id="T-X", client_id="R", symbol="700000.SH", desired_lots=1,
            limit_cents=P("10.00"), freeze_at=T("09:30"), short_allowed=False,
        )
        with self.assertRaises(DeskError):
            eng.desk.add_target(t)


class TestScenarioS0LedgerRoom(unittest.TestCase):
    def test_shared_batch_two_aliases_updates_and_recall_times(self):
        eng = run(ledger_events())
        self.assertEqual(eng.violations, [])
        batch = eng.room.batches["B-LED-600000"]
        self.assertEqual(batch.lender_id, "L1")
        self.assertEqual(batch.aliases, {"L1-A", "L1-B"})
        self.assertEqual(batch.confirmed_lots, 6)
        self.assertEqual([(u.alias_id, u.before, u.after) for u in batch.updates],
                         [("L1-A", 0, 3), ("L1-B", 3, 6)])
        lk1 = eng.room.locks["LK-LED-1"]
        lk2 = eng.room.locks["LK-LED-2"]
        self.assertEqual(lk1.client_id, "R-LED-1")
        self.assertEqual(lk2.client_id, "R-LED-2")
        self.assertEqual(lk1.alias_id, "L1-A")
        self.assertEqual(lk2.alias_id, "L1-B")
        self.assertEqual(lk1.recalls[0].ts, T("09:40"))
        self.assertEqual(lk1.recalled_at(T("10:00")), 1)
        self.assertEqual(lk2.recalled_at(T("10:00")), 3)
        view_a = eng.room.commitment_view("C-LED-A", T("10:00"))
        self.assertEqual((view_a.quoted_lots, view_a.locked_lots,
                          view_a.recalled_lots, view_a.available_lots), (5, 3, 1, 2))


class TestScenarioS1NormalFill(unittest.TestCase):
    def test_one_lock_meets_two_venues_real_fills(self):
        eng = run(normal_fill_events())
        self.assertEqual(eng.violations, [])
        self.assertEqual(len(eng.desk.fills), 2)
        self.assertEqual(sum(f.lots for f in eng.desk.fills), 4)
        self.assertEqual({f.venue for f in eng.desk.fills}, {"V1", "V2"})
        self.assertTrue(all(f.price_cents == P("10.00") for f in eng.desk.fills))
        self.assertTrue(all(f.lock_id == "LK-S1" for f in eng.desk.fills))
        self.assertTrue(all(f.commitment_id == "C-S1" for f in eng.desk.fills))
        # 两张分场成交分别 2 手
        per_venue = {}
        for f in eng.desk.fills:
            per_venue[f.venue] = per_venue.get(f.venue, 0) + f.lots
        self.assertEqual(per_venue, {"V1": 2, "V2": 2})
        view = eng.room.commitment_view("C-S1", eng.end_ts)
        self.assertEqual((view.filled_lots, view.reserved_lots, view.available_lots),
                         (4, 0, 0))
        target = eng.desk.target_summaries()[0]
        self.assertEqual(target["filled_lots"], 4)
        self.assertEqual(target["intention_remaining_lots"], 0)
        # 执行记录为 FILLED
        self.assertEqual(eng.desk.runs[-1].status, "FILLED")


class TestScenarioS2NoBuyer(unittest.TestCase):
    def test_quota_without_buyer_is_not_a_sale_and_lock_released(self):
        eng = run(no_buyer_events())
        self.assertEqual(eng.violations, [])
        self.assertEqual(eng.desk.fills, [])  # 不记实际卖出
        order = next(iter(eng.desk.orders.values()))
        self.assertEqual(order.status, OrderStatus.CANCELLED)
        self.assertEqual((order.qty, order.filled, order.remaining), (2, 0, 2))
        lock = eng.room.locks["LK-A2"]
        self.assertEqual((lock.filled, lock.reserved, lock.uncovered_at(eng.end_ts)),
                         (0, 0, 2))  # 未用部分释放，锁仍可用
        rec = eng.desk.runs[-1]
        self.assertEqual(rec.status, "NO_FILL")
        self.assertEqual(rec.released_lots, 2)
        view = eng.room.commitment_view("C-A2", eng.end_ts)
        self.assertEqual((view.filled_lots, view.available_lots), (0, 2))


class TestScenarioS3PartialRecallRerun(unittest.TestCase):
    def test_partial_recall_then_batch_update_then_rerun(self):
        eng = run(partial_recall_events())
        self.assertEqual(eng.violations, [])
        fills = eng.desk.fills
        self.assertEqual([(f.target_id, f.lots, f.venue, f.lock_id) for f in fills], [
            ("T-S3", 3, "V1", "LK-S3"),
            ("T-S3", 1, "V2", "LK-S3"),
            ("T-S3", 2, "V2", "LK-S3B"),
        ])
        # 收回发生在 09:59，2 手
        lk = eng.room.locks["LK-S3"]
        self.assertEqual(lk.recalls[0].ts, T("09:59"))
        self.assertEqual(lk.recalled_at(T("10:01")), 2)
        self.assertEqual(lk.active_at(T("10:01")), 4)
        # 首次运行只按有效 4 手发单成交 4；复办用第二别名同批次新锁 2 手
        runs = {r.run_id: r for r in eng.desk.runs}
        self.assertEqual(runs["S3-RUN1"].filled_lots, 4)
        self.assertEqual(runs["S3-RERUN-1"].filled_lots, 2)
        self.assertEqual(runs["S3-RERUN-1"].status, "FILLED")
        # 批次数量更新 6 -> 8，两个别名都在
        batch = eng.room.batches["B-L1-600003"]
        self.assertEqual(batch.confirmed_lots, 8)
        self.assertEqual(batch.aliases, {"L1-A", "L1-B"})
        # 目标最终达标
        t = next(t for t in eng.desk.target_summaries() if t["target_id"] == "T-S3")
        self.assertEqual((t["desired_lots"], t["filled_lots"],
                          t["intention_remaining_lots"]), (6, 6, 0))
        # 承诺覆盖余额
        va = eng.room.commitment_view("C-S3-A", eng.end_ts)
        self.assertEqual((va.locked_lots, va.recalled_lots, va.filled_lots,
                          va.available_lots), (6, 2, 4, 0))
        vb = eng.room.commitment_view("C-S3-B", eng.end_ts)
        self.assertEqual((vb.locked_lots, vb.filled_lots), (2, 2))
        # 独立券源报告无重复
        sr = Auditor.source_report(eng, eng.end_ts)
        self.assertTrue(sr["all_no_double_support"])


class TestScenarioS4VenueRemovedRerun(unittest.TestCase):
    def test_remove_one_venue_bid_partial_fill_release_rerun(self):
        eng = run(venue_removed_events())
        self.assertEqual(eng.violations, [])
        # V2 买盘确被撤销
        self.assertTrue(eng.market.venues["V2"].bids["B-S4-V2"].cancelled)
        self.assertEqual(eng.market.venues["V2"].bids["B-S4-V2"].remaining, 0)
        self.assertEqual([(f.lots, f.venue, f.clock if hasattr(f, "clock") else f.ts)
                          for f in eng.desk.fills],
                         [(2, "V1", T("10:01")), (4, "V1", T("10:05"))])
        # 首次那张 IOC 单：发 6、成 2、未回 4 被撤并释放
        first_orders = [o for o in eng.desk.orders.values()
                       if o.created_ts == T("10:01")]
        self.assertEqual(len(first_orders), 1)
        o1 = first_orders[0]
        self.assertEqual((o1.qty, o1.filled, o1.remaining, o1.status),
                         (6, 2, 4, OrderStatus.CANCELLED))
        # 复办单成交 4，复用同一锁段释放回来的量
        rerun_orders = [o for o in eng.desk.orders.values()
                        if o.created_ts == T("10:05")]
        self.assertEqual(len(rerun_orders), 1)
        self.assertEqual(rerun_orders[0].status, OrderStatus.FILLED)
        lock = eng.room.locks["LK-S4"]
        self.assertEqual((lock.lots, lock.filled, lock.reserved), (6, 6, 0))
        sr = Auditor.source_report(eng, eng.end_ts)
        row = next(l for l in sr["locks"] if l["lock_id"] == "LK-S4")
        self.assertEqual(row["released_lots"], 4)
        self.assertTrue(row["no_double_support"])
        t = eng.desk.target_summaries()[0]
        self.assertEqual(t["filled_lots"], 6)
        self.assertEqual(t["intention_remaining_lots"], 0)


class TestScenarioS5Contention(unittest.TestCase):
    def setUp(self):
        self.eng = run(contention_events())

    def test_both_groups_sell_at_least_one_and_only_three_locks(self):
        eng = self.eng
        self.assertEqual(eng.violations, [])
        ts = {t["target_id"]: t for t in eng.desk.target_summaries()}
        self.assertGreaterEqual(ts["T-D1"]["filled_lots"], 1)
        self.assertGreaterEqual(ts["T-D2"]["filled_lots"], 1)
        sr = Auditor.source_report(eng, eng.end_ts)
        self.assertEqual(sr["total_confirmed_lots"], 3)
        self.assertEqual(sr["total_landed_lots"], 2)
        self.assertEqual(sr["total_open_reserved_lots"], 1)
        self.assertTrue(sr["all_no_double_support"])

    def test_exact_fill_and_open_order_chain(self):
        eng = self.eng
        fills = sorted(eng.desk.fills, key=lambda f: f.fill_id)
        self.assertEqual([(f.target_id, f.lots, f.venue, f.price_cents, f.lock_id, f.ts)
                          for f in fills], [
            ("T-D1", 1, "V2", 1000, "LK-D1", T("09:45")),
            ("T-D2", 1, "V2", 1000, "LK-D2", T("10:06")),
        ])
        # 所有成交都满足相同价格以上（>= 限价 10.00）
        self.assertTrue(all(f.price_cents >= P("10.00") for f in fills))
        # 终点恰有一张发出未回的 DAY 委托：G2 / V1 / 余 1 手 / 占用 LK-D2
        opens = [o for o in eng.desk.orders.values() if o.is_open]
        self.assertEqual(len(opens), 1)
        o = opens[0]
        self.assertEqual((o.target_id, o.venue, o.tif, o.qty, o.filled, o.remaining,
                          o.status, o.lock_id),
                         ("T-D2", "V1", "DAY", 1, 0, 1, OrderStatus.NEW, "LK-D2"))
        # G2 留下 1 手尚未成交的短仓意向
        ts = {t["target_id"]: t for t in eng.desk.target_summaries()}
        self.assertEqual(ts["T-D2"]["intention_remaining_lots"], 1)
        self.assertEqual(ts["T-D1"]["intention_remaining_lots"], 0)

    def test_early_bid_cancelled_before_lock_and_l2_last_confirm(self):
        eng = self.eng
        early = eng.market.venues["V1"].bids["B-EARLY"]
        self.assertTrue(early.cancelled)
        self.assertEqual(early.cancel_at, T("09:32:30"))
        # L2 的正式确认是全脚本最后一个 CONFIRM，时刻 10:05；此前只有 QUOTE
        confirms = [e for e in contention_events() if e.type == EventType.CONFIRM]
        self.assertEqual([e.ts for e in confirms], [T("09:33"), T("10:05")])
        l2 = eng.room.locks["LK-D2"]
        self.assertEqual((l2.lender_id, l2.alias_id, l2.locked_at),
                         ("L2", "L2-B", T("10:05")))
        self.assertEqual(eng.room.quotes["C-D2"].ts, T("09:40"))

    def test_released_coupon_reused_by_g1_without_overlap(self):
        eng = self.eng
        lk1 = eng.room.locks["LK-D1"]
        # 09:33 的 G1 首段 IOC 零成交撤单释放 1 手
        first = [o for o in eng.desk.orders.values()
                 if o.run_id == "D-STEP1-G1"][0]
        self.assertEqual((first.status, first.qty, first.filled),
                         (OrderStatus.CANCELLED, 1, 0))
        # LK-D1 最终：确认 1、成交覆盖 1（09:45 F）、在途 0、累计释放 1
        sr = Auditor.source_report(eng, eng.end_ts)
        row = next(l for l in sr["locks"] if l["lock_id"] == "LK-D1")
        self.assertEqual((row["confirmed_lots"], row["landed_lots"],
                          row["open_reserved_lots"], row["released_lots"]),
                         (1, 1, 0, 1))
        self.assertTrue(row["no_double_support"])
        # 09:45 的成交确实来自 LK-D1，且客户组是 G1
        f = next(f for f in eng.desk.fills if f.lock_id == "LK-D1")
        self.assertEqual((f.target_id, f.client_id, f.ts),
                         ("T-D1", "RD-G1", T("09:45")))

    def test_exclusive_policy_replay_also_audits_clean(self):
        eng = run(contention_events(), policy="exclusive")
        self.assertEqual(eng.violations, [])
        self.assertEqual(Auditor.audit(eng, eng.end_ts), [])


class TestMechanicsFreezeAndDayRest(unittest.TestCase):
    def _events_freeze_then_run(self, run_ts):
        return [
            Event(ts=T("09:10"), type=EventType.REGISTER_TARGET, eid="T",
                  payload=dict(target_id="T1", client_id="R1", symbol="600001.SH",
                              desired_lots=1, limit_cents=P("10.00"),
                              freeze_at=T("10:00"), tif="IOC")),
            Event(ts=T("09:20"), type=EventType.QUOTE, eid="Q",
                  payload=dict(commitment_id="C1", lender_id="L", alias_id="A",
                               batch_id="B", symbol="600001.SH", client_id="R1",
                               ref_lots=1, valid_until=T("15:00"))),
            Event(ts=T("09:25"), type=EventType.CONFIRM, eid="C",
                  payload=dict(lock_id="LK1", commitment_id="C1", confirm_id="CF1",
                               lender_id="L", alias_id="A", batch_id="B",
                               symbol="600001.SH", client_id="R1", lots=1,
                               valid_until=T("15:00"), dispatch=False)),
            Event(ts=run_ts, type=EventType.RUN_TARGET, eid="RUN",
                  payload=dict(target_id="T1", run_id="R-TEST")),
        ]

    def test_run_before_freeze_does_not_send(self):
        eng = run(self._events_freeze_then_run(T("09:59")))
        self.assertEqual(eng.desk.orders, {})
        self.assertEqual(eng.desk.runs[-1].status, "BEFORE_FREEZE")

    def test_run_after_freeze_executes(self):
        eng = run(self._events_freeze_then_run(T("10:01")))
        self.assertEqual(len(eng.desk.orders), 1)
        self.assertEqual(eng.desk.runs[-1].status, "NO_FILL")  # 无买盘 IOC 撤单

    def test_day_order_rests_and_later_bid_fills_it(self):
        events = [
            Event(ts=T("09:30"), type=EventType.REGISTER_TARGET, eid="T",
                  payload=dict(target_id="T-D", client_id="R1", symbol="600005.SH",
                              desired_lots=2, limit_cents=P("10.00"),
                              freeze_at=T("09:30"), tif="DAY",
                              venues=["V1"])),
            Event(ts=T("09:31"), type=EventType.CONFIRM, eid="C",
                  payload=dict(lock_id="LK-D", commitment_id="C-D", confirm_id="CF-D",
                               lender_id="L", alias_id="A", batch_id="B-D",
                               symbol="600005.SH", client_id="R1", lots=2,
                               valid_until=T("15:00"), dispatch=False)),
            Event(ts=T("09:32"), type=EventType.RUN_TARGET, eid="R1",
                  payload=dict(target_id="T-D", run_id="D-RUN1")),
            Event(ts=T("09:40"), type=EventType.BID_ADD, eid="B1",
                  payload=dict(bid_id="B1", venue="V1", symbol="600005.SH",
                               price_cents=P("10.00"), lots=1)),
            Event(ts=T("09:41"), type=EventType.BID_ADD, eid="B2",
                  payload=dict(bid_id="B2", venue="V1", symbol="600005.SH",
                               price_cents=P("10.01"), lots=1)),
        ]
        eng = run(events)
        self.assertEqual(eng.violations, [])
        self.assertEqual(len(eng.desk.fills), 2)
        self.assertEqual(sum(f.lots for f in eng.desk.fills), 2)
        order = next(iter(eng.desk.orders.values()))
        self.assertEqual(order.status, OrderStatus.FILLED)
        # 第一笔吃价优的 B2（10.01 元 = 1001 分），第二笔吃 B1（10.00 = 1000 分）
        prices = sorted(f.price_cents for f in eng.desk.fills)
        self.assertEqual(prices, [1000, 1001])
        lock = eng.room.locks["LK-D"]
        self.assertEqual((lock.filled, lock.reserved), (2, 0))

    def test_exclusive_policy_waits_when_not_enough(self):
        from lending_desk.market import Market
        from lending_desk.desk import ExecutionDesk
        room = LendingRoom()
        room.confirm_lock(
            lock_id="LKX", commitment_id="CX", confirm_id="CFX",
            lender_id="L", alias_id="A", batch_id="BX", symbol="S",
            client_id="POOL", lots=1, ts=T("09:30"), valid_until=T("15:00"),
        )
        desk = ExecutionDesk(room, Market(("V1", "V2")))
        desk.add_target(Target(
            target_id="G1", client_id="RD-G1", symbol="S", desired_lots=2,
            limit_cents=P("10.00"), freeze_at=T("09:30"), tif="IOC",
            venues=["V1"], priority=1))
        rec_excl = desk.run_target("G1", T("09:35"), run_id="EX", policy="exclusive")
        self.assertEqual(rec_excl.status, "WAITING_EXCLUSIVE")
        self.assertEqual(desk.orders, {})  # 不足额绝不发单
        rec_seg = desk.run_target("G1", T("09:36"), run_id="SEG", policy="segmented")
        self.assertEqual(rec_seg.status, "NO_FILL")  # 分段可发 1 手，无买盘 IOC 释放
        self.assertEqual(len(desk.orders), 1)
        self.assertEqual(room.locks["LKX"].uncovered_at(T("09:37")), 1)


class TestAllSpecsAndReport(unittest.TestCase):
    def test_build_results_all_clean_and_deterministic(self):
        results = build_results()
        self.assertEqual(len(results), len(SPECS))
        for r in results:
            self.assertEqual(r.engine.violations, [], msg=r.scenario_id)
            self.assertTrue(r.replay_digest_match, msg=f"{r.scenario_id} 回放不确定")
            self.assertTrue(r.source_report["all_no_double_support"], msg=r.scenario_id)
            # 独立第二遍摘要与 run_scenario 内部两遍之外再比一次
            eng3 = Simulation(r.engine.events).run()
            self.assertEqual(state_digest(eng3), r.digest_a)

    def test_report_written_and_json_valid(self):
        results = build_results()
        with tempfile.TemporaryDirectory() as tmp:
            jp, mp = write_outputs(results, tmp)
            data = json.loads(jp.read_text(encoding="utf-8"))
            self.assertTrue(data["all_ok"])
            self.assertEqual(data["scenario_count"], len(SPECS))
            md = mp.read_text(encoding="utf-8")
            for sid in ("S0-ledger-room", "S1-normal-fill", "S3-partial-recall-rerun",
                        "S4-venue-removed-rerun", "S5-contention-window"):
                self.assertIn(sid, md)
            self.assertIn("券源无重复支撑", md)


if __name__ == "__main__":
    unittest.main(verbosity=2)

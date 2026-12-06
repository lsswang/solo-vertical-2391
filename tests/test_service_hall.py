"""S6 交易厅临时缩窗：服务时长切片、专用时钟、通行票、迁移的不变量断言。

运行：
    python3 -m unittest tests.test_service_hall -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from lending_desk.engine import Auditor, Simulation, state_digest  # noqa: E402
from lending_desk.model import (  # noqa: E402
    Event, EventType, OrderStatus, P, T, TimelineKind,
)
from lending_desk.service_hall import ServiceHall  # noqa: E402
from lending_desk.service_scenarios import (  # noqa: E402
    service_hall_events, shrink_pass_events, transfer_events,
    inspect_service_hall,
)


def run(events):
    return Simulation(events).run()


class TestServiceHallClockAndSlices(unittest.TestCase):
    def setUp(self):
        self.eng = run(service_hall_events())
        self.insp = inspect_service_hall(self.eng)

    def test_no_audit_violation_and_deterministic(self):
        self.assertEqual(self.eng.violations, [])
        self.assertEqual(Auditor.audit(self.eng, self.eng.end_ts), [])
        again = run(service_hall_events())
        self.assertEqual(state_digest(again), state_digest(self.eng))

    def test_hall_halfday_close_reopen_splits_sessions(self):
        # 半日缩窗：A 场被切成「常规段（截至 11:00）」+「再开放段（13:00 起）」。
        a_sessions = [s for s in self.insp["sessions"] if s["venue"] == "A"]
        self.assertEqual(
            [(s["open_clock"], s["close_clock"], s["kind"]) for s in a_sessions],
            [("09:30:00", "11:00:00", "REGULAR"),
             ("13:00:00", "15:00:00", "REOPENED")],
        )
        closure = self.insp["closures"][0]
        self.assertEqual(
            (closure["permit_id"], closure["announcement_id"],
             closure["contract_id"], closure["close_clock"],
             closure["reopen_clock"]),
            ("PERMIT-HALT-1", "ANN-HALF-DAY", "OPEN-CONTRACT-A",
             "11:00:00", "13:00:00"),
        )

    def test_resting_orders_keep_history_across_close_reopen(self):
        # 关厅不撤单：11:00 两条挂单都有 SUSPENDED，13:00 同批 RESUMED，order_id 不变。
        kinds = {}
        for ev in self.insp["timeline"]:
            kinds.setdefault(ev["order_id"], []).append(ev["kind"])
        oa = next(o for o in self.insp["orders"] if o["target_id"] == "T-A")
        ob = next(o for o in self.insp["orders"] if o["target_id"] == "T-B")
        self.assertIn("HALL_SUSPENDED", kinds[oa["order_id"]])
        self.assertIn("HALL_RESUMED", kinds[oa["order_id"]])
        self.assertIn("HALL_SUSPENDED", kinds[ob["order_id"]])
        self.assertIn("HALL_RESUMED", kinds[ob["order_id"]])
        # 再开放仍是同一批历史：没有新建任何委托（全程只有两张单）。
        self.assertEqual(len(self.insp["orders"]), 2)

    def test_service_slices_clip_closure_and_follow_real_state_span(self):
        # 未还原挂单计入哪一期：每张单被关厅切成两片，11:00-13:00 的 2 小时不计入。
        slices = self.insp["service_slices"]
        # 所有切片都落在开放区间内，绝不跨关厅段。
        for s in slices:
            self.assertFalse(
                s["start_clock"] < "11:00:00" < s["end_clock"]
                or s["start_clock"] < "13:00:00" < s["end_clock"]
                or ("11:00:00" < s["start_clock"] < "13:00:00"),
                f"切片闯入关厅区间: {s}",
            )
        # 关厅等待 7200 秒被明确裁出（两张单各 2 小时）。
        self.assertEqual(self.insp["suspended_seconds"], 2 * 7200)
        # T-A（部分成交后续挂 1 手）：09:42-11:00 与 13:00-13:45 两段，均按剩余 1 手。
        ta_slices = [s for s in slices if s["commitment_id"] == "C-A"]
        self.assertEqual(
            [(s["start_clock"], s["end_clock"], s["lots"]) for s in ta_slices],
            [("09:42:00", "11:00:00", 1), ("13:00:00", "13:45:00", 1)],
        )
        self.assertEqual(sum(s["seconds"] for s in ta_slices), 4680 + 2700)

    def test_partial_fill_split_uses_remaining_lots(self):
        # 部分成交点把在途跨度按剩余手数切：T-B 未成交始终 2 手；T-A 成交后按 1 手续切。
        ob = next(o for o in self.insp["orders"] if o["target_id"] == "T-B")
        self.assertEqual((ob["qty"], ob["filled"], ob["status"]),
                         (2, 0, OrderStatus.CANCELLED.value))
        cb_slices = [s for s in self.insp["service_slices"]
                     if s["commitment_id"] == "C-B"]
        self.assertTrue(all(s["lots"] == 2 for s in cb_slices))

    def test_real_cancel_point_recorded_not_end_of_day_bill(self):
        # 只改一笔在途单的真实撤销点：T-B 在 13:30 撤销，而不是按 15:00 收市账单。
        ob = next(o for o in self.insp["orders"] if o["target_id"] == "T-B")
        self.assertEqual(ob["terminal_clock"], "13:30:00")
        self.assertEqual(ob["status"], OrderStatus.CANCELLED.value)
        cancel_ev = next(e for e in self.insp["timeline"]
                         if e["kind"] == TimelineKind.CANCELLED.value)
        self.assertEqual(cancel_ev["clock"], "13:30:00")
        self.assertEqual(cancel_ev["order_id"], ob["order_id"])
        # 撤销释放锁量回池，券源不变量仍成立。
        lock_b = self.eng.room.locks["LK-B"]
        self.assertEqual((lock_b.filled, lock_b.reserved), (0, 0))
        # 服务切片的终点正是撤销点，不含 13:30 之后。
        cb_last = [s for s in self.insp["service_slices"]
                   if s["commitment_id"] == "C-B"][-1]
        self.assertEqual(cb_last["end_clock"], "13:30:00")

    def test_pass_issued_and_next_intention_enters_paper_replay(self):
        # 先正常发票：通行票 09:40-14:30，被 T-A 的委托实际占用。
        p = self.insp["passes"][0]
        self.assertEqual(
            (p["pass_id"], p["start_clock"], p["end_clock"], p["end_state"]),
            ("PASS-A", "09:40:00", "14:30:00", "ISSUED"),
        )
        # 收市后票到期，但未发生过缩窗。
        self.assertEqual(p["status"], "EXPIRED")
        self.assertTrue(p["used_order_ids"])
        # 09:42 的下一意向在票窗内：不是 PASS_WINDOW_CLOSED，能进入纸面回放并真实挂单。
        run_a = next(r for r in self.eng.desk.runs if r.run_id == "S6-RA")
        self.assertNotEqual(run_a.status, "PASS_WINDOW_CLOSED")
        self.assertTrue(run_a.order_ids)
        # 13:45 的成交在窗内，T-A 最终 2 手全部达成。
        ta = next(o for o in self.insp["orders"] if o["target_id"] == "T-A")
        self.assertEqual((ta["filled"], ta["status"]), (2, OrderStatus.FILLED.value))

    def test_bid_during_closure_does_not_match(self):
        # 关厅期间即便买盘到达也不撮合（构造一条反事实：11:30 到价买盘）。
        events = service_hall_events()
        events.insert(
            len(events) - 2,
            Event(T("11:30"), EventType.BID_ADD, "GHOST",
                  payload=dict(bid_id="B-GHOST", venue="A",
                               symbol="600016.SH", price_cents=P("10.00"), lots=1)),
        )
        eng = run(events)
        ghost = eng.market.venues["A"].bids["B-GHOST"]
        # 关厅中买盘一直挂到再开放；11:30 没有产生任何成交。
        self.assertTrue(all(f.ts != T("11:30") for f in eng.desk.fills))
        self.assertEqual(ghost.remaining, 1)


class TestShrinkPass(unittest.TestCase):
    def setUp(self):
        self.eng = run(shrink_pass_events())
        self.insp = inspect_service_hall(self.eng)

    def test_pass_shrunk_with_unchanged_order_material(self):
        p = self.insp["passes"][0]
        # 收市后到期，但「曾缩窗」的处置状态保留为 SHRUNK，不被到期覆盖。
        self.assertEqual(p["end_state"], "SHRUNK")
        self.assertEqual(p["status"], "EXPIRED")
        self.assertEqual(p["end_clock"], "10:45:00")
        self.assertEqual(p["shrink_history"][0]["old_end_clock"], "14:30:00")
        # 挂单材料不变：锁量、委托、买盘与主剧情同构（仍是同样两张委托）。
        self.assertEqual(len(self.insp["orders"]), 2)
        self.assertEqual(
            sorted((o["qty"], o["lock_id"]) for o in self.insp["orders"]),
            sorted([(2, "LK-A"), (2, "LK-B")]),
        )

    def test_late_intention_blocked_but_unpass_order_completes(self):
        # 缩窗后 13:15 的 T-A 意向被授权时窗闸门挡住，不能进回放。
        late = next(r for r in self.eng.desk.runs if r.run_id == "S6S-RA-LATE")
        self.assertEqual(late.status, "PASS_WINDOW_CLOSED")
        # T-A 只靠 13:45 买盘补成第 2 手（其在途挂单本身在 09:35 已发，不受新意向闸门限制）。
        ta = next(o for o in self.insp["orders"] if o["target_id"] == "T-A")
        self.assertEqual(ta["status"], OrderStatus.FILLED.value)
        # 从未领票的 T-B 不受闸门影响，13:45 买盘到达照常补撮合（部分成交 1 手）。
        tb = next(o for o in self.insp["orders"] if o["target_id"] == "T-B")
        self.assertEqual(tb["filled"], 1)
        self.assertEqual(tb["status"], OrderStatus.PARTIAL.value)

    def test_shrink_cannot_extend_window(self):
        hall = ServiceHall(("A",))
        hall.issue_pass(pass_id="P", venue="A", client_id="R", target_id="T",
                        start_ts=T("09:40"), end_ts=T("14:30"), issued_ts=T("09:40"))
        with self.assertRaises(Exception):
            hall.shrink_pass("P", T("14:45"), T("10:00"))


class TestTransferToBackup(unittest.TestCase):
    def setUp(self):
        self.eng = run(transfer_events())
        self.insp = inspect_service_hall(self.eng)

    def test_backup_session_occupied_only_from_1230(self):
        b_sessions = [s for s in self.insp["sessions"] if s["venue"] == "B"]
        self.assertEqual(
            [(s["session_id"], s["open_clock"], s["close_clock"], s["kind"])
             for s in b_sessions],
            [("B-BACKUP-1", "12:30:00", "14:00:00", "BACKUP")],
        )
        # B 场没有 09:30 的常规段（早开也不提前占 A 场节拍）。
        self.assertFalse(any(s["kind"] == "REGULAR" for s in b_sessions))

    def test_partial_fill_separated_before_transfer(self):
        # 已部分成交的 T-A：成交的 1 手留在 A 场，仅余 1 手迁移。
        original = next(o for o in self.insp["orders"]
                        if o["target_id"] == "T-A" and o["venue"] == "A")
        cont = next(o for o in self.insp["orders"]
                    if o["target_id"] == "T-A" and o["venue"] == "B")
        self.assertEqual(original["status"], OrderStatus.TRANSFERRED.value)
        self.assertEqual((original["filled"], original["remaining"]), (1, 1))
        self.assertEqual(cont["transfer_of"], original["order_id"])
        self.assertEqual((cont["qty"], cont["status"]), (1, OrderStatus.FILLED.value))
        # 同一锁券/合约链不换。
        self.assertEqual(cont["lock_id"], "LK-A")
        self.assertEqual(cont["commitment_id"], "C-A")

    def test_unfilled_order_fully_transferable(self):
        original = next(o for o in self.insp["orders"]
                        if o["target_id"] == "T-B" and o["venue"] == "A")
        cont = next(o for o in self.insp["orders"]
                    if o["target_id"] == "T-B" and o["venue"] == "B")
        self.assertEqual((original["filled"], original["remaining"]), (0, 2))
        self.assertEqual((cont["qty"], cont["filled"]), (2, 2))
        tr = next(t for t in self.insp["transfers"]
                  if t["order_id"] == original["order_id"])
        self.assertEqual((tr["from_venue"], tr["to_venue"], tr["lots"],
                          tr["to_session_id"]),
                         ("A", "B", 2, "B-BACKUP-1"))

    def test_no_double_reservation_and_audit_clean(self):
        # 迁移续段接棒同一锁段预留，不发生双重占用。
        self.assertEqual(self.eng.violations, [])
        self.assertEqual(Auditor.audit(self.eng, self.eng.end_ts), [])
        lock_a = self.eng.room.locks["LK-A"]
        lock_b = self.eng.room.locks["LK-B"]
        # 两把锁最终都全部被成交覆盖、无在途预留。
        self.assertEqual((lock_a.lots, lock_a.filled, lock_a.reserved), (2, 2, 0))
        self.assertEqual((lock_b.lots, lock_b.filled, lock_b.reserved), (2, 2, 0))

    def test_service_duration_split_across_venues_and_contracts(self):
        groups = {(g["venue"], g["commitment_id"]): g
                  for g in self.insp["duration"]["by_venue_contract"]}
        # A 场切片只到关厅/迁移点；B 场备用时段切片独立成组。
        self.assertIn(("A", "C-A"), groups)
        self.assertIn(("B", "C-A"), groups)
        self.assertIn(("B", "C-B"), groups)
        b_cb = groups[("B", "C-B")]
        # T-B 的 2 手在 B 场 12:36-12:40 服务 240 秒，手·秒 = 480。
        self.assertEqual(b_cb["open_seconds"], 240)
        self.assertEqual(b_cb["lot_seconds"], 480)

    def test_transfer_timeline_readback_from_single_entry(self):
        # 从原场单号一个入口即可回读迁移 + 备用场再开放的完整链。
        original_id = next(o["order_id"] for o in self.insp["orders"]
                           if o["target_id"] == "T-B" and o["venue"] == "A")
        chain = self.eng.hall.events_of(original_id)
        kinds = [e.kind for e in chain]
        self.assertIn(TimelineKind.TRANSFERRED, kinds)
        self.assertIn(TimelineKind.REOPENED, kinds)
        self.assertIn(TimelineKind.FILLED, kinds)


class TestServiceHallGuards(unittest.TestCase):
    def test_close_twice_or_reopen_open_hall_rejected(self):
        hall = ServiceHall(("A",))
        hall.close_hall("A", T("11:00"), permit_id="P",
                        announcement_id="N", contract_id="C")
        with self.assertRaises(Exception):
            hall.close_hall("A", T("11:05"), permit_id="P",
                            announcement_id="N", contract_id="C")
        hall.reopen_hall("A", T("13:00"))
        with self.assertRaises(Exception):
            hall.reopen_hall("A", T("13:05"))

    def test_cancel_terminal_order_rejected(self):
        eng = run(service_hall_events())
        filled = next(o for o in eng.desk.orders.values()
                      if o.status == OrderStatus.FILLED)
        with self.assertRaises(Exception):
            eng.desk.cancel_open_order(filled.order_id, T("14:00"))

    def test_transfer_terminal_order_rejected(self):
        eng = run(service_hall_events())
        cancelled = next(o for o in eng.desk.orders.values()
                         if o.status == OrderStatus.CANCELLED)
        with self.assertRaises(Exception):
            eng.desk.transfer_order(cancelled.order_id, "B", T("14:00"),
                                    to_session_id="B-BACKUP-1")


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""DAY 委托先占用后待成交，只有后来价格对上才实成。"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lending_desk.engine import Simulation
from lending_desk.model import Event, EventType, OrderStatus, P, T

events = [
    Event(T("09:30"), EventType.REGISTER_TARGET, "T",
          dict(target_id="TARGET", client_id="Paper", symbol="SYN", desired_lots=1,
               limit_cents=P("10.00"), freeze_at=T("09:30"), tif="DAY", venues=["V1"])),
    Event(T("09:31"), EventType.CONFIRM, "C",
          dict(lock_id="LOCK", commitment_id="CMT", confirm_id="CF", lender_id="L",
               alias_id="A", batch_id="B", symbol="SYN", client_id="Paper", lots=1,
               valid_until=T("15:00"), dispatch=False)),
    Event(T("09:32"), EventType.RUN_TARGET, "RUN",
          dict(target_id="TARGET", run_id="Paper-Run")),
]
prior = Simulation(events).run()
assert prior.desk.fills == []
later = Event(T("09:40"), EventType.BID_ADD, "PAPER-BID",
              dict(bid_id="BID", venue="V1", symbol="SYN", price_cents=P("10.00"), lots=1))
final = Simulation(events + [later]).run()
order = next(iter(final.desk.orders.values()))
assert order.status == OrderStatus.FILLED and len(final.desk.fills) == 1
assert final.desk.fills[0].ts == T("09:40")
print("The resting DAY order counts as a fill only after a matching paper bid.")

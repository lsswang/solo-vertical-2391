"""借券核定间 + 模拟卖单台（仅假行情、本地回放）。

公共入口：
- ``build_results()``：构建并回放全部剧情，返回 ScenarioResult 列表；
- ``run_demo``（run_demo.py）：生成控制台报告与 output/report.{json,md}；
- ``python3 -m unittest discover -s tests``：运行不变量与剧情断言。
"""

from .engine import Auditor, Simulation, run_scenario
from .model import LOT_SIZE, Event, EventType, P, T, clock, yuan
from .scenarios import SPECS, build_results
from .service_hall import ServiceHall
from .service_scenarios import run_service_scenarios

__all__ = [
    "Auditor", "Simulation", "run_scenario", "LOT_SIZE",
    "Event", "EventType", "P", "T", "clock", "yuan",
    "SPECS", "build_results",
    "ServiceHall", "run_service_scenarios",
]

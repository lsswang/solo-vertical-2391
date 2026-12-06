"""把回放结果渲染成中文 Markdown 报告并落盘 JSON。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .engine import ScenarioResult, to_jsonable
from .model import clock, yuan


def result_to_dict(r: ScenarioResult) -> dict[str, Any]:
    return {
        "scenario_id": r.scenario_id,
        "title": r.title,
        "description": r.description,
        "audit": {
            "violations": r.engine.violations,
            "step_audit_count": len(r.engine.step_audits),
            "replay_deterministic": r.replay_digest_match,
            "all_no_double_support": r.source_report["all_no_double_support"],
        },
        "source_report": r.source_report,
        "inspect": to_jsonable(r.inspect),
        "step_audits": r.engine.step_audits,
        "events": [
            {"eid": e.eid, "ts": e.ts, "clock": clock(e.ts),
             "type": e.type.value, "payload": to_jsonable(e.payload)}
            for e in r.engine.events
        ],
    }


def _table(headers: list[str], rows: list[list[Any]]) -> str:
    if not rows:
        return "（无）\n"
    lines = ["| " + " | ".join(headers) + " |",
             "| " + " | ".join(["---"] * len(headers)) + " |"]
    for row in rows:
        lines.append("| " + " | ".join(str(c) for c in row) + " |")
    return "\n".join(lines) + "\n"


def _coverage_md(cov: list[dict]) -> str:
    out = ["### 承诺覆盖查询（一笔承诺覆盖了哪张成交、还余多少）\n"]
    for c in cov:
        out.append(
            f"- **{c['commitment_id']}**（{c['lender_id']}/{', '.join(c['alias_ids'])}"
            f" / 批次 {c['batch_id']} / {c['symbol']} / 归属 {c['client_id']}）："
            f"报价参考 {c['quoted_lots']} 手 → 正式锁 {c['locked_lots']} 手"
            f"（收回 {c['recalled_lots']} 手"
            + (f"，收回时刻 {', '.join(c['recall_clocks'])}" if c["recall_clocks"] else "")
            + f"）→ 成交覆盖 {c['filled_lots']} 手、在途未回预留 {c['reserved_lots']} 手、"
            f"还没调用的可用 {c['available_lots']} 手。"
        )
        if c["covered_fills"]:
            rows = [[f["fill_id"], f["clock"], f["venue"], f["price"], f["lots"],
                     f["target_id"], f["order_id"], f["lock_id"]]
                    for f in c["covered_fills"]]
            out.append("\n覆盖的成交：\n")
            out.append(_table(
                ["成交号", "时刻", "场所", "成交价", "手数", "目标", "卖单", "锁段"], rows))
        else:
            out.append("\n覆盖的成交：无（未产生真实卖出）。\n")
        if c["orders"]:
            rows = [[o["order_id"], o["clock"], o["venue"], o["tif"], o["qty"],
                     o["filled"], o["remaining"], o["status"], o["lock_id"]]
                    for o in c["orders"]]
            out.append("该承诺链上的纸面委托：\n")
            out.append(_table(
                ["委托号", "时刻", "场所", "TIF", "发单手数", "已成", "未回", "状态", "锁段"], rows))
    return "\n".join(out) + "\n"


def _runs_md(inspect: dict) -> str:
    runs = inspect.get("runs", [])
    if not runs:
        return ""
    out = ["### 策略执行 / 复办留痕\n"]
    rows = [[r["run_id"], r["target_id"], r["clock"], r["status"],
             r["filled_lots"], r["released_lots"],
             ", ".join(r["order_ids"]) or "—", r["message"]]
            for r in runs]
    out.append(_table(
        ["执行批次", "目标", "时刻", "结果", "成交手", "释放手", "委托", "说明"], rows))
    return "\n".join(out) + "\n"


def _fills_orders_md(inspect: dict) -> str:
    out = []
    fills = inspect.get("fills", [])
    if fills:
        out.append("### 分场成交（真实卖出）\n")
        rows = [[f["fill_id"], f["clock"], f["target_id"], f["client_id"],
                 f["venue"], f["bid_id"], f["price"], f["lots"],
                 f["lock_id"], f["alias_id"]] for f in fills]
        out.append(_table(
            ["成交号", "时刻", "目标", "客户组", "场所", "对手买盘", "成交价", "手数", "券源锁段", "出借别名"],
            rows))
    orders = inspect.get("orders", [])
    if orders:
        out.append("### 纸面卖单（整手 / 限价）\n")
        rows = [[o["order_id"], o["clock"], o["target_id"], o["venue"], o["limit"],
                 o["qty"], o["filled"], o["remaining"], o["tif"], o["status"], o["lock_id"]]
                for o in orders]
        out.append(_table(
            ["委托号", "时刻", "目标", "场所", "限价", "发单", "已成", "未回", "TIF", "状态", "券源"],
            rows))
    targets = inspect.get("targets", [])
    if targets:
        out.append("### 目标敞口与未达成意向\n")
        rows = [[t["target_id"], t["client_id"], t["symbol"],
                 "允许" if t.get("short_allowed", True) else "禁止",
                 t["limit_price"], t["freeze_clock"], t["desired_lots"], t["filled_lots"],
                 t["intention_remaining_lots"], t["open_order_lots"],
                 ", ".join(t["open_order_ids"]) or "—"]
                for t in targets]
        out.append(_table(
            ["目标", "客户/组", "股票", "允许卖空", "限价", "冻结时刻", "目标手", "已成交",
             "未成交短仓意向", "未回委托手", "未回委托号"], rows))
    return "\n".join(out) + "\n"


def _source_audit_md(sr: dict) -> str:
    out = ["### 整段回放券源核验（同一次券源不得重复支撑成交与未回委托）\n"]
    rows = []
    for l in sr["locks"]:
        rows.append([
            l["lock_id"], l["lender_id"], l["alias_id"], l["batch_id"],
            l["client_id"], l["confirmed_lots"], l["recalled_lots"],
            l["active_lots"], l["landed_lots"], l["open_reserved_lots"],
            l["released_lots"], l["uncovered_available_lots"],
            "✅" if l["no_double_support"] else "❌",
        ])
    out.append(_table(
        ["锁段", "出借方", "别名", "批次", "归属", "确认", "收回", "有效",
         "落地成交", "在途预留", "已释放", "可用余量", "不重复"],
        rows))
    out.append(
        f"\n汇总：正式确认 {sr['total_confirmed_lots']} 手，收回 "
        f"{sr['total_recalled_lots']} 手，落地成交 {sr['total_landed_lots']} 手，"
        f"终点发出未回委托预留 {sr['total_open_reserved_lots']} 手；"
        f"逐锁段 `成交+在途 ≤ 有效锁`：**{'全部通过 ✅' if sr['all_no_double_support'] else '存在违规 ❌'}**。\n"
    )
    return "\n".join(out) + "\n"


def _strategy_md(inspect: dict) -> str:
    sc = inspect.get("strategy_choice")
    if not sc:
        return ""
    out = ["### 策略选择与时窗结论\n"]
    out.append(f"- 选定策略：**{sc['chosen']}**。{sc['rationale']}\n")
    ro = sc.get("required_outcomes", {})
    if ro:
        out.append(
            "- 时窗硬约束核验：两组各至少 1 手 = "
            f"**{ro.get('both_groups_at_least_one_lot')}**；全窗口正式可锁 "
            f"{ro.get('total_confirmed_lock_lots')} 手；真实成交 "
            f"{ro.get('real_fills_lots')} 手；未成交短仓意向 "
            f"{ro.get('unfilled_short_intention_lots')} 手；终点未回委托占用 "
            f"{ro.get('outstanding_order_lots')} 手；券源不重复 = "
            f"**{ro.get('no_double_support')}**。\n"
        )
    out.append(f"- 松开借券的去向：{sc.get('released_coupon_who_uses_it')}\n")
    alt = sc.get("alternative_exclusive_replay", {})
    if alt:
        out.append(
            f"- 备选「独占足额」策略独立回放：审计干净 = **{alt.get('audit_clean')}**，"
            f"落地 {alt.get('landed_lots')} 手、在途预留 {alt.get('open_reserved_lots')} 手"
            "（本脚本的显式分步在两种策略下终点一致；独占策略的足额闸门由单元测试覆盖）。\n"
        )
    return "\n".join(out) + "\n"


def _ledger_room_md(inspect: dict) -> str:
    out = ["### 核定间流水与批次更新\n"]
    events = inspect.get("ledger_events", [])
    rows = [[e.get("ts") and clock(e["ts"]), e["kind"], e.get("message", "")] for e in events]
    out.append(_table(["时刻", "类型", "内容"], rows))
    guard = inspect.get("reference_guard")
    if guard:
        out.append("### 参考量双花护栏（独立小账本回放）\n")
        out.append(
            f"- 报价参考量：{guard['quote_ref_lots']} 手；正式确认前，"
            f"R-X/R-Y 可调用锁段均为：{guard['segments_before_confirm']}（报价不可作可靠券源）。\n"
            f"- 超分预留 3 手（仅锁 2 手）被拦截：**{guard['overreserve_blocked']}**；"
            f"同一锁段被第二个客户再预留 1 手被拦截：**{guard['same_segment_second_client_blocked']}**。\n"
            f"- 拦截信息：`{guard['guard_message']}`\n"
        )
    snap = inspect.get("room_snapshot", {})
    if snap.get("batches"):
        out.append("### 共享批次数量更新\n")
        brows = []
        for b in snap["batches"]:
            upd = "；".join(
                f"{u['clock']} {u['alias_id']} 确认+{u['lots_added']}：{u['before']}→{u['after']}"
                for u in b["updates"]
            )
            brows.append([b["batch_id"], b["lender_id"], b["symbol"],
                           ", ".join(b["aliases"]), b["confirmed_lots"], upd or "—"])
        out.append(_table(["批次", "出借方", "股票", "接单别名", "批次确认量", "确认更新链"], brows))
    return "\n".join(out) + "\n"


def render_markdown(results: list[ScenarioResult]) -> str:
    ok_all = all(
        not r.engine.violations and r.replay_digest_match
        and r.source_report["all_no_double_support"]
        for r in results
    )
    lines: list[str] = [
        "# 借券核定间 × 模拟卖单台 —— 本地整段回放报告",
        "",
        "> 仅跑假行情：所有买盘、报价、锁券均为脚本事件；数量单位为「手」（1 手=100 股），"
        "价格单位为元/股（内部按分整数计算）。",
        "",
        f"**总核验结论：{'全部剧情通过：券源无重复支撑、两遍回放状态一致 ✅' if ok_all else '存在失败项 ❌'}**",
        "",
        "| 剧情 | 标题 | 审计违规 | 回放一致 | 券源不重复 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for r in results:
        lines.append(
            f"| {r.scenario_id} | {r.title} | {len(r.engine.violations)} | "
            f"{'✅' if r.replay_digest_match else '❌'} | "
            f"{'✅' if r.source_report['all_no_double_support'] else '❌'} |"
        )
    lines.append("")
    lines.append("## 业务规则落点对照")
    lines.append("")
    lines.append("- **报价 vs 锁券**：`QUOTE` 只记参考量，`LendingRoom.segments_for` 只返回 `Lock`；"
                 "S0 与护栏测试证明参考量不能给两个客户充当可靠券源。")
    lines.append("- **客户与批次来源**：每张 Lock / Order / Fill 都带 client、lender、alias、batch、commitment 全链。")
    lines.append("- **同出借方两别名共享批次**：S0/S3 中 `L1-A`、`L1-B` 引用同一 `B-...`，批次确认量随确认更新。")
    lines.append("- **四种量态**：报价参考量、已为谁锁的量（Lock.client）、还没调用的可用量（uncovered）、收回时刻（Recall.ts）。")
    lines.append("- **整手限价发单 + 分场成交 + 未用释放**：S1 两场成交；S2 限价不满足 0 成交不记卖出并释放。")
    lines.append("- **复办**：S3 只撤部分锁券后复办、S4 只拿掉场所买盘后复办，各对同一目标执行一次。")
    lines.append("- **时窗竞争 S5**：分段发单策略；真实成交 2 手、G2 短仓意向余 1、V1 未回委托 1；"
                 "松开的 LK-D1 1 手在 09:45 由 G1 复办成交。")
    lines.append("- **整段回放核验**：每个事件后审计 + 终点按订单/成交原始记录独立重算 + 两遍确定性摘要比对。")
    lines.append("")

    for r in results:
        lines.append("---")
        lines.append("")
        lines.append(f"## {r.scenario_id} · {r.title}")
        lines.append("")
        lines.append(r.description)
        lines.append("")
        if r.engine.violations:
            lines.append("### ❌ 审计违规")
            for v in r.engine.violations:
                lines.append(f"- {v}")
            lines.append("")
        insp = r.inspect
        if r.scenario_id == "S0-ledger-room":
            lines.append(_ledger_room_md(insp))
        else:
            lines.append(_strategy_md(insp))
            lines.append(_runs_md(insp))
            lines.append(_fills_orders_md(insp))
            lines.append(_coverage_md(insp.get("coverage", [])))
        lines.append(_source_audit_md(r.source_report))
        lines.append(
            f"回放确定性：两遍独立回放状态摘要{'完全一致 ✅' if r.replay_digest_match else '不一致 ❌'}；"
            f"逐步审计 {len(r.engine.step_audits)} 个事件步。"
        )
        lines.append("")
    return "\n".join(lines)


def write_outputs(results: list[ScenarioResult], outdir: str | Path = "output") -> tuple[Path, Path]:
    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_by": "lending_desk local replay",
        "scenario_count": len(results),
        "all_ok": all(
            not r.engine.violations and r.replay_digest_match
            and r.source_report["all_no_double_support"]
            for r in results
        ),
        "scenarios": [result_to_dict(r) for r in results],
    }
    json_path = out / "report.json"
    json_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8",
    )
    md_path = out / "report.md"
    md_path.write_text(render_markdown(results), encoding="utf-8")
    return json_path, md_path

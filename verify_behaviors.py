#!/usr/bin/env python3
"""命令面板六项修复的独立行为自检（不依赖 pytest）。

运行：``python verify_behaviors.py``（从仓库根目录或任意目录均可）。
逐条调用 15 个公开入口的 ``f(1)`` 确定性演示报告，断言 ``ok`` 与
``checks`` 全绿，并对六项不变量的关键证据做直接校验；全部通过退出码 0。
仓库自带的 ``tests/test_cmdpalette.py`` 只是契约冒烟，
``tests/test_cmdpalette_behavior.py`` 是更完整的 pytest 回归。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import web.cmdpalette as m  # noqa: E402

ok = True


def check(name, cond, detail=""):
    global ok
    status = "PASS" if cond else "FAIL"
    if not cond:
        ok = False
    print(f"[{status}] {name} {detail}")


ENTRIES = [
    "cmd_incremental_filter", "cmd_selection_follow", "cmd_ime_commit",
    "cmd_registry_order", "cmd_error_surface", "cmd_close_confirm",
    "load_cmdpalette", "build_cmdpalette", "render_cmdpalette",
    "validate_cmdpalette", "metrics_cmdpalette", "audit_cmdpalette",
    "fallback_cmdpalette", "determinism_cmdpalette", "replay_cmdpalette",
]

print("== 0. 15 个入口 f(1) 返回 ok=True 且 checks 全绿、可 JSON 序列化 ==")
reports = {}
for name in ENTRIES:
    r = getattr(m, name)(1)
    reports[name] = r
    json.dumps(r, ensure_ascii=False)
    green = isinstance(r, dict) and r.get("ok") is True \
        and r.get("checks") and all(bool(v) for v in r["checks"].values())
    bad = [k for k, v in r.get("checks", {}).items() if not bool(v)]
    check(f"{name}(1)", green, f"bad={bad}" if bad else "")

print("\n== 1. 过滤按增量化 ==")
inc = reports["cmd_incremental_filter"]
check("240 候选", inc["candidate_count"] >= 200)
check("前缀链走增量路径",
      inc["incremental"]["steps"][0]["path"] == "full-scan"
      and all(s["path"] == "incremental-narrow"
              for s in inc["incremental"]["steps"][1:]))
check("增量评估量 < 朴素全量重建",
      inc["incremental"]["evaluations"] < inc["naive"]["evaluations"],
      f"{inc['incremental']['evaluations']} vs {inc['naive']['evaluations']}")
check("工作量减少 >= 60%", inc["work_reduction_ratio"] >= 0.60,
      f"ratio={inc['work_reduction_ratio']}")
check("增量结果 == 全量过滤", inc["final_matches"] == ["git-15"])
check("非前缀编辑回退全量扫描",
      inc["edit_case"]["path"] == "full-scan"
      and len(inc["edit_case"]["match_ids"]) >= 10,
      f"path={inc['edit_case']['path']} ids={inc['edit_case']['match_ids']}")

print("\n== 2. 选中按可视跟随 / 回车执行高亮项 ==")
sel = reports["cmd_selection_follow"]
t10 = sel["trajectory_down_10"][-1]
check("下移 10 次选中下标 10", t10["index"] == 10)
check("滚动精确跟随到 160px", abs(t10["scroll_top"] - 160.0) < 1e-6,
      f"scroll={t10['scroll_top']}")
check("选中项始终可见", all(t["visible"] for t in sel["trajectory_down_10"]))
check("旧实现第 10 项不跟随（视口外）",
      sel["legacy_contrast"]["selected_visible"] is False)
check("回车执行高亮项 sel-10",
      sel["success_enter_case"]["executed_id"] == "sel-10"
      and sel["success_enter_case"]["closed"] is True)
check("旧实现回车执行首项 sel-00（错误对照）",
      sel["legacy_contrast"]["enter_executed_id"] == "sel-00")

print("\n== 3. 输入按组合结束 ==")
ime = reports["cmd_ime_commit"]
check("组合中途无拼音过滤", ime["filter_log"] == ["你好"],
      f"log={ime['filter_log']}")
check("提交后命中三条中文命令",
      set(ime["committed_match_ids"]) == {
          "ime-greeting-cn", "ime-palette-cn", "ime-hello-en"})
check("旧实现每片段都过滤（3 次）",
      ime["legacy_contrast"]["filters_during_composition"] == 3)
check("拼音音节片段不命中中文目标",
      ime["legacy_contrast"]["chinese_targets_found_by_syllable"] is False)
check("组合取消保留原查询 git",
      ime["cancel_case"]["kept_query"] == "git"
      and ime["cancel_case"]["filter_log"] == ["git"])
check("普通逐字输入仍实时过滤",
      ime["normal_typing_case"]["filter_log"] == ["g", "gi", "git"])

print("\n== 4. 结果按注册顺序 ==")
reg = reports["cmd_registry_order"]
manifest_order = reg["manifest_registration_order"]
check("两条到达轨迹顺序不同",
      reg["trace_a"]["arrival_order"] != reg["trace_b"]["arrival_order"])
check("旧实现快捷序号随抖动变化",
      reg["trace_a"]["legacy_quick_numbers"] != reg["trace_b"]["legacy_quick_numbers"])
check("修复后顺序恒为注册序",
      reg["trace_a"]["fixed_order"] == manifest_order
      and reg["trace_b"]["fixed_order"] == manifest_order)
check("64 条抖动轨迹全部稳定", reg["jitter_traces_stable"] == 64)
check("快捷序号稳定为 1..9",
      reg["trace_a"]["fixed_quick_numbers"] == reg["trace_b"]["fixed_quick_numbers"])
check("过滤子集保持注册序",
      reg["filter_subset_case"]["order"]
      == [c for c in manifest_order if c in reg["filter_subset_case"]["order"]])

print("\n== 5. 错误按面板反馈 ==")
err = reports["cmd_error_surface"]
e = err["error_case"]["receipt"]["error"]
check("错误结构化（RuntimeError + 命令 id）",
      e["type"] == "RuntimeError" and e["command_id"] == "err-boom")
check("原始消息保留 ENOSPC", "ENOSPC" in e["message"])
check("失败后面板保持打开", err["error_case"]["panel_open"] is True)
check("错误横幅在面板内可见", err["error_case"]["banner"]["visible"] is True
      and "ENOSPC" in err["error_case"]["banner"]["message"])
check("旧实现先关面板再抛错、错误不可见",
      err["legacy_contrast"]["panel_closed_before_execution"] is True
      and err["legacy_contrast"]["error_rendered_in_panel"] is False)
check("改选正常命令恢复并关闭",
      err["recovery_case"]["ok"] is True and err["recovery_case"]["closed"] is True)

print("\n== 6. 关闭按执行确认 ==")
close = reports["cmd_close_confirm"]
sc = close["scenarios"]
check("成功执行后关闭（execution-confirmed）",
      sc["success_close"]["close_reason"] == "execution-confirmed")
check("失败保持打开", sc["failure_stay_open"]["closed"] is False
      and sc["failure_stay_open"]["error_type"] == "RuntimeError")
check("Esc 显式解散（dismissed，不执行）",
      sc["esc_dismiss"]["close_reason"] == "dismissed"
      and close["handler_call_counts"]["ok-save"] == 1)
check("危险命令确认后才执行并关闭",
      sc["confirm_execute"]["deleted"] == 240
      and sc["confirm_execute"]["close_reason"] == "execution-confirmed"
      and close["handler_call_counts"]["danger-wipe"] == 1)
check("确认取消不执行危险命令", sc["confirm_cancel"]["executed"] == 0)
check("旧实现乐观关闭不安全",
      close["legacy_contrast"]["order"] == "close-panel -> run-command")

print("\n== 7. 生命周期管线 ==")
check("metrics 六修复全绿", reports["metrics_cmdpalette"]["all_requirements_met"] is True)
au = reports["audit_cmdpalette"]
check("audit 好轨迹无错误发现", au["checks"]["good_trace_clean"] is True)
check("audit 识别全部六类旧反模式",
      au["checks"]["legacy_anti_patterns_detected"] is True,
      f"kinds={au['legacy_detected_kinds']}")
fb = reports["fallback_cmdpalette"]
check("fallback 损坏配置安全降级且模型合法",
      fb["degraded"] is True and m.validate_palette_data(fb["palette"])["valid"])
det = reports["determinism_cmdpalette"]
check("determinism 两次运行逐字段相等", det["deterministic"] is True)
rp = reports["replay_cmdpalette"]
check("replay 默认脚本全部应用、失败被隔离",
      rp["fully_replayed"] is True and len(rp["applied"]) == 9
      and [x["ok"] for x in rp["executions"]] == [False, True])

print()
print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)

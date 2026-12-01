"""命令面板六项修复的行为回归测试。

仓库自带的 ``tests/test_cmdpalette.py`` 只是 15 个 ``fn(1) is not None``
契约冒烟；本文件把任务简报中的六类事故逐条固化为针对
``web.cmdpalette`` 公开引擎与 ``f(1)`` 确定性演示报告的断言。
"""

import json

import pytest

import web.cmdpalette as mod


ENTRIES = [
    "cmd_incremental_filter", "cmd_selection_follow", "cmd_ime_commit",
    "cmd_registry_order", "cmd_error_surface", "cmd_close_confirm",
    "load_cmdpalette", "build_cmdpalette", "render_cmdpalette",
    "validate_cmdpalette", "metrics_cmdpalette", "audit_cmdpalette",
    "fallback_cmdpalette", "determinism_cmdpalette", "replay_cmdpalette",
]
SIX_FIXES = ENTRIES[:6]


# ---------------------------------------------------------------------------
# 0. 入口契约：f(1) 必须返回 ok=True 的富报告，且可 JSON 序列化
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", ENTRIES)
def test_entry_f1_returns_ok_json_report(name):
    r = getattr(mod, name)(1)
    assert isinstance(r, dict)
    assert r.get("ok") is True, r
    json.dumps(r, ensure_ascii=False)  # 报告不得携带不可序列化对象


@pytest.mark.parametrize("name", SIX_FIXES)
def test_six_fix_reports_all_checks_green(name):
    r = getattr(mod, name)(1)
    assert r["checks"], name
    assert all(bool(v) for v in r["checks"].values()), (name, r["checks"])


# ---------------------------------------------------------------------------
# 1. 过滤按增量化
# ---------------------------------------------------------------------------

def test_incremental_filter_chain_matches_full_scan_and_saves_work():
    r = mod.cmd_incremental_filter(1)
    inc = r["incremental"]
    assert r["candidate_count"] >= 200
    assert inc["steps"][0]["path"] == "full-scan"
    assert all(s["path"] == "incremental-narrow" for s in inc["steps"][1:])
    assert inc["evaluations"] < r["naive"]["evaluations"]
    assert r["work_reduction_ratio"] >= 0.60
    # 链目标 git-15 的增量最终结果即唯一命令 git-15，与全量过滤一致
    assert r["final_matches"] == ["git-15"]


def test_incremental_non_prefix_edit_falls_back_to_full_scan():
    reg = mod.CommandRegistry([
        {"id": "a-1", "title": "alpha one", "register_seq": 1},
        {"id": "b-2", "title": "beta two", "register_seq": 2},
        {"id": "c-3", "title": "gamma three", "register_seq": 3},
    ])
    f = mod.IncrementalFilter(reg)
    f.update("a")
    f.update("al")
    # 删除/改前缀：新查询不是旧查询的扩展 -> 全量回退
    res = f.update("b")
    assert res["path"] == "full-scan"
    assert res["match_ids"] == ["b-2"]
    # 三次更新各扫描 3 条（首步全量 3；前缀步沿 3 条命中集；回退全量 3）
    assert f.total_evaluations == 9


def test_incremental_custom_payload_entry():
    r = mod.cmd_incremental_filter({"commands": [
        {"id": "x1", "title": "新建"}, {"id": "x2", "title": "打开"}],
        "chain": ["新", "新建"]})
    assert r["ok"] is True
    assert r["final_matches"] == ["x1"]


# ---------------------------------------------------------------------------
# 2. 选中按可视跟随 + 回车执行高亮项
# ---------------------------------------------------------------------------

def test_viewport_follow_exact_scroll_and_pure_visibility():
    # 30 行 × 32px，视口 192px（6 行）：第 10 行底边对齐视口底 -> 滚动 160
    scroll, moved, visible = mod.ensure_selection_visible(
        0.0, 10, 30, 32, 192)
    assert moved is True and visible is True
    assert abs(scroll - 160.0) < 1e-9
    # 纯判定：不调整滚动时第 10 行在视口外
    assert mod.is_index_visible(0.0, 10, 30, 32, 192) is False
    # 末项收敛到 max_scroll=768
    scroll, _m, visible = mod.ensure_selection_visible(
        0.0, 29, 30, 32, 192)
    assert abs(scroll - 768.0) < 1e-9 and visible is True


def test_panel_arrow_follow_and_enter_executes_highlighted():
    commands = [{"id": f"sel-{i:02d}", "title": f"项 {i:02d}",
                 "handler": (lambda cid: (lambda ctx=None: {"ran": cid}))(
                     f"sel-{i:02d}")} for i in range(30)]
    panel = mod.CommandPalettePanel(commands, item_height=32,
                                    viewport_height=192)
    panel.open_panel()
    for _ in range(10):
        panel.move_selection(1)
    view = panel.render_view()
    assert view["selected_index"] == 10
    assert abs(view["scroll_top"] - 160.0) < 1e-6
    selected = next(it for it in view["items"] if it["selected"])
    assert selected["visible"] is True
    assert view["highlighted_id"] == "sel-10"

    result = panel.submit()
    assert result["ok"] is True
    assert result["receipt"]["command_id"] == "sel-10"  # 执行的是高亮项
    assert result["closed"] is True and panel.open is False
    assert panel.close_events[-1]["reason"] == "execution-confirmed"


def test_selection_demo_report_records_legacy_mismatch():
    r = mod.cmd_selection_follow(1)
    assert r["ok"] is True
    assert r["legacy_contrast"]["selected_visible"] is False
    assert r["legacy_contrast"]["enter_executed_id"] == "sel-00"
    assert r["success_enter_case"]["executed_id"] == "sel-10"


# ---------------------------------------------------------------------------
# 3. 输入按组合结束（IME）
# ---------------------------------------------------------------------------

def test_ime_composition_does_not_filter_until_commit():
    commands = [
        {"id": "c1", "title": "你好世界", "keywords": ["你好"]},
        {"id": "c2", "title": "你好面板", "keywords": ["你好"]},
        {"id": "c3", "title": "Hello 你好"},
        {"id": "c4", "title": "Git 提交", "keywords": ["git"]},
    ]
    panel = mod.CommandPalettePanel(commands)
    panel.open_panel()
    panel.handle_input_event({"type": "compositionstart"})
    for frag in ("n", "ni", "nihao"):
        panel.handle_input_event({"type": "compositionupdate", "data": frag})
        panel.handle_input_event({"type": "input", "data": frag,
                                 "is_composing": True})
    assert panel.filter_log == []  # 组合中途零过滤
    panel.handle_input_event({"type": "compositionend", "data": "你好"})
    assert panel.filter_log == ["你好"]  # 提交后恰好一次
    view = panel.render_view()
    assert {it["id"] for it in view["items"]} == {"c1", "c2", "c3"}
    assert panel.composing is False


def test_ime_cancel_keeps_previous_query_and_typing_still_works():
    commands = [{"id": "g1", "title": "Git 提交", "keywords": ["git"]},
                {"id": "f1", "title": "文件"}]
    panel = mod.CommandPalettePanel(commands)
    panel.open_panel()
    panel.set_query("git")
    panel.handle_input_event({"type": "compositionstart"})
    panel.handle_input_event({"type": "compositionupdate", "data": "xyz"})
    panel.handle_input_event({"type": "compositioncancel"})
    assert panel.query == "git" and panel.filter_log == ["git"]
    assert {it["id"] for it in panel.render_view()["items"]} == {"g1"}

    p3 = mod.CommandPalettePanel(commands)
    p3.open_panel()
    p3.type_text("git")
    assert p3.filter_log == ["g", "gi", "git"]


# ---------------------------------------------------------------------------
# 4. 结果按注册顺序
# ---------------------------------------------------------------------------

def test_registry_order_stable_under_arrival_jitter():
    manifest = [{"id": f"c-{i:02d}", "title": f"命令 {i}",
                 "register_seq": i} for i in range(12)]
    perm_a = mod.lcg_permutation(12, 1)
    perm_b = mod.lcg_permutation(12, 2)
    assert perm_a != perm_b

    def trace(perm):
        reg = mod.CommandRegistry()
        arrival = []
        for idx in perm:
            reg.register(dict(manifest[idx]))
            arrival.append(manifest[idx]["id"])
        return arrival, reg.ids(), reg.shortcut_map()

    arr_a, fixed_a, quick_a = trace(perm_a)
    arr_b, fixed_b, quick_b = trace(perm_b)
    canonical = [c["id"] for c in manifest]
    assert arr_a != arr_b                      # 到达顺序确实抖动
    assert fixed_a == fixed_b == canonical     # 输出恒为注册序
    assert quick_a == quick_b                   # 快捷序号稳定
    assert quick_a["c-00"] == "1" and quick_a["c-08"] == "9"
    assert quick_a["c-09"] == ""               # 超过 9 个不分配快捷号


def test_registry_order_demo_report_green():
    r = mod.cmd_registry_order(1)
    assert r["ok"] is True
    assert r["jitter_traces_stable"] == 64
    assert r["trace_a"]["fixed_order"] == r["manifest_registration_order"]


# ---------------------------------------------------------------------------
# 5. 错误按面板反馈
# ---------------------------------------------------------------------------

def test_failing_command_surfaces_structured_error_in_panel():
    commands, calls = mod.demo_handler_commands()
    panel = mod.CommandPalettePanel(commands)
    panel.open_panel()
    panel.select_by_id("err-boom")
    receipt = panel.submit()
    assert receipt["ok"] is False
    err = receipt["error"]
    assert err["type"] == "RuntimeError"
    assert "ENOSPC" in err["message"]        # 原始原因保留
    assert err["command_id"] == "err-boom"
    assert panel.open is True and panel.mode == "error"  # 面板不关闭
    view = panel.render_view()
    assert view["error"]["visible"] is True
    assert "ENOSPC" in view["error"]["message"]
    assert view["highlighted_id"] == "err-boom"
    assert any(e["kind"] == "error_banner_shown" for e in panel.events)

    # 改选正常命令恢复：错误清除、成功后按确认关闭
    panel.select_by_id("ok-save")
    recovery = panel.submit()
    assert recovery["ok"] is True and recovery["closed"] is True
    assert panel.error is None and panel.open is False
    assert calls == ["err-boom", "ok-save"]


def test_unknown_command_is_structured_panel_error():
    panel = mod.CommandPalettePanel([{"id": "a", "title": "A"}])
    panel.open_panel()
    receipt = panel.execute("nope")
    assert receipt["ok"] is False
    assert receipt["error"]["type"] == "CommandNotFound"
    assert panel.open is True


# ---------------------------------------------------------------------------
# 6. 关闭按执行确认
# ---------------------------------------------------------------------------

def test_close_only_after_confirmed_success_and_failure_keeps_open():
    commands, _ = mod.demo_handler_commands()

    p_ok = mod.CommandPalettePanel(commands)
    p_ok.open_panel()
    p_ok.select_by_id("ok-save")
    r_ok = p_ok.submit()
    assert r_ok["ok"] is True and r_ok["closed"] is True
    assert p_ok.open is False
    assert p_ok.close_events[-1]["reason"] == "execution-confirmed"
    assert p_ok.close_events[-1]["receipt_ok"] is True

    p_fail = mod.CommandPalettePanel(commands)
    p_fail.open_panel()
    p_fail.select_by_id("err-boom")
    r_fail = p_fail.submit()
    assert r_fail["ok"] is False
    assert p_fail.open is True and p_fail.close_events == []


def test_escape_dismisses_without_execution():
    commands, calls = mod.demo_handler_commands()
    panel = mod.CommandPalettePanel(commands)
    panel.open_panel()
    out = panel.handle_key("Escape")
    assert out["action"] == "dismiss"
    assert panel.open is False
    assert panel.close_events[-1]["reason"] == "dismissed"
    assert panel.executions == []
    assert calls == []


def test_destructive_command_confirmation_gate():
    commands, calls = mod.demo_handler_commands()

    # 取消路径
    p = mod.CommandPalettePanel(commands)
    p.open_panel()
    p.select_by_id("danger-wipe")
    arm = p.submit()
    assert arm["action"] == "request_confirmation"
    assert p.mode == "confirming" and p.open is True
    assert p.render_view()["confirmation"]["prompt"].find("不可恢复") >= 0
    assert p.executions == [] and calls.count("danger-wipe") == 0
    cancel = p.cancel_confirmation()
    assert cancel["action"] == "confirmation-cancelled"
    assert p.open is True and p.mode == "browsing"
    assert calls.count("danger-wipe") == 0

    # 确认路径：执行成功后才关闭
    p2 = mod.CommandPalettePanel(commands)
    p2.open_panel()
    p2.select_by_id("danger-wipe")
    p2.submit()
    conf = p2.confirm_pending()
    assert conf["ok"] is True
    assert conf["receipt"]["result"] == {"deleted": 240, "scope": "demo-data"}
    assert conf["closed"] is True and p2.open is False
    assert calls.count("danger-wipe") == 1


# ---------------------------------------------------------------------------
# 生命周期管线
# ---------------------------------------------------------------------------

def test_load_accepts_dict_json_and_bad_json_without_raising():
    ok = mod.load_cmdpalette({"commands": [{"id": "a", "title": "A"}]})
    assert ok["ok"] is True and ok["commands"] == 1
    js = mod.load_cmdpalette(json.dumps({"commands": [{"id": "b", "title": "B"}]}))
    assert js["source"] == "json" and js["commands"] == 1
    bad = mod.load_cmdpalette("{not json")
    assert bad["ok"] is False and bad["manifest"] is None


def test_build_render_validate_pipeline():
    built = mod.build_cmdpalette(1)
    model = built["palette"]
    assert built["ok"] is True
    assert built["registration_order"] == [c["id"] for c in model["commands"]]
    assert model["results"] == [c["id"] for c in model["commands"]]
    rendered = mod.render_cmdpalette({"palette": model})
    assert rendered["ok"] is True
    assert rendered["view"]["highlighted_id"] == model["commands"][0]["id"]
    json.dumps(rendered["view"], ensure_ascii=False)

    valid = mod.validate_cmdpalette(1)
    assert valid["checks"]["valid_config"] is True
    assert valid["checks"]["bad_config_rejected"] is True

    bad = mod.validate_palette_data({
        "commands": [{"id": "x", "title": "X"}, {"id": "x", "title": "Y"}],
        "viewport": {"item_height": 0, "height": 10}})
    assert bad["valid"] is False
    assert any("duplicate_command_id" in e for e in bad["errors"])
    assert any("invalid_item_height" in e for e in bad["errors"])


def test_metrics_reports_all_requirements_met():
    r = mod.metrics_cmdpalette(1)
    assert r["ok"] is True
    assert r["all_requirements_met"] is True
    assert all(r["requirement_checks"].values())
    assert r["commands"] >= 20


def test_audit_detects_legacy_anti_patterns_and_passes_good_trace():
    r = mod.audit_cmdpalette(1)
    assert r["ok"] is True
    assert r["checks"]["good_trace_clean"] is True
    assert r["checks"]["legacy_anti_patterns_detected"] is True
    kinds = set(r["legacy_detected_kinds"])
    assert {
        "arrival_order_insertion",
        "ime_filter_during_composition",
        "selection_not_followed",
        "close_without_execution_confirmation",
        "error_feedback_missing",
    } <= kinds

    clean = mod.audit_palette_events([
        {"seq": 1, "session": "s", "kind": "query_filtered",
         "query": "git", "during_composition": False},
        {"seq": 2, "session": "s", "kind": "selection_move",
         "index": 2, "visible": True},
        {"seq": 3, "session": "s", "kind": "execution_ok", "command_id": "c1"},
        {"seq": 4, "session": "s", "kind": "panel_closed",
         "reason": "execution-confirmed", "command_id": "c1",
         "close_confirmed": True},
    ])
    assert clean == [] or all(f["severity"] != "error" for f in clean)


def test_fallback_degrades_to_last_known_good_then_default():
    r = mod.fallback_cmdpalette(1)
    assert r["ok"] is True and r["degraded"] is True
    assert r["source"] == "builtin_default"
    assert mod.validate_palette_data(r["palette"])["valid"] is True

    lkg = mod.default_manifest()
    r2 = mod.fallback_cmdpalette({
        "manifest": {"commands": "broken"},
        "last_known_good": lkg})
    assert r2["source"] == "last_known_good"
    assert r2["palette"]["commands"] and len(r2["palette"]["commands"]) == len(lkg["commands"])

    r3 = mod.fallback_cmdpalette({"manifest": mod.default_manifest()})
    assert r3["degraded"] is False and r3["source"] == "candidate"


def test_determinism_two_runs_identical():
    r = mod.determinism_cmdpalette(1)
    assert r["ok"] is True and r["deterministic"] is True
    assert r["checks"]["render_equal"] and r["checks"]["filter_trace_equal"]


def test_replay_default_script_applies_and_isolates_failures():
    r = mod.replay_cmdpalette(1)
    assert r["ok"] is True
    assert r["fully_replayed"] is True
    assert len(r["applied"]) == 9 and r["skipped"] == []
    assert [e["ok"] for e in r["executions"]] == [False, True]
    assert r["final_state"]["open"] is False


def test_replay_unknown_action_is_skipped_not_raised():
    r = mod.replay_cmdpalette({"script": [
        {"type": "open"}, {"type": "something-unknown"}]})
    assert len(r["applied"]) == 1
    assert len(r["skipped"]) == 1
    assert r["skipped"][0]["reason"] == "unknown_event"

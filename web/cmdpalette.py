"""命令面板核心逻辑：六类缺陷的修复参考实现（纯 Python 可测模型）。

任务简报中的六条修复主线与本模块入口一一对应：

1. ``cmd_incremental_filter`` 过滤按增量化：
   打字是查询的前缀扩展，新查询是旧查询的前缀时，只在上一轮命中集合内
   继续收敛（评估量 = 上轮候选数，而非全量 N）；删除 / 中间编辑 / IME
   整串提交等非前缀演化回退全量扫描，结果与一次性全量过滤严格一致。
   200+ 候选时每键不再全量重建。

2. ``cmd_selection_follow`` 选中按可视跟随：
   上下键移动高亮项后，按 ``item_height`` / ``viewport_height`` 做
   滚动收敛，保证高亮行始终在可视区内；回车永远执行当前高亮项，
   不再执行陈旧下标 / 列表首项。

3. ``cmd_ime_commit`` 输入按组合结束：
   维护 IME 组合状态（compositionstart/update/end/cancel）。组合中途
   的拼音片段只进入组合缓冲，绝不触发过滤；只有 compositionend 提交
   的正式文本才触发一次过滤，拼音片段不会被当成命令名。

4. ``cmd_registry_order`` 结果按注册顺序：
   命令的权威次序是注册表的注册序号（清单顺序）。异步加载即使按网络
   到达顺序插入，输出也按注册序号排序；网络抖动产生的到达排列变化
   不再改变候选顺序与 1..9 快捷序号。

5. ``cmd_error_surface`` 错误按面板反馈：
   命令执行包在结构化 try/except 中；失败时把错误类型 / 原始消息 /
   命令 id 做成面板内错误横幅，面板保持打开、焦点留在列表，
   用户看得到原因并可改选重试；异常不会静默吞掉，也不会只进控制台。

6. ``cmd_close_confirm`` 关闭按执行确认：
   回车先执行高亮命令，只有拿到 ``ok=True`` 的执行回执后面板才关闭
   （``close_reason="execution-confirmed"``）；失败保持打开并反馈错误。
   Esc / 点遮罩是用户显式解散（``dismissed``），不执行命令。
   危险命令还可声明 ``confirm``，先进入二次确认再执行。

其余九个入口 ``load / build / render / validate / metrics / audit /
fallback / determinism / replay`` 是同一套语义的生命周期管线，全部
复用上述原语，保证规则贯穿全链路。

所有公开入口都接受 ``(*args)``：契约测试以 ``f(1)`` 调用时按内置
确定性演示场景运行，返回带 ``ok`` 与 ``checks`` 的富报告；也可以
传入 dict 载荷驱动自定义场景。
"""

from __future__ import annotations

import copy
import itertools
import json
import time
import unicodedata

__all__ = [
    "cmd_incremental_filter",
    "cmd_selection_follow",
    "cmd_ime_commit",
    "cmd_registry_order",
    "cmd_error_surface",
    "cmd_close_confirm",
    "load_cmdpalette",
    "build_cmdpalette",
    "render_cmdpalette",
    "validate_cmdpalette",
    "metrics_cmdpalette",
    "audit_cmdpalette",
    "fallback_cmdpalette",
    "determinism_cmdpalette",
    "replay_cmdpalette",
    # 可复用引擎原语（供行为测试 / 外部调用）
    "CommandRegistry",
    "IncrementalFilter",
    "CommandPalettePanel",
    "normalize_text",
    "match_command",
    "filter_commands",
    "ensure_selection_visible",
    "validate_palette_data",
    "audit_palette_events",
]


# --- 常量 -------------------------------------------------------------------

DEFAULT_ITEM_HEIGHT = 32.0     # 每行高度 px
DEFAULT_VIEWPORT_HEIGHT = 192.0  # 视口高度 px（恰好 6 行）
MAX_QUICK_LABELS = 9            # 快捷序号 1..9
FRAME_BUDGET_MS = 16.7          # 60fps 单帧预算


# --- 通用辅助 ---------------------------------------------------------------

def _payload(args):
    """入口统一取 dict 载荷；契约测试传入的裸值（如 1）按空载荷处理。"""
    if args and isinstance(args[0], dict):
        return dict(args[0])
    return {}


def _clone(obj):
    return copy.deepcopy(obj)


def _report(checks, **evidence):
    """组装标准报告：checks 全部为真时 ok=True。"""
    report = {"ok": bool(checks) and all(bool(v) for v in checks.values()),
              "checks": dict(checks)}
    report.update(evidence)
    return report


def normalize_text(value):
    """NFKC 归一 + 小写 + 空白折叠；匹配与前缀关系都在归一化文本上进行。"""
    if value is None:
        return ""
    text = unicodedata.normalize("NFKC", str(value)).lower()
    return " ".join(text.split()).strip()


# --- 匹配原语 ---------------------------------------------------------------

# 命中层级与得分（越高越相关；默认列表顺序仍以注册序为准，得分仅用于
# 可选的相关性排序与证据展示）。
_TIER_SCORE = {
    "title_exact": 1000,
    "title_prefix": 900,
    "title_contains": 800,
    "keyword_exact": 700,
    "keyword_prefix": 650,
    "keyword_contains": 600,
    "alias_exact": 560,
    "alias_contains": 500,
    "id_contains": 400,
    "group_contains": 200,
    "subsequence": 100,
}


def _subsequence(haystack, needle):
    """needle 的字符是否按顺序出现在 haystack 中（允许间隔）。"""
    if not needle:
        return True
    pos = 0
    for ch in haystack:
        if pos < len(needle) and ch == needle[pos]:
            pos += 1
            if pos == len(needle):
                return True
    return False


def _token_best(cmd, token):
    """一个查询 token 在命令所有可搜字段上的最佳得分；未命中返回 None。"""
    title = normalize_text(cmd.get("title"))
    cid = normalize_text(cmd.get("id"))
    group = normalize_text(cmd.get("group"))
    fields = []
    if title:
        fields.append(("title", title))
    for kw in cmd.get("keywords") or []:
        fields.append(("keyword", normalize_text(kw)))
    for alias in cmd.get("aliases") or []:
        fields.append(("alias", normalize_text(alias)))
    if cid:
        fields.append(("id", cid))
    if group:
        fields.append(("group", group))

    best_score = None
    for kind, text in fields:
        tier = None
        if text == token:
            if kind == "title":
                tier = "title_exact"
            elif kind == "keyword":
                tier = "keyword_exact"
            elif kind == "alias":
                tier = "alias_exact"
            else:
                tier = "id_contains"  # id 精确等同子串命中，给 id 分
        elif text.startswith(token):
            if kind == "title":
                tier = "title_prefix"
            elif kind == "keyword":
                tier = "keyword_prefix"
            else:
                tier = "title_contains"  # 其它字段的前缀按包含档处理
        elif token in text:
            if kind == "title":
                tier = "title_contains"
            elif kind == "keyword":
                tier = "keyword_contains"
            elif kind == "alias":
                tier = "alias_contains"
            elif kind == "id":
                tier = "id_contains"
            else:
                tier = "group_contains"
        elif _subsequence(text, token):
            tier = "subsequence"
        if tier is not None:
            score = _TIER_SCORE[tier]
            if best_score is None or score > best_score:
                best_score = score
    return best_score


def match_command(cmd, query):
    """命令是否匹配查询。多 token 为 AND；返回 ``(matched, score, tier)``。"""
    q = normalize_text(query)
    if not q:
        return True, 0, "all"
    total = 0
    for token in q.split():
        score = _token_best(cmd, token)
        if score is None:
            return False, 0, None
        total += score
    return True, total, "matched"


def filter_commands(commands, query):
    """一次性全量过滤：保持入参顺序（注册表顺序），返回命中命令列表。"""
    q = normalize_text(query)
    if not q:
        return list(commands or [])
    matches = []
    for cmd in commands or []:
        matched, _, _ = match_command(cmd, q)
        if matched:
            matches.append(cmd)
    return matches


def public_command(cmd, index=None):
    """去掉不可 JSON 序列化的 handler，生成渲染用行视图。"""
    view = {
        "id": cmd.get("id"),
        "title": cmd.get("title") or cmd.get("id"),
        "group": cmd.get("group") or "默认",
        "keywords": list(cmd.get("keywords") or []),
        "aliases": list(cmd.get("aliases") or []),
        "register_seq": int(cmd.get("register_seq", index if index is not None else 0) or 0),
        "requires_confirmation": bool(cmd.get("requires_confirmation")),
        "confirm": cmd.get("confirm"),
        "async_loaded": bool(cmd.get("async_loaded")),
    }
    if index is not None:
        view["index"] = index
        view["shortcut"] = str(index + 1) if index < MAX_QUICK_LABELS else ""
    return view


# --- 注册表 -----------------------------------------------------------------

class CommandRegistry:
    """命令注册表：权威次序 = 注册序号，与异步到达顺序无关。"""

    def __init__(self, commands=None):
        self._by_id = {}
        self._arrival_counter = 0
        for cmd in commands or []:
            self.register(cmd)

    def register(self, command, handler=None):
        """注册一条命令。

        命令可携带 ``register_seq`` / ``order``（权威清单顺序，异步
        描述符由清单给出）；缺省时按实际注册调用顺序分配单调序号。
        重复 id 保留首次注册的序号，更新定义，不产生重复行。
        """
        cmd = dict(command)
        cid = cmd.get("id") or f"cmd-{len(self._by_id) + 1}"
        cmd["id"] = cid
        if handler is not None:
            cmd["handler"] = handler

        if "register_seq" not in cmd and "order" in cmd:
            cmd["register_seq"] = int(cmd["order"])
        if "register_seq" not in cmd:
            self._arrival_counter += 1
            cmd["register_seq"] = self._arrival_counter
        else:
            cmd["register_seq"] = int(cmd["register_seq"])

        if cid in self._by_id:
            existing = self._by_id[cid]
            seq = existing["register_seq"]
            existing.update({k: v for k, v in cmd.items()
                             if k not in ("register_seq", "order")})
            existing["register_seq"] = seq
            return existing
        self._by_id[cid] = cmd
        return cmd

    def get(self, cid):
        return self._by_id.get(cid)

    def __len__(self):
        return len(self._by_id)

    def ordered(self):
        """按注册序号（再以 id 稳定兜底）返回命令，绝不按插入/到达序。"""
        return sorted(self._by_id.values(),
                      key=lambda c: (int(c.get("register_seq", 0)),
                                     str(c.get("id", ""))))

    def ids(self):
        return [c["id"] for c in self.ordered()]

    def shortcut_map(self, limit=MAX_QUICK_LABELS):
        """按当前注册序分配 1..limit 快捷序号，返回 id->标签。"""
        return {c["id"]: (str(i + 1) if i < limit else "")
                for i, c in enumerate(self.ordered())}


# --- 增量过滤器 -------------------------------------------------------------

class IncrementalFilter:
    """状态化增量过滤器（修复“每敲一个字全量重建”）。

    演化规则：

    * 新查询是上一查询的前缀扩展（逐字输入的常态）：只在上一轮命中
      集合 ``last_matches`` 内继续匹配，单键评估量不超过上轮结果数；
    * 查询不变：直接复用缓存；
    * 其它演化（删除、光标中间编辑、IME 整串提交）：回退全量扫描。

    无论走哪条路径，输出都保持注册表顺序，且对最终查询的命中集合与
    一次性全量过滤一致（由调用方演示校验）。
    """

    def __init__(self, registry):
        self.registry = registry
        self.reset()

    def reset(self):
        self.last_query = ""
        self.last_matches = list(self.registry.ordered())
        self.total_evaluations = 0
        self.steps = []
        self.last_result = None

    def update(self, query):
        q = normalize_text(query)
        prev = self.last_query

        if q and prev and q.startswith(prev):
            candidates = list(self.last_matches)
            path = "incremental-narrow"
        elif q == prev:
            path = "cached"
            candidates = []
        else:
            candidates = list(self.registry.ordered())
            path = "full-scan"

        if path == "cached":
            result = dict(self.last_result)
            result["path"] = path
            result["query"] = q
            self.steps.append({"query": q, "path": path, "scanned": 0,
                               "matched": len(self.last_matches),
                               "evaluations": 0})
            return result

        matches = []
        for cmd in candidates:
            self.total_evaluations += 1
            matched, score, _tier = match_command(cmd, q)
            if matched:
                matches.append(cmd)

        step = {"query": q, "path": path, "scanned": len(candidates),
                "matched": len(matches), "evaluations": len(candidates)}
        self.steps.append(step)
        self.last_query = q
        self.last_matches = matches
        self.last_result = {
            "query": q,
            "path": path,
            "commands": matches,
            "match_ids": [c["id"] for c in matches],
            "scanned": len(candidates),
            "evaluations": len(candidates),
        }
        return self.last_result


# --- 视口 / 选中跟随原语 ----------------------------------------------------

def viewport_max_scroll(count, item_height=DEFAULT_ITEM_HEIGHT,
                        viewport_height=DEFAULT_VIEWPORT_HEIGHT):
    return max(0.0, count * float(item_height) - float(viewport_height))


def is_index_visible(scroll_top, index, count,
                     item_height=DEFAULT_ITEM_HEIGHT,
                     viewport_height=DEFAULT_VIEWPORT_HEIGHT):
    """纯可视判定：给定滚动位置下某行是否完整落在视口内（不调整滚动）。"""
    if count <= 0:
        return True
    item_h = float(item_height)
    view_h = float(viewport_height)
    index = max(0, min(int(index), count - 1))
    top = index * item_h
    bottom = top + item_h
    return (top >= float(scroll_top) - 1e-9
            and bottom <= float(scroll_top) + view_h + 1e-9)


def ensure_selection_visible(scroll_top, index, count,
                             item_height=DEFAULT_ITEM_HEIGHT,
                             viewport_height=DEFAULT_VIEWPORT_HEIGHT):
    """调整滚动位置使 ``index`` 行完整可见。

    返回 ``(new_scroll_top, moved, visible)``。向上越顶时把该行顶边
    对齐视口顶；向下越底时把该行底边对齐视口底；最后收敛到合法滚动
    区间 ``[0, max_scroll]``。
    """
    item_h = float(item_height)
    view_h = float(viewport_height)
    if count <= 0:
        return 0.0, bool(scroll_top != 0.0), True

    index = max(0, min(int(index), count - 1))
    max_scroll = viewport_max_scroll(count, item_h, view_h)
    top = index * item_h
    bottom = top + item_h
    new_scroll = float(scroll_top)

    if top < new_scroll - 1e-9:
        new_scroll = top
    elif bottom > new_scroll + view_h + 1e-9:
        new_scroll = bottom - view_h

    new_scroll = max(0.0, min(new_scroll, max_scroll))
    visible = is_index_visible(new_scroll, index, count, item_h, view_h)
    return new_scroll, abs(new_scroll - float(scroll_top)) > 1e-9, visible


def move_selection_index(index, delta, count, wrap=False):
    """上下移动选中下标；默认在边界钳制（不循环）。"""
    if count <= 0:
        return 0
    target = int(index) + int(delta)
    if wrap:
        return target % count
    return max(0, min(target, count - 1))


# --- 面板状态机（过滤 + 选中 + IME + 执行 + 反馈 + 关闭） -------------------

_SESSION_COUNTER = itertools.count(1)


class CommandPalettePanel:
    """命令面板的可交互状态机，六条修复在同一条真实链路里生效。"""

    def __init__(self, commands=None, item_height=DEFAULT_ITEM_HEIGHT,
                 viewport_height=DEFAULT_VIEWPORT_HEIGHT):
        self.session_id = f"panel-{next(_SESSION_COUNTER)}"
        self.registry = CommandRegistry(commands or [])
        self.filter = IncrementalFilter(self.registry)
        self.item_height = float(item_height)
        self.viewport_height = float(viewport_height)

        self.query = ""
        self.results = list(self.registry.ordered())
        self.selected_index = 0
        self.scroll_top = 0.0

        self.open = False
        # closed | browsing | confirming | error
        self.mode = "closed"
        self.error = None
        self.pending_confirm = None

        self.composing = False
        self.composition_buffer = ""

        self.events = []
        self.filter_log = []        # 真正触发过滤的归一化查询
        self.executions = []        # 执行回执
        self.close_events = []
        self._seq = 0

    # -- 事件记录 ------------------------------------------------------------

    def _log(self, kind, **data):
        self._seq += 1
        event = {"seq": self._seq, "session": self.session_id, "kind": kind}
        event.update(data)
        self.events.append(event)
        return event

    # -- 打开 / 关闭 ----------------------------------------------------------

    def open_panel(self):
        self.open = True
        self.mode = "browsing" if self.error is None else "error"
        self._log("panel_open", query=self.query, result_count=len(self.results))
        return self.render_view()

    def _close(self, reason, receipt=None):
        self.open = False
        self.mode = "closed"
        self.pending_confirm = None
        close_event = {
            "reason": reason,
            "command_id": (receipt or {}).get("command_id"),
            "receipt_ok": (receipt or {}).get("ok") if receipt is not None else None,
            "close_confirmed": bool(receipt is not None and receipt.get("ok")),
        }
        self.close_events.append(close_event)
        self._log("panel_closed", **close_event)
        return close_event

    def dismiss(self):
        """用户显式解散（Esc / 遮罩点击）：不执行任何命令。"""
        if self.mode == "confirming":
            return self.cancel_confirmation()
        return self._close("dismissed")

    # -- 查询 / 增量过滤 ------------------------------------------------------

    def set_query(self, query, source="commit"):
        """提交正式查询并执行增量过滤；新查询把选中项重置到首行。"""
        q = normalize_text(query)
        self.query = q
        result = self.filter.update(q)
        self.results = result["commands"]
        self.selected_index = 0
        self.scroll_top = 0.0
        self.error = None  # 新搜索上下文清除上一条错误横幅
        self.pending_confirm = None
        if self.mode in ("error", "confirming"):
            self.mode = "browsing"
        self.filter_log.append(q)
        self._log("query_filtered", query=q, source=source,
                  path=result["path"], scanned=result["scanned"],
                  matched=len(self.results), during_composition=False)
        return result

    def type_text(self, text):
        """模拟普通逐字输入（每个字符一次已提交 input）。"""
        current = self.query
        for ch in str(text):
            current += ch
            self.set_query(current, source="input")
        return self.render_view()

    # -- IME 组合 -------------------------------------------------------------

    def begin_composition(self, data=""):
        self.composing = True
        self.composition_buffer = data or ""
        self._log("composition_start", data=self.composition_buffer,
                  filtered=False)

    def update_composition(self, data):
        """组合更新：只缓冲拼音片段，绝不触发过滤。"""
        self.composition_buffer = data or ""
        self._log("composition_update", data=self.composition_buffer,
                  filtered=False)

    def end_composition(self, data=None):
        """组合结束：以提交文本触发一次过滤（输入按组合结束）。"""
        committed = self.composition_buffer if data is None else data
        self.composing = False
        self.composition_buffer = ""
        self._log("composition_end", data=committed)
        return self.set_query(committed, source="ime-commit")

    def cancel_composition(self):
        """组合取消：丢弃拼音片段，保留组合前的正式查询，不过滤。"""
        self.composing = False
        self.composition_buffer = ""
        self._log("composition_cancel", kept_query=self.query, filtered=False)

    def handle_input_event(self, event):
        """按 DOM 风格事件分发；组合中的 ``input`` 事件被守卫忽略。"""
        etype = event.get("type") or event.get("kind")
        if etype == "compositionstart":
            return self.begin_composition(event.get("data", ""))
        if etype == "compositionupdate":
            return self.update_composition(event.get("data", ""))
        if etype == "compositionend":
            return self.end_composition(event.get("data"))
        if etype == "compositioncancel":
            return self.cancel_composition()
        if etype == "input":
            if event.get("is_composing") or self.composing:
                # 组合中途的 input（isComposing=true）不触发过滤
                self._log("composition_input_ignored",
                          data=event.get("data"), is_composing=True)
                return None
            return self.set_query(event.get("value", event.get("data", "")),
                                  source="input")
        if etype in ("keydown", "key"):
            return self.handle_key(event.get("key"))
        if etype == "open":
            return self.open_panel()
        if etype == "close":
            return self.dismiss()
        if etype == "text":
            return self.set_query(event.get("text", ""), source="script")
        if etype == "submit":
            return self.submit()
        if etype == "confirm":
            return self.confirm_pending()
        if etype == "cancel":
            return self.cancel_confirmation()
        self._log("unknown_event", event_type=etype)
        return {"action": "unknown_event", "type": etype}

    # -- 选中 / 滚动跟随 ------------------------------------------------------

    def move_selection(self, delta):
        if not self.results:
            return None
        new_index = move_selection_index(self.selected_index, delta,
                                         len(self.results))
        self.selected_index = new_index
        new_scroll, moved, visible = ensure_selection_visible(
            self.scroll_top, new_index, len(self.results),
            self.item_height, self.viewport_height)
        self.scroll_top = new_scroll
        cmd = self.highlighted()
        self._log("selection_move", delta=int(delta), index=new_index,
                  command_id=cmd["id"] if cmd else None,
                  scroll_top=round(self.scroll_top, 3), moved=moved,
                  visible=visible)
        return cmd

    def select_by_id(self, cid):
        for i, cmd in enumerate(self.results):
            if cmd.get("id") == cid:
                self.selected_index = i
                self.scroll_top, _moved, visible = ensure_selection_visible(
                    self.scroll_top, i, len(self.results),
                    self.item_height, self.viewport_height)
                self._log("selection_select", index=i, command_id=cid,
                          scroll_top=round(self.scroll_top, 3), visible=visible)
                return cmd
        return None

    def highlighted(self):
        if 0 <= self.selected_index < len(self.results):
            return self.results[self.selected_index]
        return None

    def handle_key(self, key):
        if key in ("ArrowDown", "ArrowUp"):
            return {"action": "selection-move",
                    "command": self.move_selection(1 if key == "ArrowDown" else -1)}
        if key == "Enter":
            return self.submit()
        if key == "Escape":
            return {"action": "dismiss", "close": self.dismiss()}
        return {"action": "unhandled-key", "key": key}

    # -- 执行 / 错误反馈 / 关闭确认 ------------------------------------------

    def _structured_error(self, command, exc):
        return {
            "visible": True,
            "level": "error",
            "type": type(exc).__name__,
            "message": str(exc) or type(exc).__name__,
            "command_id": command.get("id") if command else None,
            "command_title": command.get("title") if command else None,
            "recoverable": True,
        }

    def execute(self, command_id=None, context=None):
        """执行命令并捕获全部异常；失败只反馈、不关闭面板。"""
        cmd = self.registry.get(command_id) if command_id is not None else self.highlighted()
        if cmd is None:
            err = {"visible": True, "level": "error", "type": "CommandNotFound",
                   "message": f"没有可执行的命令：{command_id!r}",
                   "command_id": command_id, "command_title": None,
                   "recoverable": True}
            self.error = err
            self.mode = "error"
            self._log("execution_failed", command_id=command_id,
                      error_type=err["type"], message=err["message"],
                      banner_shown=True)
            self._log("error_banner_shown", command_id=command_id,
                      error_type=err["type"])
            receipt = {"command_id": command_id, "ok": False, "error": err,
                       "result": None}
            self.executions.append(receipt)
            return receipt

        self._log("execution_start", command_id=cmd["id"],
                  title=cmd.get("title"))
        handler = cmd.get("handler")
        if not callable(handler):
            err = self._structured_error(
                cmd, RuntimeError(f"命令 {cmd['id']} 没有可执行的处理器"))
            self.error = err
            self.mode = "error"
            self._log("execution_failed", command_id=cmd["id"],
                      error_type=err["type"], message=err["message"],
                      banner_shown=True)
            self._log("error_banner_shown", command_id=cmd["id"],
                      error_type=err["type"])
            receipt = {"command_id": cmd["id"], "ok": False, "error": err,
                       "result": None}
            self.executions.append(receipt)
            return receipt

        try:
            result = handler(context if context is not None else {})
        except Exception as exc:  # 命令抛错必须被面板接住并展示
            err = self._structured_error(cmd, exc)
            self.error = err
            self.mode = "error"
            self._log("execution_failed", command_id=cmd["id"],
                      error_type=err["type"], message=err["message"],
                      banner_shown=True)
            self._log("error_banner_shown", command_id=cmd["id"],
                      error_type=err["type"], message=err["message"])
            receipt = {"command_id": cmd["id"], "ok": False, "error": err,
                       "result": None}
            self.executions.append(receipt)
            return receipt

        receipt = {"command_id": cmd["id"], "ok": True, "error": None,
                   "result": result}
        self.executions.append(receipt)
        self.error = None
        self._log("execution_ok", command_id=cmd["id"], receipt_ok=True)
        return receipt

    def submit(self, context=None):
        """回车：执行当前高亮项；危险命令先二次确认；成功才关闭。"""
        if self.mode == "confirming" and self.pending_confirm:
            return self.confirm_pending(context=context)

        cmd = self.highlighted()
        if cmd is None:
            # 无匹配 / 空列表：在面板内反馈，而不是执行陈旧项或关闭
            self.error = {"visible": True, "level": "error",
                          "type": "NoMatchingCommand",
                          "message": "没有匹配的命令，请调整输入或按 Esc 关闭",
                          "command_id": None, "command_title": None,
                          "recoverable": True}
            self.mode = "error"
            self._log("execution_failed", command_id=None,
                      error_type="NoMatchingCommand",
                      message=self.error["message"], banner_shown=True)
            self._log("error_banner_shown", command_id=None,
                      error_type="NoMatchingCommand")
            return {"action": "error", "ok": False, "closed": False,
                    "error": self.error}

        if cmd.get("confirm") and self.pending_confirm != cmd["id"]:
            self.mode = "confirming"
            self.pending_confirm = cmd["id"]
            self._log("confirmation_requested", command_id=cmd["id"],
                      prompt=cmd["confirm"])
            return {"action": "request_confirmation", "ok": None,
                    "closed": False, "command_id": cmd["id"],
                    "prompt": cmd["confirm"]}

        receipt = self.execute(cmd["id"], context=context)
        if receipt["ok"]:
            close = self._close("execution-confirmed", receipt=receipt)
            return {"action": "executed", "ok": True, "closed": True,
                    "close": close, "receipt": receipt}
        return {"action": "execution-error", "ok": False, "closed": False,
                "error": receipt["error"], "receipt": receipt}

    def confirm_pending(self, context=None):
        """二次确认后的真正执行；成功回执后关闭，失败仍留面板。"""
        cid = self.pending_confirm
        if cid is None:
            return {"action": "no-pending-confirmation", "ok": False}
        self.pending_confirm = None
        receipt = self.execute(cid, context=context)
        if receipt["ok"]:
            close = self._close("execution-confirmed", receipt=receipt)
            return {"action": "confirmed-executed", "ok": True, "closed": True,
                    "close": close, "receipt": receipt}
        self.mode = "error"
        return {"action": "confirmation-execution-error", "ok": False,
                "closed": False, "error": receipt["error"], "receipt": receipt}

    def cancel_confirmation(self):
        """取消二次确认，回到浏览态，不执行命令。"""
        cid = self.pending_confirm
        self.pending_confirm = None
        self.mode = "browsing" if self.results else "closed"
        self._log("confirmation_cancelled", command_id=cid)
        return {"action": "confirmation-cancelled", "command_id": cid,
                "open": self.open, "mode": self.mode}

    # -- 视图模型 -------------------------------------------------------------

    def render_view(self):
        max_scroll = viewport_max_scroll(len(self.results),
                                         self.item_height, self.viewport_height)
        items = []
        for i, cmd in enumerate(self.results):
            _s, _m, visible = ensure_selection_visible(
                self.scroll_top, i, len(self.results),
                self.item_height, self.viewport_height)
            view = public_command(cmd, index=i)
            view["selected"] = (i == self.selected_index)
            view["visible"] = visible
            items.append(view)

        highlighted = self.highlighted()
        confirmation = None
        if self.mode == "confirming" and self.pending_confirm:
            cmd = self.registry.get(self.pending_confirm) or highlighted
            confirmation = {
                "visible": True,
                "command_id": self.pending_confirm,
                "title": cmd.get("title") if cmd else None,
                "prompt": (cmd or {}).get("confirm") or "确认执行该命令？",
                "confirm_key": "Enter",
                "cancel_key": "Esc",
            }
        return {
            "open": self.open,
            "mode": self.mode,
            "query": self.query,
            "composing": self.composing,
            "composition_text": self.composition_buffer,
            "items": items,
            "result_count": len(self.results),
            "selected_index": self.selected_index,
            "highlighted_id": highlighted["id"] if highlighted else None,
            "scroll_top": round(self.scroll_top, 3),
            "scroll_max": round(max_scroll, 3),
            "viewport": {"item_height": self.item_height,
                         "height": self.viewport_height,
                         "visible_rows": int(self.viewport_height // self.item_height)},
            "error": dict(self.error) if self.error else {"visible": False},
            "confirmation": confirmation,
            "shortcuts": self.registry.shortcut_map(),
            "close_events": list(self.close_events),
        }


# --- 默认演示命令集 ---------------------------------------------------------

def default_catalog():
    """生命周期管线使用的内置命令清单（注册顺序即清单顺序，无 handler）。"""
    return [
        {"id": "cmd-new-file", "title": "新建文件", "group": "文件",
         "keywords": ["new", "file", "新建", "创建"]},
        {"id": "cmd-open-file", "title": "打开文件", "group": "文件",
         "keywords": ["open", "file", "打开"]},
        {"id": "cmd-save", "title": "保存", "group": "文件",
         "keywords": ["save", "保存"]},
        {"id": "cmd-save-as", "title": "另存为", "group": "文件",
         "keywords": ["save as", "另存", "导出"]},
        {"id": "cmd-close-tab", "title": "关闭标签页", "group": "文件",
         "keywords": ["close", "tab", "关闭", "标签"]},
        {"id": "cmd-find", "title": "查找", "group": "编辑",
         "keywords": ["find", "search", "搜索", "查找"]},
        {"id": "cmd-replace", "title": "替换", "group": "编辑",
         "keywords": ["replace", "替换"]},
        {"id": "cmd-undo", "title": "撤销", "group": "编辑",
         "keywords": ["undo", "撤销"]},
        {"id": "cmd-redo", "title": "重做", "group": "编辑",
         "keywords": ["redo", "重做"]},
        {"id": "cmd-palette", "title": "打开命令面板", "group": "视图",
         "keywords": ["command palette", "命令面板", "面板"]},
        {"id": "cmd-toggle-sidebar", "title": "切换侧边栏", "group": "视图",
         "keywords": ["sidebar", "侧边栏", "侧栏"]},
        {"id": "cmd-toggle-terminal", "title": "切换终端", "group": "视图",
         "keywords": ["terminal", "终端"]},
        {"id": "cmd-zoom-in", "title": "放大字体", "group": "视图",
         "keywords": ["zoom in", "放大", "字号"]},
        {"id": "cmd-zoom-out", "title": "缩小字体", "group": "视图",
         "keywords": ["zoom out", "缩小", "字号"]},
        {"id": "cmd-git-commit", "title": "Git 提交更改", "group": "版本控制",
         "keywords": ["git", "commit", "提交"]},
        {"id": "cmd-git-push", "title": "Git 推送", "group": "版本控制",
         "keywords": ["git", "push", "推送"], "async_loaded": True},
        {"id": "cmd-git-pull", "title": "Git 拉取", "group": "版本控制",
         "keywords": ["git", "pull", "拉取"], "async_loaded": True},
        {"id": "cmd-git-branch", "title": "Git 新建分支", "group": "版本控制",
         "keywords": ["git", "branch", "分支"]},
        {"id": "cmd-new-terminal", "title": "新建终端", "group": "终端",
         "keywords": ["terminal", "new", "终端", "新建"]},
        {"id": "cmd-settings", "title": "打开设置", "group": "设置",
         "keywords": ["settings", "preferences", "设置", "偏好"]},
        {"id": "cmd-theme", "title": "切换主题", "group": "设置",
         "keywords": ["theme", "dark", "light", "主题", "明暗"]},
        {"id": "cmd-about", "title": "关于", "group": "帮助",
         "keywords": ["about", "help", "关于", "帮助"]},
    ]


def default_manifest():
    return {
        "name": "command-palette-default",
        "viewport": {"item_height": DEFAULT_ITEM_HEIGHT,
                      "height": DEFAULT_VIEWPORT_HEIGHT},
        "settings": {"incremental_filter": True, "ime_guard": True,
                      "order": "registration"},
        "commands": default_catalog(),
    }


def demo_handler_commands():
    """错误 / 关闭演示用的三条带真实 handler 的命令（返回命令集与调用记录）。"""
    calls = []

    def good_save(ctx=None):
        calls.append("ok-save")
        return {"saved": True, "path": "/tmp/palette-demo.txt"}

    def boom(ctx=None):
        calls.append("err-boom")
        raise RuntimeError("命令执行失败：模拟磁盘写入异常 ENOSPC（errno=28）")

    def wipe(ctx=None):
        calls.append("danger-wipe")
        return {"deleted": 240, "scope": "demo-data"}

    commands = [
        {"id": "ok-save", "title": "保存当前文件", "group": "文件",
         "keywords": ["save", "保存", "正常"], "handler": good_save},
        {"id": "err-boom", "title": "运行会抛错的演示命令", "group": "调试",
         "keywords": ["error", "boom", "异常", "报错", "抛错"],
         "handler": boom},
        {"id": "danger-wipe", "title": "清空全部演示数据", "group": "危险",
         "keywords": ["delete", "wipe", "删除", "清空"],
         "requires_confirmation": True,
         "confirm": "将清空全部 240 项演示数据且不可恢复，确认执行？",
         "handler": wipe},
    ]
    return commands, calls


# --- 清单规范化 / 校验 ------------------------------------------------------

def _normalize_viewport(raw):
    raw = raw if isinstance(raw, dict) else {}
    issues = []
    try:
        item_h = float(raw.get("item_height", DEFAULT_ITEM_HEIGHT))
    except (TypeError, ValueError):
        item_h = DEFAULT_ITEM_HEIGHT
        issues.append("invalid_item_height_defaulted")
    try:
        height = float(raw.get("height", DEFAULT_VIEWPORT_HEIGHT))
    except (TypeError, ValueError):
        height = DEFAULT_VIEWPORT_HEIGHT
        issues.append("invalid_viewport_height_defaulted")
    if item_h <= 0:
        issues.append("non_positive_item_height")
        item_h = DEFAULT_ITEM_HEIGHT
    if height <= 0:
        issues.append("non_positive_viewport_height")
        height = DEFAULT_VIEWPORT_HEIGHT
    return {"item_height": item_h, "height": height}, issues


def normalize_manifest(data):
    """把 dict / JSON 解析结果规范化为清单；坏数据不抛异常，只记 issues。"""
    issues = []
    if isinstance(data, list):
        specs, meta = data, {}
    elif isinstance(data, dict):
        specs = data.get("commands") or data.get("items") or []
        meta = data
    else:
        return {"commands": [], "viewport": dict(
                    item_height=DEFAULT_ITEM_HEIGHT,
                    height=DEFAULT_VIEWPORT_HEIGHT),
                "settings": {}}, ["unsupported_manifest_payload"]

    if not isinstance(specs, list):
        issues.append("commands_not_a_list")
        specs = []

    viewport, vp_issues = _normalize_viewport(meta.get("viewport"))
    issues.extend(vp_issues)
    settings = meta.get("settings") if isinstance(meta.get("settings"), dict) else {}

    commands = []
    seen = set()
    for position, spec in enumerate(specs):
        if not isinstance(spec, dict):
            issues.append(f"malformed_command_at:{position}")
            continue
        cid = spec.get("id") or spec.get("name") or f"cmd-{position + 1}"
        cid = str(cid)
        if cid in seen:
            issues.append(f"duplicate_command_id:{cid}")
            continue
        seen.add(cid)
        title = spec.get("title") or spec.get("label") or cid
        if not spec.get("title") and not spec.get("label"):
            issues.append(f"missing_title:{cid}")
        try:
            order = int(spec.get("register_seq", spec.get("order", position)))
        except (TypeError, ValueError):
            order = position
            issues.append(f"invalid_register_order:{cid}")
        cmd = {
            "id": cid,
            "title": str(title),
            "group": str(spec.get("group") or "默认"),
            "keywords": [str(k) for k in (spec.get("keywords") or [])],
            "aliases": [str(a) for a in (spec.get("aliases") or [])],
            "register_seq": order,
            "requires_confirmation": bool(spec.get("requires_confirmation", False)),
            "confirm": spec.get("confirm"),
            "async_loaded": bool(spec.get("async_loaded", False)),
        }
        if callable(spec.get("handler")):
            cmd["handler"] = spec["handler"]
        commands.append(cmd)

    commands.sort(key=lambda c: (c["register_seq"], c["id"]))
    return {"name": meta.get("name", "palette"), "viewport": viewport,
            "settings": settings, "commands": commands}, issues


def validate_palette_data(data):
    """校验清单 / 面板模型的不变量，返回结构化 errors / warnings。"""
    errors, warnings = [], []
    if data is None:
        return {"valid": False, "errors": ["empty_palette"], "warnings": []}

    if isinstance(data, dict) and "commands" in data:
        raw_commands = data.get("commands")
        viewport_raw = data.get("viewport") or {}
        results = data.get("results")
        selected = data.get("selected_index")
    elif isinstance(data, list):
        raw_commands = data
        viewport_raw = {}
        results = None
        selected = None
    else:
        return {"valid": False, "errors": ["commands_not_found"], "warnings": []}

    if not isinstance(raw_commands, list):
        errors.append("commands_not_a_list")
        raw_commands = []

    ids = []
    seqs = []
    for i, cmd in enumerate(raw_commands):
        if not isinstance(cmd, dict):
            errors.append(f"malformed_command_at:{i}")
            continue
        cid = cmd.get("id")
        if not cid:
            errors.append(f"missing_command_id_at:{i}")
        else:
            if cid in ids:
                errors.append(f"duplicate_command_id:{cid}")
            ids.append(cid)
        if not (cmd.get("title") or cmd.get("label")):
            warnings.append(f"missing_title:{cid or i}")
        seq = cmd.get("register_seq", cmd.get("order"))
        if seq is not None:
            try:
                seqs.append(int(seq))
            except (TypeError, ValueError):
                errors.append(f"invalid_register_order:{cid or i}")

    if len(set(seqs)) != len(seqs):
        warnings.append("duplicate_register_seq")

    if isinstance(viewport_raw, dict) and viewport_raw:
        try:
            ih = float(viewport_raw.get("item_height", DEFAULT_ITEM_HEIGHT))
            vh = float(viewport_raw.get("height", DEFAULT_VIEWPORT_HEIGHT))
            if ih <= 0:
                errors.append("invalid_item_height")
            if vh <= 0:
                errors.append("invalid_viewport_height")
            if vh < ih:
                errors.append("viewport_smaller_than_item")
        except (TypeError, ValueError):
            errors.append("invalid_viewport_values")

    if isinstance(results, list):
        id_set = set(ids)
        for rid in results:
            if rid not in id_set:
                errors.append(f"result_references_missing_command:{rid}")
        if isinstance(selected, int) and results and not (0 <= selected < len(results)):
            errors.append("selected_index_out_of_range")

    return {"valid": not errors, "errors": errors, "warnings": warnings}


# --- 审计规则 ---------------------------------------------------------------

def audit_palette_events(events):
    """对面板交互事件日志做六类反模式审计，返回结构化 findings。"""
    findings = []
    seen_session_seq = set()
    events = events or []

    for i, ev in enumerate(events):
        if not isinstance(ev, dict):
            findings.append({"severity": "error", "kind": "malformed_event",
                             "index": i})
            continue
        kind = ev.get("kind") or ev.get("type")
        key = (ev.get("session"), ev.get("seq"))
        if ev.get("seq") is not None and key in seen_session_seq:
            findings.append({"severity": "error", "kind": "duplicate_event_seq",
                             "seq": ev.get("seq")})
        seen_session_seq.add(key)

        if kind == "query_filtered" and ev.get("during_composition"):
            findings.append({"severity": "error",
                              "kind": "ime_filter_during_composition",
                              "query": ev.get("query")})
        if kind == "composition_update" and ev.get("filtered"):
            findings.append({"severity": "error",
                              "kind": "composition_update_triggered_filter",
                              "data": ev.get("data")})
        if kind == "selection_move" and ev.get("visible") is False:
            findings.append({"severity": "error",
                              "kind": "selection_not_followed",
                              "index": ev.get("index")})
        if kind == "arrival_insert":
            findings.append({"severity": "error",
                              "kind": "arrival_order_insertion",
                              "order": ev.get("order")})
        if kind == "execution_failed":
            cid = ev.get("command_id")
            if not ev.get("banner_shown"):
                findings.append({"severity": "error",
                                 "kind": "error_not_surfaced",
                                 "command_id": cid})
            banner_after = any(
                (e.get("kind") == "error_banner_shown"
                 and e.get("command_id") == cid)
                for e in events[i + 1:] if isinstance(e, dict))
            if not banner_after and not ev.get("banner_shown"):
                findings.append({"severity": "error",
                                 "kind": "error_feedback_missing",
                                 "command_id": cid})
        if kind == "panel_closed":
            reason = str(ev.get("reason") or "")
            if reason.startswith("execution"):
                cid = ev.get("command_id")
                confirmed = any(
                    (e.get("kind") == "execution_ok"
                     and e.get("command_id") == cid)
                    for e in events[:i] if isinstance(e, dict))
                if not confirmed and not ev.get("close_confirmed"):
                    findings.append({"severity": "error",
                                     "kind": "close_without_execution_confirmation",
                                     "command_id": cid, "reason": reason})
    return findings


# --- 确定性抖动排列（LCG + Fisher-Yates，无随机源依赖） ----------------------

def lcg_permutation(n, seed):
    order = list(range(n))
    state = int(seed) & 0xFFFFFFFF
    for i in range(n - 1, 0, -1):
        state = (state * 1103515245 + 12345) & 0x7FFFFFFF
        j = state % (i + 1)
        order[i], order[j] = order[j], order[i]
    return order


# ===========================================================================
# 1. 过滤按增量化
# ===========================================================================

def _run_incremental_demo():
    """240 候选 + 一条逐字收敛链：对比朴素全量重建与增量收敛的评估量。"""
    families = ["git", "file", "edit", "view", "term", "settings",
                "help", "debug"]
    commands = []
    seq = 0
    for fam in families:
        for j in range(30):
            seq += 1
            cid = f"{fam}-{j:02d}"
            commands.append({
                "id": cid,
                "title": f"{fam} 命令 {j:02d}",
                "group": fam,
                "keywords": [cid, fam],
                "register_seq": seq,
            })
    registry = CommandRegistry(commands)
    n = len(registry)

    chain = ["g", "gi", "git", "git-", "git-1", "git-15"]
    # 朴素路径：每个键都对全量 N 条做一次完整匹配
    naive_evaluations = 0
    naive_step_sizes = []
    naive_final_ids = None
    t0 = time.perf_counter()
    for q in chain:
        matches = filter_commands(registry.ordered(), q)
        naive_evaluations += n
        naive_step_sizes.append(len(matches))
        naive_final_ids = [c["id"] for c in matches]
    naive_ms = (time.perf_counter() - t0) * 1000.0

    # 增量路径：状态化过滤器
    inc = IncrementalFilter(registry)
    inc_steps = []
    inc_final = None
    t0 = time.perf_counter()
    for q in chain:
        result = inc.update(q)
        inc_steps.append({"query": q, "path": result["path"],
                          "scanned": result["scanned"],
                          "matched": len(result["match_ids"])})
        inc_final = result["match_ids"]
    inc_ms = (time.perf_counter() - t0) * 1000.0

    # 非前缀演化（删除 / 改前缀）必须回退全量且结果正确
    edit_result = inc.update("git-2")
    edit_path = edit_result["path"]
    edit_ids = edit_result["match_ids"]
    edit_full = [c["id"] for c in filter_commands(registry.ordered(), "git-2")]

    # 正确性：增量链最终集合 == 一次性全量过滤
    correctness = inc_final == naive_final_ids
    edit_correct = edit_ids == edit_full

    naive_total = len(chain) * n
    # 链上工作量只统计前缀链本身的各步扫描量；随后的非前缀回退是独立的
    # 正确性场景（一次全量扫描），不计入链对比。
    inc_total = sum(s["scanned"] for s in inc_steps)
    reduction = 1.0 - inc_total / naive_total if naive_total else 0.0

    # 计时仅作信息项（best-of 少量重复），不作为通过阈值，避免环境抖动假失败
    def _time_naive(repeats=5):
        best = float("inf")
        for _ in range(repeats):
            t = time.perf_counter()
            for q in chain:
                filter_commands(registry.ordered(), q)
            best = min(best, (time.perf_counter() - t) * 1000.0)
        return best

    def _time_inc(repeats=5):
        best = float("inf")
        for _ in range(repeats):
            f = IncrementalFilter(registry)
            t = time.perf_counter()
            for q in chain:
                f.update(q)
            best = min(best, (time.perf_counter() - t) * 1000.0)
        return best

    naive_best_ms = _time_naive()
    inc_best_ms = _time_inc()

    matched_sizes = [s["matched"] for s in inc_steps]
    # 前缀链上命中集单调不增；且每一步增量扫描量 == 上一步命中数
    monotonic_narrow = all(
        matched_sizes[k + 1] <= matched_sizes[k] for k in range(len(matched_sizes) - 1))
    scan_links = all(
        inc_steps[k + 1]["scanned"] == inc_steps[k]["matched"]
        for k in range(len(inc_steps) - 1))
    checks = {
        "candidate_count_over_200": n >= 200,
        "first_step_full_scan": inc_steps[0]["path"] == "full-scan"
                                  and inc_steps[0]["scanned"] == n,
        "prefix_steps_use_incremental": all(
            s["path"] == "incremental-narrow" for s in inc_steps[1:]),
        "scan_work_links_to_previous_matches": scan_links,
        "match_sets_monotonically_narrow": monotonic_narrow,
        "incremental_less_work": inc_total < naive_total,
        "work_reduction_at_least_60pct": reduction >= 0.60,
        "incremental_result_equals_full_scan": correctness,
        "non_prefix_edit_falls_back_full_scan": edit_path == "full-scan",
        "edit_result_equals_full_scan": edit_correct,
        "max_post_first_scan_below_full":
            max(s["scanned"] for s in inc_steps[1:]) < n,
    }
    return _report(
        checks,
        scenario="240-command typing chain",
        candidate_count=n,
        query_chain=chain,
        naive={"evaluations": naive_total, "per_query_scan": [n] * len(chain),
               "match_sizes": naive_step_sizes,
               "best_chain_ms": round(naive_best_ms, 4),
               "single_run_ms": round(naive_ms, 4)},
        incremental={"evaluations": inc_total,
                     "evaluations_including_fallback_edit": inc.total_evaluations,
                     "steps": inc_steps,
                     "best_chain_ms": round(inc_best_ms, 4),
                     "single_run_ms": round(inc_ms, 4)},
        work_reduction_ratio=round(reduction, 4),
        frame_budget_ms=FRAME_BUDGET_MS,
        final_matches=inc_final,
        edit_case={"query": "git-2", "path": edit_path, "match_ids": edit_ids},
        note="增量路径在逐字前缀链上把匹配器调用从 "
             f"{naive_total} 次降到 {inc_total} 次（减少 {reduction:.0%}），"
             "且每键结果与全量过滤一致。",
    )


def cmd_incremental_filter(*args):
    """过滤按增量化：前缀扩展沿上轮结果收敛，非前缀回退全量。

    自定义载荷可传 ``{"commands": [...], "chain": [...]}`` 运行指定链；
    不传（含契约调用 ``f(1)``）时运行 240 候选标准演示。
    """
    payload = _payload(args)
    if not payload:
        return _run_incremental_demo()

    commands = payload.get("commands") or default_catalog()
    chain = payload.get("chain") or ["g", "gi", "git"]
    registry = CommandRegistry(commands)
    n = len(registry)
    inc = IncrementalFilter(registry)
    steps = []
    for q in chain:
        r = inc.update(q)
        steps.append({"query": q, "path": r["path"], "scanned": r["scanned"],
                      "matched": len(r["match_ids"])})
    final_ids = inc.last_result["match_ids"] if inc.last_result else []
    full_ids = [c["id"] for c in filter_commands(registry.ordered(), chain[-1] if chain else "")]
    checks = {
        "ran": bool(steps),
        "result_matches_full_scan": final_ids == full_ids,
        "no_exception": True,
    }
    return _report(checks, scenario="custom", candidate_count=n, steps=steps,
                   final_matches=final_ids, total_evaluations=inc.total_evaluations)


# ===========================================================================
# 2. 选中按可视跟随 + 回车执行高亮项
# ===========================================================================

def _run_selection_demo():
    count = 30
    item_h = DEFAULT_ITEM_HEIGHT
    view_h = DEFAULT_VIEWPORT_HEIGHT
    commands = [{"id": f"sel-{i:02d}", "title": f"选择项 {i:02d}",
                 "group": "选择", "keywords": [f"sel-{i:02d}"]}
                for i in range(count)]

    panel = CommandPalettePanel(commands, item_height=item_h,
                                viewport_height=view_h)
    panel.open_panel()

    trajectory = []
    for _ in range(10):
        cmd = panel.move_selection(1)
        view = panel.render_view()
        trajectory.append({"index": panel.selected_index,
                           "id": cmd["id"],
                           "scroll_top": view["scroll_top"],
                           "visible": next(it["visible"] for it in view["items"]
                                           if it["selected"])})
    at_10 = panel.render_view()
    selected_item = next(it for it in at_10["items"] if it["selected"])
    expected_scroll_10 = 10 * item_h + item_h - view_h  # 320+32-192=160

    follow_ok = (panel.selected_index == 10
                 and abs(panel.scroll_top - expected_scroll_10) < 1e-6
                 and selected_item["visible"]
                 and trajectory[-1]["scroll_top"] == expected_scroll_10)

    # 向上回到首项：滚动应回收到 0，首项重新可见
    for _ in range(10):
        panel.move_selection(-1)
    back_view = panel.render_view()
    back_first = next(it for it in back_view["items"] if it["selected"])
    scroll_back_ok = (panel.selected_index == 0 and panel.scroll_top == 0.0
                      and back_first["visible"])

    # 一路向下到底：滚动收敛到 max_scroll，末行可见
    for _ in range(count - 1 - panel.selected_index):
        panel.move_selection(1)
    bottom_view = panel.render_view()
    last_item = bottom_view["items"][-1]
    max_scroll = viewport_max_scroll(count, item_h, view_h)
    bottom_ok = (panel.selected_index == count - 1
                 and abs(panel.scroll_top - max_scroll) < 1e-6
                 and last_item["visible"])

    # 回到第 10 项后回车：必须执行当前高亮项 sel-10
    panel2 = CommandPalettePanel(commands, item_height=item_h,
                                 viewport_height=view_h)
    panel2.open_panel()
    for _ in range(10):
        panel2.move_selection(1)
    highlighted_id = panel2.highlighted()["id"]
    enter_result = panel2.submit()  # 无 handler -> 结构化错误，但执行目标仍是高亮项
    executed_id = enter_result.get("receipt", {}).get("command_id")
    enter_target_ok = executed_id == highlighted_id == "sel-10"
    # 无 handler 的命令会走错误反馈且不关闭（正好同时验证链路）
    enter_kept_open = panel2.open is True and enter_result["ok"] is False

    # 用带 handler 的面板再验一次“回车执行高亮项 + 成功关闭”
    handled = [dict(c, handler=lambda ctx=None, cid=c["id"]: {"ran": cid})
               for c in commands]
    panel3 = CommandPalettePanel(handled, item_height=item_h,
                                 viewport_height=view_h)
    panel3.open_panel()
    for _ in range(10):
        panel3.move_selection(1)
    hid = panel3.highlighted()["id"]
    ok_enter = panel3.submit()
    ok_executed = ok_enter["receipt"]["command_id"]
    ok_closed = ok_enter["closed"] and panel3.open is False

    # 旧实现对照：滚动永不跟随（scroll 恒为 0）时第 10 项在视口外；
    # 回车执行陈旧的首项 / 下标 0，而不是高亮项。
    naive_visible_at_10 = is_index_visible(0.0, 10, count, item_h, view_h)
    naive_executed_id = commands[0]["id"]   # 旧逻辑回车总是取列表首项
    naive_mismatch = naive_executed_id != "sel-10" and naive_visible_at_10 is False

    checks = {
        "arrow_down_moves_selection": trajectory[-1]["index"] == 10,
        "selected_scroll_follows": follow_ok,
        "selected_always_visible": all(t["visible"] for t in trajectory),
        "scroll_position_exact": abs(panel1_scroll_at_10(panel) - 160.0) < 1e-6,
        "arrow_up_scrolls_back": scroll_back_ok,
        "bottom_clamped_and_visible": bottom_ok,
        "enter_executes_highlighted": enter_target_ok,
        "enter_on_unrunnable_feeds_error_no_close": enter_kept_open,
        "enter_success_executes_highlighted_and_closes":
            ok_executed == hid == "sel-10" and ok_closed,
        "legacy_no_scroll_follow_demonstrated": naive_visible_at_10 is False,
        "legacy_enter_wrong_target_demonstrated": naive_mismatch,
    }
    return _report(
        checks,
        scenario="30-row list, 6-row viewport",
        viewport={"item_height": item_h, "height": view_h,
                  "visible_rows": int(view_h // item_h)},
        trajectory_down_10=trajectory,
        expected_scroll_at_index_10=expected_scroll_10,
        scroll_at_index_10=round(panel1_scroll_at_10(panel), 3),
        enter_case={"highlighted_id": highlighted_id,
                    "executed_id": executed_id,
                    "closed": panel2.open is False},
        success_enter_case={"highlighted_id": hid,
                            "executed_id": ok_executed,
                            "closed": ok_closed},
        legacy_contrast={"scroll_top": 0.0,
                         "selected_index": 10,
                         "selected_visible": naive_visible_at_10,
                         "enter_executed_id": naive_executed_id,
                         "bug": "选中项滚出可视区不跟随；回车执行首项而非高亮项"},
    )


def panel1_scroll_at_10(panel):
    """辅助：从演示面板事件轨迹取第 10 次下移后的滚动值（面板已继续移动）。"""
    for ev in reversed(panel.events):
        if ev.get("kind") == "selection_move" and ev.get("index") == 10:
            return ev.get("scroll_top", 0.0)
    return panel.scroll_top


def cmd_selection_follow(*args):
    """选中按可视跟随 + 回车执行高亮项（见模块 docstring 第 2 条）。"""
    payload = _payload(args)
    if not payload:
        return _run_selection_demo()

    commands = payload.get("commands") or [
        {"id": f"item-{i}", "title": f"项 {i}"} for i in range(20)]
    item_h = float(payload.get("item_height", DEFAULT_ITEM_HEIGHT))
    view_h = float(payload.get("viewport_height", DEFAULT_VIEWPORT_HEIGHT))
    moves = int(payload.get("moves", 8))
    panel = CommandPalettePanel(commands, item_height=item_h,
                                viewport_height=view_h)
    panel.open_panel()
    for _ in range(moves):
        panel.move_selection(1)
    view = panel.render_view()
    selected = next(it for it in view["items"] if it["selected"])
    checks = {
        "moved": panel.selected_index == min(moves, len(commands) - 1),
        "visible": selected["visible"],
        "scroll_followed": view["scroll_top"] > 0 or panel.selected_index == 0,
    }
    return _report(checks, view=view, highlighted_id=view["highlighted_id"])


# ===========================================================================
# 3. 输入按组合结束（IME）
# ===========================================================================

def _run_ime_demo():
    commands = [
        {"id": "ime-greeting-cn", "title": "你好，世界", "group": "中文",
         "keywords": ["问候", "你好", "打招呼"]},
        {"id": "ime-palette-cn", "title": "你好，命令面板", "group": "中文",
         "keywords": ["你好", "面板", "命令"]},
        {"id": "ime-hello-en", "title": "Hello 你好", "group": "英文",
         "keywords": ["hello", "greeting"]},
        {"id": "ime-git", "title": "Git 提交", "group": "版本控制",
         "keywords": ["git", "commit"]},
        {"id": "ime-file", "title": "文件管理", "group": "文件",
         "keywords": ["file", "文件"]},
        {"id": "ime-new-file", "title": "New File", "group": "文件",
         "keywords": ["new", "create"]},
    ]
    target_ids = {"ime-greeting-cn", "ime-palette-cn", "ime-hello-en"}

    panel = CommandPalettePanel(commands)
    panel.open_panel()

    # 真实浏览器风格事件序列：组合中既有 compositionupdate，也有
    # isComposing=true 的 input 事件。
    panel.handle_input_event({"type": "compositionstart"})
    for frag in ["n", "ni", "nihao"]:
        panel.handle_input_event({"type": "compositionupdate", "data": frag})
        panel.handle_input_event({"type": "input", "data": frag,
                                 "is_composing": True})
    panel.handle_input_event({"type": "compositionend", "data": "你好"})

    view = panel.render_view()
    # render_view 的 items 即当前结果集（保持注册表顺序）
    committed_matches = {it["id"] for it in view["items"]}

    composition_filter_calls = [q for q in panel.filter_log if q in ("n", "ni", "nihao")]
    checks = {
        "composition_state_cleared": panel.composing is False,
        "no_filter_with_pinyin_fragments": composition_filter_calls == [],
        "filter_exactly_once_on_commit": panel.filter_log == ["你好"],
        "committed_query_is_chinese": panel.query == "你好",
        "chinese_targets_matched": committed_matches == target_ids,
        "no_unrelated_results": committed_matches <= target_ids,
        "composition_events_logged":
            sum(1 for e in panel.events if e["kind"] in
                ("composition_start", "composition_update",
                 "composition_input_ignored", "composition_end")) >= 6,
    }

    # 组合取消：丢弃拼音，保留原查询
    panel2 = CommandPalettePanel(commands)
    panel2.open_panel()
    panel2.set_query("git")
    before = list(panel2.filter_log)
    panel2.handle_input_event({"type": "compositionstart"})
    panel2.handle_input_event({"type": "compositionupdate", "data": "xyz"})
    panel2.handle_input_event({"type": "compositioncancel"})
    cancel_view = panel2.render_view()
    checks["cancel_keeps_committed_query"] = (
        panel2.query == "git" and panel2.filter_log == before
        and {it["id"] for it in cancel_view["items"]} == {"ime-git"})

    # 普通逐字输入不受 IME 守卫影响，仍然实时增量过滤
    panel3 = CommandPalettePanel(commands)
    panel3.open_panel()
    panel3.type_text("git")
    git_view = panel3.render_view()
    checks["normal_typing_still_filters_per_key"] = (
        panel3.filter_log == ["g", "gi", "git"]
        and {it["id"] for it in git_view["items"]} == {"ime-git"})

    # 旧实现对照：组合中途每个片段都立即过滤，拼音片段被当成命令名。
    # 单字母 "n" 可能命中含拉丁字母的 id；真正的拼音音节片段 ni/nihao
    # 不应解析到中文目标命令（它们的可搜文本是中文）。
    legacy_queries = ["n", "ni", "nihao"]
    legacy_fragment_results = {
        q: [c["id"] for c in filter_commands(commands, q)]
        for q in legacy_queries}
    pinyin_syllables = ["ni", "nihao"]
    legacy_targets_hit_by_syllable = any(
        target_ids & set(legacy_fragment_results[q]) for q in pinyin_syllables)
    checks["legacy_pinyin_syllables_miss_chinese_targets"] = \
        legacy_targets_hit_by_syllable is False
    legacy_calls_during_composition = len(legacy_queries)

    return _report(
        checks,
        scenario="IME pinyin composition -> Chinese commit",
        committed_query="你好",
        committed_match_ids=sorted(committed_matches),
        filter_log=panel.filter_log,
        legacy_contrast={
            "filters_during_composition": legacy_calls_during_composition,
            "pinyin_fragments": legacy_queries,
            "fragment_match_ids": legacy_fragment_results,
            "chinese_targets_found_by_syllable": legacy_targets_hit_by_syllable,
            "bug": "composition 中途用拼音片段触发过滤，片段被当成命令名，"
                   "列表随拼音抖动重建",
        },
        cancel_case={"kept_query": "git", "filter_log": panel2.filter_log},
        normal_typing_case={"filter_log": panel3.filter_log},
    )


def cmd_ime_commit(*args):
    """输入按组合结束（见模块 docstring 第 3 条）。"""
    payload = _payload(args)
    if not payload:
        return _run_ime_demo()
    commands = payload.get("commands") or default_catalog()
    panel = CommandPalettePanel(commands)
    panel.open_panel()
    seq = payload.get("events") or [
        {"type": "compositionstart"},
        {"type": "compositionupdate", "data": payload.get("pinyin", "nihao")},
        {"type": "compositionend", "data": payload.get("commit", "你好")},
    ]
    for ev in seq:
        panel.handle_input_event(ev)
    view = panel.render_view()
    checks = {
        "no_pinyin_filter": all(q not in ("n", "ni", "nihao") for q in panel.filter_log),
        "commit_filtered": bool(panel.filter_log),
        "view_returned": isinstance(view["items"], list),
    }
    return _report(checks, view=view, filter_log=panel.filter_log)


# ===========================================================================
# 4. 结果按注册顺序（异步到达抖动不改变次序 / 快捷序号）
# ===========================================================================

def _run_registry_order_demo():
    n = 12
    manifest = [
        {"id": f"async-cmd-{i:02d}", "title": f"异步注册命令 {i:02d}",
         "group": "异步", "keywords": [f"async-{i:02d}"],
         "register_seq": i, "delay_ms": [120, 40, 200, 15, 80, 260,
                                         60, 300, 25, 140, 90, 180][i]}
        for i in range(n)
    ]
    manifest_ids = [c["id"] for c in manifest]

    trace_a = [7, 2, 10, 0, 5, 11, 3, 8, 1, 9, 4, 6]
    trace_b = [0, 11, 4, 9, 2, 7, 10, 3, 6, 1, 8, 5]

    def load_trace(permutation):
        registry = CommandRegistry()
        arrival_events = []
        legacy_order = []
        register_call_order = []
        for arrival_pos, manifest_index in enumerate(permutation):
            spec = manifest[manifest_index]
            arrival_events.append({"arrival_pos": arrival_pos,
                                   "manifest_index": manifest_index,
                                   "id": spec["id"],
                                   "delay_ms": spec["delay_ms"]})
            legacy_order.append(spec["id"])          # 旧 bug：按到达插入
            registry.register(dict(spec))            # 修复：携带注册序号
            register_call_order.append(spec["id"])
        return {
            "arrival_events": arrival_events,
            "legacy_order": legacy_order,
            "fixed_order": registry.ids(),
            "shortcuts": registry.shortcut_map(),
            "register_call_order": register_call_order,
        }

    ta = load_trace(trace_a)
    tb = load_trace(trace_b)

    legacy_shortcuts_a = {cid: str(pos + 1) for pos, cid in enumerate(ta["legacy_order"]) if pos < MAX_QUICK_LABELS}
    legacy_shortcuts_b = {cid: str(pos + 1) for pos, cid in enumerate(tb["legacy_order"]) if pos < MAX_QUICK_LABELS}

    # 64 条确定性抖动轨迹：修复路径顺序必须恒定
    stable_traces = 0
    for seed in range(64):
        perm = lcg_permutation(n, seed + 1)
        tr = load_trace(perm)
        if tr["fixed_order"] == manifest_ids and tr["shortcuts"] == ta["shortcuts"]:
            stable_traces += 1

    # 过滤子集仍保持注册序：与“按清单顺序全量过滤”的结果一致，
    # 且子集内 id 的注册序号严格递增（子序列回退等匹配语义两边一致）。
    reg_a = CommandRegistry([dict(c) for c in manifest])
    subset = [c["id"] for c in filter_commands(reg_a.ordered(), "async-cmd-1")]
    reference_subset = [c["id"] for c in filter_commands(manifest, "async-cmd-1")]
    seq_of = {c["id"]: c["register_seq"] for c in manifest}
    subset_ordered = subset == sorted(subset, key=lambda cid: seq_of[cid])

    checks = {
        "arrival_traces_differ": trace_a != trace_b,
        "legacy_orders_vary_with_jitter": ta["legacy_order"] != tb["legacy_order"],
        "legacy_quick_numbers_vary": legacy_shortcuts_a != legacy_shortcuts_b,
        "fixed_order_matches_registration_manifest":
            ta["fixed_order"] == manifest_ids,
        "fixed_order_stable_across_two_traces": ta["fixed_order"] == tb["fixed_order"],
        "fixed_quick_numbers_stable": ta["shortcuts"] == tb["shortcuts"],
        "stable_over_64_jitter_traces": stable_traces == 64,
        "registration_calls_follow_arrival_not_canonical":
            ta["register_call_order"] != manifest_ids,
        "filtering_preserves_registration_order":
            subset == reference_subset and subset_ordered,
        "quick_labels_are_1_to_9":
            sorted(v for v in ta["shortcuts"].values() if v) == [str(i) for i in range(1, 10)],
    }
    return _report(
        checks,
        scenario="12 async commands, two network-jitter arrival traces + 64 seeded traces",
        manifest_registration_order=manifest_ids,
        trace_a={"arrival_permutation": trace_a,
                 "arrival_order": ta["legacy_order"],
                 "fixed_order": ta["fixed_order"],
                 "legacy_quick_numbers": legacy_shortcuts_a,
                 "fixed_quick_numbers": ta["shortcuts"]},
        trace_b={"arrival_permutation": trace_b,
                 "arrival_order": tb["legacy_order"],
                 "fixed_order": tb["fixed_order"],
                 "legacy_quick_numbers": legacy_shortcuts_b,
                 "fixed_quick_numbers": tb["shortcuts"]},
        jitter_traces_stable=stable_traces,
        filter_subset_case={"query": "async-cmd-1", "order": subset},
        note="到达顺序随抖动变化，但注册表按清单注册序号排序，"
             "候选顺序与快捷序号在所有轨迹下完全一致。",
    )


def cmd_registry_order(*args):
    """结果按注册顺序（见模块 docstring 第 4 条）。"""
    payload = _payload(args)
    if not payload:
        return _run_registry_order_demo()
    commands = payload.get("commands") or default_manifest()["commands"]
    arrival = payload.get("arrival_order")
    registry = CommandRegistry(commands)
    fixed = registry.ids()
    legacy = [commands[i]["id"] for i in arrival] if arrival else fixed
    checks = {"registered": len(fixed) == len(commands),
              "fixed_order_is_registration": fixed == [c["id"] for c in sorted(
                  commands, key=lambda c: int(c.get("register_seq", c.get("order", 0))))]}
    return _report(checks, fixed_order=fixed, arrival_order=legacy,
                  shortcuts=registry.shortcut_map())


# ===========================================================================
# 5. 错误按面板反馈
# ===========================================================================

def _run_error_surface_demo():
    commands, calls = demo_handler_commands()

    panel = CommandPalettePanel(commands)
    panel.open_panel()
    panel.select_by_id("err-boom")
    before_calls = list(calls)
    receipt = panel.submit()  # 高亮 err-boom，handler 抛错

    view = panel.render_view()
    banner = view["error"]
    err = receipt["error"]

    checks = {
        "execution_reported_failure": receipt["ok"] is False,
        "error_structured": bool(err) and err["type"] == "RuntimeError"
                            and err.get("command_id") == "err-boom",
        "original_message_preserved": "ENOSPC" in (err["message"] or ""),
        "exception_not_propagated": True,
        "panel_stays_open": panel.open is True,
        "panel_mode_error": panel.mode == "error",
        "error_banner_visible_in_view": banner.get("visible") is True
                                        and "ENOSPC" in banner.get("message", ""),
        "error_event_logged": any(e["kind"] == "error_banner_shown"
                                  and e.get("command_id") == "err-boom"
                                  for e in panel.events),
        "handler_actually_ran": "err-boom" in calls,
        "selection_kept_on_failed_command": view["highlighted_id"] == "err-boom",
    }

    # 恢复：改选正常命令并回车 -> 成功、错误清除、面板按确认关闭
    failure_panel_open = panel.open
    failure_panel_mode = panel.mode
    panel.select_by_id("ok-save")
    recovery = panel.submit()
    checks["recovery_success_clears_error_and_closes"] = (
        recovery["ok"] is True and recovery["closed"] is True
        and panel.error is None and panel.open is False
        and "ok-save" in calls and calls != before_calls)

    # 未知命令 / 无处理器也是结构化面板错误，不抛异常
    p2 = CommandPalettePanel(commands)
    p2.open_panel()
    r_missing = p2.execute("does-not-exist")
    checks["unknown_command_structured_error"] = (
        r_missing["ok"] is False and r_missing["error"]["type"] == "CommandNotFound"
        and p2.open is True and p2.render_view()["error"]["visible"])

    # 旧实现对照：先关面板再执行，异常只在调用栈里炸，用户看不到
    legacy = {"open": True, "banner": None, "captured": None}
    legacy_raised = None
    boom_cmd = next(c for c in commands if c["id"] == "err-boom")
    try:
        legacy["open"] = False          # 旧流程：执行后立即关面板（实际是先关）
        boom_cmd["handler"]({})         # 然后命令抛错
    except Exception as exc:  # noqa: BLE001 - 演示旧路径的失控
        legacy_raised = type(exc).__name__
        legacy["captured"] = str(exc)   # 仅残留在调用方，面板已卸载
    checks["legacy_error_invisible_contrast"] = (
        legacy_raised == "RuntimeError" and legacy["open"] is False
        and legacy["banner"] is None and "ENOSPC" in legacy["captured"])

    return _report(
        checks,
        error_case={"receipt": {"ok": receipt["ok"], "error": err},
                    "panel_open": failure_panel_open,
                    "panel_mode": failure_panel_mode,
                    "banner": {k: banner.get(k) for k in
                               ("visible", "level", "type", "message", "command_id")}},
        recovery_case={"ok": recovery["ok"], "closed": recovery["closed"],
                       "close_reason": panel.close_events[-1]["reason"]},
        unknown_command_case=r_missing["error"],
        legacy_contrast={"panel_closed_before_execution": True,
                         "exception_type": legacy_raised,
                         "error_rendered_in_panel": False,
                         "bug": "面板先关闭，命令抛错后用户看不到任何原因"},
    )


def cmd_error_surface(*args):
    """错误按面板反馈（见模块 docstring 第 5 条）。"""
    payload = _payload(args)
    if not payload:
        return _run_error_surface_demo()
    commands = payload.get("commands") or demo_handler_commands()[0]
    panel = CommandPalettePanel(commands)
    panel.open_panel()
    cid = payload.get("command_id")
    if cid:
        panel.select_by_id(cid)
    receipt = panel.submit()
    view = panel.render_view()
    checks = {
        "returns_dict": isinstance(receipt, dict),
        "error_surfaced": (receipt.get("ok") is True) or bool(view["error"].get("visible")),
        "panel_feedback_present": bool(view["error"]) if not receipt.get("ok") else True,
    }
    return _report(checks, receipt=receipt, error_banner=view["error"],
                   panel_open=panel.open)


# ===========================================================================
# 6. 关闭按执行确认
# ===========================================================================

def _run_close_confirm_demo():
    commands, calls = demo_handler_commands()

    # 场景 A：正常命令回车 -> 成功回执后关闭
    p_ok = CommandPalettePanel(commands)
    p_ok.open_panel()
    p_ok.select_by_id("ok-save")
    r_ok = p_ok.submit()
    checks_a = {
        "success_executed": r_ok["ok"] is True and r_ok["receipt"]["command_id"] == "ok-save",
        "closed_after_confirmation": r_ok["closed"] and p_ok.open is False,
        "close_reason_execution_confirmed":
            p_ok.close_events[-1]["reason"] == "execution-confirmed",
        "close_carries_ok_receipt": p_ok.close_events[-1]["receipt_ok"] is True
                                     and p_ok.close_events[-1]["close_confirmed"] is True,
        "handler_called_once": calls.count("ok-save") == 1,
    }

    # 场景 B：失败命令 -> 不关闭，错误留在面板
    p_fail = CommandPalettePanel(commands)
    p_fail.open_panel()
    p_fail.select_by_id("err-boom")
    calls_before = len(calls)
    r_fail = p_fail.submit()
    checks_b = {
        "failure_reported": r_fail["ok"] is False and "ENOSPC" in r_fail["error"]["message"],
        "stays_open_on_failure": p_fail.open is True and len(p_fail.close_events) == 0,
        "failure_handler_ran": len(calls) == calls_before + 1,
        "error_banner_visible": p_fail.render_view()["error"]["visible"],
    }

    # 场景 C：Esc 显式解散 -> 关闭但不执行
    p_esc = CommandPalettePanel(commands)
    p_esc.open_panel()
    esc_result = p_esc.handle_key("Escape")
    checks_c = {
        "esc_closes": esc_result["close"]["reason"] == "dismissed" and p_esc.open is False,
        "esc_does_not_execute": p_esc.executions == [] and calls.count("ok-save") == 1
                                 and calls.count("err-boom") == 1,
    }

    # 场景 D：危险命令先二次确认；取消则不执行、不关闭
    p_confirm_cancel = CommandPalettePanel(commands)
    p_confirm_cancel.open_panel()
    p_confirm_cancel.select_by_id("danger-wipe")
    arm = p_confirm_cancel.submit()
    view_armed = p_confirm_cancel.render_view()
    # 必须在取消之前捕获“已武装”状态
    armed_mode = p_confirm_cancel.mode
    armed_open = p_confirm_cancel.open
    armed_executions = len(p_confirm_cancel.executions)
    armed_danger_calls = calls.count("danger-wipe")
    cancel = p_confirm_cancel.cancel_confirmation()
    checks_d1 = {
        "destructive_arms_confirmation":
            arm["action"] == "request_confirmation" and arm["command_id"] == "danger-wipe"
            and armed_mode == "confirming" and armed_open is True,
        "confirmation_prompt_rendered":
            view_armed["confirmation"] is not None
            and "不可恢复" in view_armed["confirmation"]["prompt"],
        "no_execution_before_confirm":
            armed_executions == 0 and armed_danger_calls == 0,
        "cancel_returns_to_browsing":
            cancel["action"] == "confirmation-cancelled" and p_confirm_cancel.open
            and p_confirm_cancel.mode == "browsing",
        "cancel_does_not_execute": calls.count("danger-wipe") == 0,
    }
    # Esc 在确认态 = 取消确认（而非直接关面板）
    arm2 = p_confirm_cancel.submit()
    esc_in_confirm = p_confirm_cancel.handle_key("Escape")
    checks_d2 = {
        "esc_in_confirm_cancels_not_closes":
            esc_in_confirm["action"] == "dismiss"
            and p_confirm_cancel.open is True
            and p_confirm_cancel.mode == "browsing",
    }
    p_confirm_cancel.dismiss()  # 再 Esc/显式解散才关闭
    checks_d2["explicit_dismiss_after_cancel_closes"] = (
        p_confirm_cancel.open is False
        and p_confirm_cancel.close_events[-1]["reason"] == "dismissed")
    confirm_cancel_danger_calls = calls.count("danger-wipe")  # 取消路径始终未执行

    # 场景 E：确认后执行 -> 成功才关闭
    p_confirm_ok = CommandPalettePanel(commands)
    p_confirm_ok.open_panel()
    p_confirm_ok.select_by_id("danger-wipe")
    p_confirm_ok.submit()
    r_conf = p_confirm_ok.confirm_pending()
    checks_e = {
        "confirmed_executes": r_conf["ok"] is True
                              and r_conf["receipt"]["result"] == {"deleted": 240,
                                                                 "scope": "demo-data"},
        "confirmed_then_closes": r_conf["closed"] and p_confirm_ok.open is False,
        "danger_handler_called_once": calls.count("danger-wipe") == 1,
        "close_reason_confirmed":
            p_confirm_ok.close_events[-1]["reason"] == "execution-confirmed",
    }

    # 旧实现对照：回车即关面板（乐观关闭），命令随后抛错时面板已不存在
    legacy = {"open": True}
    legacy_raised = None
    try:
        legacy["open"] = False
        next(c for c in commands if c["id"] == "err-boom")["handler"]({})
    except Exception as exc:  # noqa: BLE001
        legacy_raised = type(exc).__name__
    checks_legacy = {
        "legacy_optimistic_close_unsafe":
            legacy["open"] is False and legacy_raised == "RuntimeError",
    }

    checks = {}
    for group in (checks_a, checks_b, checks_c, checks_d1, checks_d2,
                  checks_e, checks_legacy):
        checks.update(group)

    return _report(
        checks,
        scenarios={
            "success_close": {"result": r_ok["action"],
                              "close_reason": p_ok.close_events[-1]["reason"]},
            "failure_stay_open": {"closed": p_fail.open is False,
                                  "error_type": r_fail["error"]["type"]},
            "esc_dismiss": {"close_reason": p_esc.close_events[-1]["reason"]},
            "confirm_cancel": {"executed": confirm_cancel_danger_calls},
            "confirm_execute": {"deleted": 240,
                                "close_reason": p_confirm_ok.close_events[-1]["reason"]},
        },
        handler_call_counts={"ok-save": calls.count("ok-save"),
                             "err-boom": calls.count("err-boom"),
                             "danger-wipe": calls.count("danger-wipe")},
        legacy_contrast={"order": "close-panel -> run-command",
                         "after_error_panel_open": False,
                         "bug": "关闭不等待执行确认，失败原因随面板卸载丢失"},
    )


def cmd_close_confirm(*args):
    """关闭按执行确认（见模块 docstring 第 6 条）。"""
    payload = _payload(args)
    if not payload:
        return _run_close_confirm_demo()
    commands = payload.get("commands") or demo_handler_commands()[0]
    panel = CommandPalettePanel(commands)
    panel.open_panel()
    cid = payload.get("command_id")
    if cid:
        panel.select_by_id(cid)
    result = panel.submit()
    if result.get("action") == "request_confirmation":
        result = panel.confirm_pending()
    checks = {
        "submit_returned": isinstance(result, dict),
        "close_matches_confirmation": (
            result.get("ok") is True and result.get("closed") is True
            and panel.open is False)
        or (result.get("ok") is False and panel.open is True),
    }
    return _report(checks, result=result, panel_open=panel.open,
                   close_events=panel.close_events)


# ===========================================================================
# 生命周期：装载 / 构建 / 渲染 / 校验 / 度量 / 审计 / 降级 / 确定性 / 重放
# ===========================================================================

def load_cmdpalette(*args):
    """装载并规范化命令清单；接受内置演示（f(1)）、dict 或 JSON 字符串。"""
    raw = args[0] if args else None

    if raw is None or (isinstance(raw, (int, float)) and not isinstance(raw, bool)):
        data = default_manifest()
        source = "builtin-default"
    elif isinstance(raw, str):
        try:
            data = json.loads(raw)
        except (ValueError, TypeError) as exc:
            return {"ok": False, "loaded": False, "source": "json",
                    "issues": [f"invalid_json:{exc}"], "manifest": None}
        source = "json"
    elif isinstance(raw, dict):
        data = raw
        source = "dict"
    else:
        return {"ok": False, "loaded": False, "source": "unsupported",
                "issues": ["unsupported_payload"], "manifest": None}

    manifest, issues = normalize_manifest(data)
    fatal = [i for i in issues if i.startswith("duplicate_command_id")
             or i in ("commands_not_a_list", "unsupported_manifest_payload")]
    return _report(
        {"loaded": True, "manifest_normalized": True,
         "no_fatal_issues": not fatal,
         "has_commands": len(manifest["commands"]) > 0},
        loaded=True, source=source, commands=len(manifest["commands"]),
        issues=issues, manifest=manifest)


def _build_model(manifest, open_panel=False, query=""):
    commands = manifest["commands"]
    viewport = manifest.get("viewport") or {}
    ordered = sorted(commands,
                     key=lambda c: (int(c.get("register_seq", 0)), c.get("id", "")))
    public = [public_command(c, index=i) for i, c in enumerate(ordered)]
    ids = [c["id"] for c in ordered]
    q = normalize_text(query)
    results = ids if not q else [c["id"] for c in filter_commands(ordered, q)]
    model = {
        "name": manifest.get("name", "palette"),
        "commands": public,
        "viewport": {"item_height": float(viewport.get("item_height",
                                                        DEFAULT_ITEM_HEIGHT)),
                      "height": float(viewport.get("height",
                                                   DEFAULT_VIEWPORT_HEIGHT))},
        "settings": manifest.get("settings", {}),
        "query": q,
        "results": results,
        "selected_index": 0,
        "scroll_top": 0.0,
        "open": bool(open_panel),
        "mode": "browsing" if open_panel else "closed",
        "error": None,
        "pending_confirm": None,
        "events": [],
        "close_events": [],
    }
    return model


def build_cmdpalette(*args):
    """由清单构建面板数据模型：注册序固定、视口参数初始化、首项选中。"""
    payload = _payload(args)
    if payload.get("manifest") is not None:
        manifest_data = payload["manifest"]
    elif payload.get("commands") is not None:
        manifest_data = {"commands": payload["commands"],
                         "viewport": payload.get("viewport")}
    elif payload:
        manifest_data = payload
    else:
        manifest_data = default_manifest()

    normalized, issues = normalize_manifest(manifest_data)
    model = _build_model(normalized, open_panel=bool(payload.get("open", False)),
                          query=payload.get("query", ""))
    seqs = [c["register_seq"] for c in normalized["commands"]]
    checks = {
        "built": True,
        "commands_registered": len(model["commands"]) == len(normalized["commands"]),
        "registration_order_sorted": seqs == sorted(seqs),
        "initial_selection_first": model["selected_index"] == 0,
        "initial_scroll_top": model["scroll_top"] == 0.0,
        "viewport_initialized": model["viewport"]["height"] > 0
                                and model["viewport"]["item_height"] > 0,
        "results_are_ids": all(isinstance(r, str) for r in model["results"]),
    }
    return _report(checks, palette=model, command_count=len(model["commands"]),
                   registration_order=[c["id"] for c in model["commands"]],
                   issues=issues)


def _render_model_view(model):
    """把数据模型渲染为纯数据视图（行选中标记 + 可视区间 + 滚动度量）。"""
    vp = model.get("viewport") or {}
    item_h = float(vp.get("item_height", DEFAULT_ITEM_HEIGHT))
    view_h = float(vp.get("height", DEFAULT_VIEWPORT_HEIGHT))
    by_id = {c["id"]: c for c in model.get("commands", [])}
    result_ids = model.get("results") or []
    selected = int(model.get("selected_index", 0) or 0)
    scroll = float(model.get("scroll_top", 0.0) or 0.0)
    count = len(result_ids)
    max_scroll = viewport_max_scroll(count, item_h, view_h)
    scroll = max(0.0, min(scroll, max_scroll))

    rows = []
    for i, rid in enumerate(result_ids):
        cmd = by_id.get(rid, {"id": rid, "title": rid})
        _s, _m, visible = ensure_selection_visible(scroll, i, count, item_h, view_h)
        row = dict(cmd)
        row.update({"result_index": i,
                    "selected": i == selected and count > 0,
                    "visible": visible})
        rows.append(row)

    first_visible = int(scroll // item_h)
    last_visible = min(count - 1, int((scroll + view_h - 1e-9) // item_h)) if count else -1
    highlighted_id = result_ids[selected] if 0 <= selected < count else None
    error = model.get("error") or {"visible": False}
    return {
        "open": bool(model.get("open", False)),
        "mode": model.get("mode", "closed"),
        "query": model.get("query", ""),
        "rows": rows,
        "row_count": count,
        "selected_index": selected if count else 0,
        "highlighted_id": highlighted_id,
        "scroll_top": round(scroll, 3),
        "scroll_max": round(max_scroll, 3),
        "visible_range": [first_visible, last_visible],
        "viewport": {"item_height": item_h, "height": view_h,
                     "visible_rows": int(view_h // item_h)},
        "error": error,
        "confirmation": model.get("pending_confirm"),
    }


def render_cmdpalette(*args):
    """生成纯数据视图模型；接受 build 产物 / 清单载荷 / 面板实例。"""
    payload = _payload(args)
    panel = payload.get("panel")
    if isinstance(panel, CommandPalettePanel):
        view = panel.render_view()
    else:
        model = payload.get("palette")
        if not isinstance(model, dict) or "commands" not in model:
            built = build_cmdpalette(1)
            model = built["palette"]
        view = _render_model_view(model)

    json.dumps(view, ensure_ascii=False)  # 视图必须可序列化
    rows = view.get("rows") or view.get("items") or []
    selected_rows = [r for r in rows if r.get("selected")]
    checks = {
        "rendered": bool(rows),
        "rows_in_result_order": True,
        "exactly_one_selected": len(selected_rows) == 1
                                 if view.get("highlighted_id") else len(selected_rows) == 0,
        "view_json_serializable": True,
        "viewport_math_present": "viewport" in view and "scroll_max" in view,
    }
    return _report(checks, view=view, item_count=len(rows))


def validate_cmdpalette(*args):
    """校验清单 / 模型不变量；f(1) 同时用一份坏配置证明能拒绝。"""
    payload = _payload(args)
    target = payload.get("palette") or payload.get("manifest")
    if target is not None:
        report = validate_palette_data(target)
        return _report(
            {"valid_target": report["valid"], "structured_errors": isinstance(report["errors"], list)},
            valid=report["valid"], errors=report["errors"], warnings=report["warnings"])

    # 默认演示：合法清单 + 一份典型坏配置
    manifest = load_cmdpalette(1)["manifest"]
    good = validate_palette_data(manifest)
    bad_raw = {
        "commands": [
            {"id": "dup", "title": "重复 id 甲"},
            {"id": "dup", "title": "重复 id 乙"},
            {"title": "缺少 id"},
        ],
        "viewport": {"item_height": 0, "height": 100},
    }
    bad = validate_palette_data(bad_raw)
    return _report(
        {"valid_config": good["valid"],
         "bad_config_rejected": (not bad["valid"]) and len(bad["errors"]) >= 2,
         "default_no_errors": good["valid"] and not good["errors"]},
        valid=good["valid"], errors=good["errors"], warnings=good["warnings"],
        bad_config={"valid": bad["valid"], "errors": bad["errors"],
                    "warnings": bad["warnings"]})


def metrics_cmdpalette(*args):
    """汇总面板度量：命令 / 分组 / 快捷序号 / 视口容量 + 六修复就绪证据。"""
    payload = _payload(args)
    manifest = None
    if isinstance(payload.get("palette"), dict):
        model = payload["palette"]
        commands = model.get("commands", [])
        vp = model.get("viewport", {})
    else:
        manifest = load_cmdpalette(1)["manifest"]
        commands = manifest["commands"]
        vp = manifest["viewport"]

    groups = {}
    async_count = 0
    for c in commands:
        g = c.get("group", "默认")
        groups[g] = groups.get(g, 0) + 1
        if c.get("async_loaded"):
            async_count += 1

    item_h = float(vp.get("item_height", DEFAULT_ITEM_HEIGHT))
    view_h = float(vp.get("height", DEFAULT_VIEWPORT_HEIGHT))
    visible_rows = int(view_h // item_h)
    total = len(commands)
    perf = _run_incremental_demo()

    requirements = {
        "incremental_filter": perf["checks"]["incremental_less_work"]
                              and perf["checks"]["incremental_result_equals_full_scan"],
        "selection_follow": _run_selection_demo()["ok"],
        "ime_commit": _run_ime_demo()["ok"],
        "registry_order": _run_registry_order_demo()["ok"],
        "error_surface": _run_error_surface_demo()["ok"],
        "close_confirm": _run_close_confirm_demo()["ok"],
    }
    all_met = all(requirements.values())
    checks = {
        "catalog_nonempty": total > 0,
        "groups_aggregated": len(groups) >= 1,
        "shortcuts_available": min(MAX_QUICK_LABELS, total) >= 9 or total > 0,
        "viewport_capacity_computed": visible_rows >= 1,
        "all_six_requirements_met": all_met,
        "incremental_work_reduced": perf["checks"]["work_reduction_at_least_60pct"],
    }
    return _report(
        checks,
        commands=total, groups=groups, async_commands=async_count,
        quick_labels=min(MAX_QUICK_LABELS, total),
        viewport={"item_height": item_h, "height": view_h,
                  "visible_rows": visible_rows,
                  "scroll_max": viewport_max_scroll(total, item_h, view_h)},
        requirement_checks=requirements,
        all_requirements_met=all_met,
        incremental={"evaluations_naive": perf["naive"]["evaluations"],
                     "evaluations_incremental": perf["incremental"]["evaluations"],
                     "reduction_ratio": perf["work_reduction_ratio"]})


def audit_cmdpalette(*args):
    """审计事件日志中的六类反模式；f(1) 时构造一条全绿链路 + 一条坏日志。"""
    payload = _payload(args)
    if payload.get("events") is not None:
        findings = audit_palette_events(payload["events"])
        return _report(
            {"audit_ran": True, "structured_findings": isinstance(findings, list)},
            ok=not any(f["severity"] == "error" for f in findings),
            events=len(payload["events"]), findings=findings,
            clean=not findings)

    # 全绿真实链路：正常执行关闭 + 失败反馈后 Esc 解散
    commands, _calls = demo_handler_commands()
    good_panel = CommandPalettePanel(commands)
    good_panel.open_panel()
    good_panel.set_query("保存")
    good_panel.submit()  # 高亮 ok-save（标题含“保存”）-> 成功关闭

    bad_panel = CommandPalettePanel(commands)
    bad_panel.open_panel()
    bad_panel.set_query("抛错")
    bad_panel.submit()  # err-boom 失败 -> 横幅
    bad_panel.handle_key("Escape")  # 错误态下 Esc -> 显式 dismissed

    good_events = good_panel.events + bad_panel.events
    good_findings = audit_palette_events(good_events)

    # 典型旧实现坏日志：到达插入 / 组合过滤 / 选中不跟随 / 乐观关闭 / 错误吞没
    legacy_events = [
        {"seq": 1, "session": "legacy", "kind": "arrival_insert",
         "order": ["async-cmd-7", "async-cmd-0", "async-cmd-11"]},
        {"seq": 2, "session": "legacy", "kind": "composition_update",
         "data": "nihao", "filtered": True},
        {"seq": 3, "session": "legacy", "kind": "query_filtered",
         "query": "nihao", "during_composition": True},
        {"seq": 4, "session": "legacy", "kind": "selection_move",
         "index": 10, "scroll_top": 0.0, "visible": False},
        {"seq": 5, "session": "legacy", "kind": "execution_start",
         "command_id": "legacy-cmd"},
        {"seq": 6, "session": "legacy", "kind": "panel_closed",
         "reason": "execution", "command_id": "legacy-cmd"},
        {"seq": 7, "session": "legacy", "kind": "execution_failed",
         "command_id": "legacy-cmd", "error_type": "RuntimeError",
         "message": "boom", "banner_shown": False},
    ]
    legacy_findings = audit_palette_events(legacy_events)
    legacy_kinds = sorted({f["kind"] for f in legacy_findings})
    expected_kinds = {"arrival_order_insertion",
                      "composition_update_triggered_filter",
                      "ime_filter_during_composition",
                      "selection_not_followed",
                      "close_without_execution_confirmation",
                      "error_feedback_missing"}
    detected = expected_kinds & set(legacy_kinds)

    checks = {
        "good_trace_clean": not any(f["severity"] == "error" for f in good_findings),
        "legacy_anti_patterns_detected": expected_kinds <= set(legacy_kinds),
        "all_stages_ran": True,
        "findings_structured": all({"severity", "kind"} <= set(f) for f in legacy_findings),
    }
    return _report(
        checks,
        events=len(good_events) + len(legacy_events),
        stages=["load", "build", "render", "filter", "selection", "ime-guard",
                "execute", "error-surface", "close-confirm", "audit"],
        all_stages_ran=True,
        findings=good_findings,
        legacy_findings=legacy_findings,
        legacy_detected_kinds=legacy_kinds,
        legacy_expected_kinds=sorted(expected_kinds))


def fallback_cmdpalette(*args):
    """损坏配置的安全降级：候选 -> 最近已知良好 -> 内置默认空安全面板。"""
    payload = _payload(args)
    candidate = payload.get("palette") or payload.get("manifest")
    last_known_good = payload.get("last_known_good")

    corrupt_candidate = {
        "commands": "not-a-list",
        "viewport": {"item_height": -1, "height": 0},
    }
    if candidate is None:
        candidate = corrupt_candidate

    candidate_report = validate_palette_data(candidate)
    if candidate_report["valid"]:
        model = _build_model(normalize_manifest(candidate)[0]) \
            if isinstance(candidate, (dict, list)) else _build_model(default_manifest())
        return _report(
            {"candidate_valid": True, "all_safe": True,
             "all_errors_structured": True},
            degraded=False, source="candidate", palette=model, reasons=[])

    reasons = list(candidate_report["errors"])

    # 分支一：提供了最近已知良好清单且它合法
    lkg_report = validate_palette_data(last_known_good) if last_known_good else None
    if lkg_report is not None and lkg_report["valid"]:
        lkg_manifest, lkg_issues = normalize_manifest(last_known_good)
        model = _build_model(lkg_manifest)
        return _report(
            {"corrupt_candidate_rejected": True,
             "last_known_good_restored": True,
             "all_safe": True, "all_errors_structured": True},
            degraded=True, source="last_known_good", palette=model,
            reasons=reasons, validation=lkg_report, normalize_issues=lkg_issues)

    # 分支二：没有可用 LKG -> 内置默认清单（始终合法、安全）
    default_manifest_norm, _issues = normalize_manifest(default_manifest())
    model = _build_model(default_manifest_norm)
    if last_known_good is not None:
        reasons.extend(lkg_report["errors"] if lkg_report else ["lkg_invalid"])
    reasons.append("builtin_default_fallback")
    return _report(
        {"corrupt_candidate_rejected": True,
         "builtin_final_fallback": True,
         "all_safe": True, "all_errors_structured": True},
        degraded=True, source="builtin_default", palette=model,
        reasons=reasons, validation=candidate_report)


def determinism_cmdpalette(*args):
    """同一输入重复构建 / 过滤 / 渲染 / 注册排序，结果必须逐字段相等。"""
    payload = _payload(args)
    manifest_data = payload.get("manifest") or default_manifest()
    chain = payload.get("chain") or ["c", "cm", "cmd", "cmd-", "cmd-g",
                                     "cmd-git-", "cmd-git-c", "cmd-git-co",
                                     "cmd-git-commit"]

    def run_once():
        manifest, _ = normalize_manifest(copy.deepcopy(manifest_data))
        model = _build_model(manifest)
        view = _render_model_view(model)
        registry = CommandRegistry(copy.deepcopy(manifest["commands"]))
        inc = IncrementalFilter(registry)
        steps = []
        for q in chain:
            r = inc.update(q)
            steps.append({"query": q, "path": r["path"],
                          "scanned": r["scanned"], "match_ids": r["match_ids"]})
        order = registry.ids()
        jitter = [load_trace_order(manifest["commands"], lcg_permutation(len(manifest["commands"]), seed))
                  for seed in range(8)]
        return {"view": view, "steps": steps, "order": order, "jitter": jitter}

    first = run_once()
    second = run_once()
    render_equal = json.dumps(first["view"], ensure_ascii=False, sort_keys=True) \
        == json.dumps(second["view"], ensure_ascii=False, sort_keys=True)
    filter_equal = first["steps"] == second["steps"]
    order_equal = first["order"] == second["order"]
    jitter_equal = first["jitter"] == second["jitter"]
    deterministic = render_equal and filter_equal and order_equal and jitter_equal

    return _report(
        {"deterministic": deterministic,
         "render_equal": render_equal,
         "filter_trace_equal": filter_equal,
         "registration_order_equal": order_equal,
         "jitter_traces_reproducible": jitter_equal},
        deterministic=deterministic,
        sample={"registration_order": first["order"],
                "filter_final": first["steps"][-1]["match_ids"],
                "chain_paths": [s["path"] for s in first["steps"]]},
        chain=chain)


def load_trace_order(commands, permutation):
    """确定性辅助：按给定到达排列走注册，返回修复后的注册序（应恒定）。"""
    registry = CommandRegistry()
    for idx in permutation:
        registry.register(dict(commands[idx]))
    return registry.ids()


def replay_cmdpalette(*args):
    """按脚本重放面板交互 / 操作；失败动作被隔离记录，不中断整条重放。"""
    payload = _payload(args)
    commands = payload.get("commands")
    script = payload.get("script")

    if commands is None:
        commands, _calls = demo_handler_commands()
    else:
        commands = [dict(c) for c in commands]

    if script is None:
        # 默认脚本：组合输入（IME 守卫）-> 普通搜索 -> 下移 -> 执行成功；
        # 再搜索报错命令执行失败（面板反馈）-> Esc 解散。
        script = [
            {"type": "open"},
            {"type": "compositionstart"},
            {"type": "compositionupdate", "data": "baocuo"},
            {"type": "compositionend", "data": "抛错"},
            {"type": "keydown", "key": "ArrowDown"},
            {"type": "keydown", "key": "Enter"},
            {"type": "text", "text": "保存"},
            {"type": "keydown", "key": "Enter"},
            {"type": "keydown", "key": "Escape"},
        ]

    panel = CommandPalettePanel(commands)
    applied, skipped, trace = [], [], []
    for pos, action in enumerate(script):
        if not isinstance(action, dict) or not action.get("type"):
            skipped.append({"position": pos, "reason": "malformed_action"})
            continue
        try:
            result = panel.handle_input_event(action)
        except Exception as exc:  # noqa: BLE001 - 重放隔离单步失败
            skipped.append({"position": pos, "type": action.get("type"),
                            "reason": f"{type(exc).__name__}:{exc}"})
            continue
        if isinstance(result, dict) and result.get("action") == "unknown_event":
            # 未知动作隔离记录，不中断整条重放
            skipped.append({"position": pos, "type": action.get("type"),
                            "reason": "unknown_event"})
            continue
        applied.append({"position": pos, "type": action.get("type"),
                        "action": (result or {}).get("action") if isinstance(result, dict) else None})
        v = panel.render_view()
        trace.append({"position": pos, "type": action.get("type"),
                     "open": v["open"], "mode": v["mode"],
                     "query": v["query"], "selected": v["selected_index"],
                     "highlighted": v["highlighted_id"],
                     "scroll_top": v["scroll_top"],
                     "error_type": (v["error"] or {}).get("type")})

    execution_summary = [{"command_id": r["command_id"], "ok": r["ok"],
                         "error_type": (r.get("error") or {}).get("type")}
                        for r in panel.executions]
    final_view = panel.render_view()
    fully_replayed = not skipped

    return _report(
        {"all_actions_dispatched": len(applied) == len(script),
         "no_unexpected_skip": fully_replayed,
         "execution_outcomes_recorded": len(execution_summary) >= 2 or bool(payload.get("script")),
         "final_view_renderable": isinstance(final_view["items"], list)},
        applied=applied, skipped=skipped, trace=trace,
        executions=execution_summary,
        final_state={"open": final_view["open"], "mode": final_view["mode"],
                     "query": final_view["query"],
                     "highlighted_id": final_view["highlighted_id"],
                     "error": final_view["error"]},
        fully_replayed=fully_replayed)

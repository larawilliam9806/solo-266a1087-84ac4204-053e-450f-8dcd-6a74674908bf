"""值班告警抑制台 —— 核心告警逻辑。

与 Web 框架完全解耦，便于单元测试。

概念模型：
- 依赖表 deps: dict[服务, set[上游服务]]，"A -> B" 表示 A 依赖 B，B 是 A 的上游。
- 服务状态 status: "ok" | "fault"。
- 通知去重 notified: 同一服务从故障到恢复（一个故障episode）最多通知一次，
  恢复时将其移出 notified，下一次故障可再次通知。

告警规则：
1. 服务故障时，沿依赖链（传递闭包）查找仍处于故障的上游：
   有 -> 暂缓通知（抑制）；没有 -> 立即通知。
2. 上游恢复后，为所有仍在故障且已无故障上游的服务补发通知。
3. 依赖表提交后先校验（必须无环），校验通过进入"待确认"状态；
   校验与待确认期间，告警仍按原表处理。
4. 确认换表时，按整份新表 + 当时的故障状态决定补发哪些通知；
   若换表失败（如确认时发现环），沿用原表，且本次换表不得留下任何通知。

恢复流量观察（watch）：
5. 同一时间只允许一场观察；值班员选中服务并给出所需连续健康秒数后开始观察。
   计时范围是"目标服务 + 当前启用依赖表下它的全部直接/间接上游"。
6. 范围内任一服务出故障（包括两次页面刷新之间的短故障），立即打断计时；
   故障状态不会因为"已经过去了"而自愈，必须上报恢复后才可能重新计时。
   全部恢复后，若这次故障在开始观察之前就已存在，则等本轮故障全部恢复后再开始计时；
   若故障发生在计时过程中，则全部恢复的时刻立即重新开始计时。
7. 页面刷新不会重置计时；只有范围内服务的故障/恢复事件会维护计时状态。
8. 换表：新表下目标的上游集合不变则沿用计时；集合变化则按新范围从头观察。
9. 确认恢复流量时由服务端按确认那一刻的状态判定：达标则结束观察，
   未达标则观察继续。观察可提前取消。
10. 故障/恢复上报不会为观察额外遍历依赖图：观察在启动/换表时算好范围，
    上报时只按范围成员做 O(1) 查找，再对范围做一次线性扫描维护计数。
"""
from __future__ import annotations

import json
import math
import threading
import time
from dataclasses import asdict, dataclass, field

STATUS_OK = "ok"
STATUS_FAULT = "fault"

REASON_FAULT = "fault"                      # 故障即时通知
REASON_UPSTREAM_RECOVERED = "upstream_recovered"  # 上游恢复补发
REASON_TABLE_SWITCH = "table_switch"        # 换表补发


class TableFormatError(ValueError):
    """依赖表文本格式错误。"""


# ---------------------------------------------------------------------------
# 依赖表解析与校验
# ---------------------------------------------------------------------------

def normalize_table(raw) -> dict[str, set[str]]:
    """把 {服务: [上游...]} 规范化为 dict[str, set[str]]，并补全所有被引用服务。"""
    deps: dict[str, set[str]] = {}
    if raw is None:
        return deps
    if not isinstance(raw, dict):
        raise TableFormatError("依赖表必须是 {服务: [上游...]} 的映射")
    for svc, ups in raw.items():
        svc = str(svc).strip()
        if not svc:
            raise TableFormatError("服务名不能为空")
        deps.setdefault(svc, set())
        if isinstance(ups, str) or not hasattr(ups, "__iter__"):
            raise TableFormatError(f"服务 {svc} 的上游必须是列表")
        for up in ups:
            up = str(up).strip()
            if not up:
                raise TableFormatError(f"服务 {svc} 存在空的上游名")
            deps[svc].add(up)
            deps.setdefault(up, set())
    return deps


def find_cycle(deps: dict[str, set[str]]) -> list[str] | None:
    """检测依赖图中的环。返回环路径（首尾相接）或 None。迭代式 DFS，避免递归深度限制。"""
    color: dict[str, int] = {}  # 缺省=白, 1=灰(在栈中), 2=黑(已完成)
    for start in deps:
        if color.get(start):
            continue
        color[start] = 1
        path = [start]
        stack = [(start, iter(sorted(deps.get(start, ()))))]
        while stack:
            node, it = stack[-1]
            descended = False
            for nxt in it:
                c = color.get(nxt, 0)
                if c == 1:  # 回边 -> 发现环
                    idx = path.index(nxt)
                    return path[idx:] + [nxt]
                if c == 0:
                    color[nxt] = 1
                    path.append(nxt)
                    stack.append((nxt, iter(sorted(deps.get(nxt, ())))))
                    descended = True
                    break
            if not descended:
                stack.pop()
                path.pop()
                color[node] = 2
    return None


def parse_table_text(text: str) -> dict[str, set[str]]:
    """解析用户提交的依赖表文本。

    支持两种格式：
    1. 行格式，每行一条：
         A -> B     表示 A 依赖 B（B 是 A 的上游）
         A          单独一行，声明一个无依赖服务
         # 开头为注释
    2. JSON：
         {"dependencies": {"A": ["B"]}}
         {"edges": [["A", "B"]]}
         或直接 {"A": ["B"]}
    """
    text = (text or "").strip()
    if not text:
        return {}

    data = None
    if text[0] in "{[":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise TableFormatError(f"JSON 解析失败: {exc}") from exc

    if data is not None:
        if isinstance(data, dict) and "dependencies" in data:
            return normalize_table(data["dependencies"])
        if isinstance(data, dict) and "edges" in data:
            edges = data["edges"]
            if not isinstance(edges, list):
                raise TableFormatError("edges 必须是 [[A, B], ...] 列表")
            raw: dict[str, list[str]] = {}
            for edge in edges:
                if not isinstance(edge, (list, tuple)) or len(edge) != 2:
                    raise TableFormatError(f"非法的边: {edge!r}")
                a, b = str(edge[0]).strip(), str(edge[1]).strip()
                raw.setdefault(a, []).append(b)
            return normalize_table(raw)
        if isinstance(data, dict):
            return normalize_table(data)
        raise TableFormatError("无法识别的 JSON 结构，应为 dependencies/edges/直接映射")

    raw: dict[str, list[str]] = {}
    for lineno, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "->" in line:
            a, b = (part.strip() for part in line.split("->", 1))
            if not a or not b:
                raise TableFormatError(f"第 {lineno} 行格式错误: {line!r}")
            raw.setdefault(a, []).append(b)
        else:
            raw.setdefault(line, [])
    return normalize_table(raw)


# ---------------------------------------------------------------------------
# 恢复流量观察
# ---------------------------------------------------------------------------

def upstream_closure(service: str, table: dict[str, set[str]]) -> set[str]:
    """目标服务在给定依赖表下的全部直接/间接上游（不含目标自身）。"""
    seen: set[str] = set()
    stack = list(table.get(service, ()))
    while stack:
        node = stack.pop()
        if node in seen:
            continue
        seen.add(node)
        stack.extend(table.get(node, ()))
    return seen


@dataclass
class RecoveryWatch:
    """一场恢复流量观察。

    scope: 计时范围（目标 + 全部直接/间接上游）。
    dirty: 范围内尚未恢复的故障服务。计时只在 dirty 为空时进行。
    since: 最近一次"范围内全部健康"的起点（monotonic 秒）。
    deadline: since + required。
    计时期间任何范围成员出故障都立即入 dirty，因此不依赖页面刷新的采样，
    两次刷新之间发生又恢复的短故障同样会打断计时。

    本类不是线程安全的，所有方法均须在 AlertCenter 的锁内调用。
    """

    target: str
    required: float
    scope: frozenset[str]
    started_at: float
    since: float
    deadline: float
    dirty: set[str] = field(default_factory=set)

    # ---- 只读展示 ----

    def _fmt(self, seconds: float) -> str:
        if abs(seconds - round(seconds)) < 1e-9:
            return str(int(round(seconds)))
        return f"{seconds:.1f}"

    def has_active_fault(self) -> bool:
        return bool(self.dirty)

    def healthy_for(self, now: float) -> float:
        """本轮已连续健康的秒数；存在未恢复故障时为 0。"""
        if self.dirty:
            return 0.0
        return max(0.0, now - self.since)

    def remaining(self, now: float) -> float:
        if self.dirty:
            return float(self.required)
        return max(0.0, self.deadline - now)

    def is_satisfied(self, now: float) -> bool:
        return not self.dirty and now >= self.deadline

    def view(self, now: float) -> dict:
        dirty = sorted(self.dirty)
        if dirty:
            phase = "blocked"
            text = (
                f"故障中：{', '.join(dirty)}；全部恢复后需重新连续健康 "
                f"{self._fmt(self.required)} 秒"
            )
        else:
            phase = "satisfied" if self.is_satisfied(now) else "counting"
            text = (
                f"已连续健康 {self._fmt(self.healthy_for(now))} 秒，"
                f"剩余 {self._fmt(self.remaining(now))} 秒"
            )
        return {
            "active": True,
            "target": self.target,
            "required_seconds": self.required,
            "scope": sorted(self.scope),
            "healthy_services": sorted(self.scope - self.dirty),
            "faulty_services": dirty,
            "phase": phase,
            "countdown_seconds": round(self.remaining(now), 3),
            "healthy_seconds": round(self.healthy_for(now), 3),
            "satisfied": self.is_satisfied(now),
            "message": text,
            "started_at": self.started_at,
        }

    # ---- 状态维护 ----

    def on_fault(self, service: str) -> None:
        # 计时期间出故障：从事件发生那一刻起停止计时
        self.dirty.add(service)

    def on_recovery(self, service: str) -> None:
        self.dirty.discard(service)
        if not self.dirty:
            # 计时过程中出过故障，则全部恢复的时刻即重新计时的起点
            self.since = time.monotonic()
            self.deadline = self.since + self.required

    def reset(self, scope: set[str], faulty: set[str], now: float) -> None:
        """换表后按新范围从头观察；换表前就已存在的故障不阻止计时开始，
        但需待其本轮恢复（恢复得越晚，连续健康时间自然越短）。"""
        self.scope = frozenset(scope)
        self.dirty = set(faulty)
        self.started_at = now
        self.since = now
        self.deadline = now + self.required


def _parse_required_seconds(value) -> float | None:
    """把用户输入的"连续健康秒数"规范化为正数；非法返回 None。"""
    if isinstance(value, bool):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return seconds


# ---------------------------------------------------------------------------
# 通知与告警中心
# ---------------------------------------------------------------------------

@dataclass
class Notification:
    id: int
    service: str
    message: str
    reason: str
    ts: float


class AlertCenter:
    """告警中心：持有全部状态，所有操作都在锁内完成，保证换表等操作的原子性。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self.status: dict[str, str] = {}
            self.active_table: dict[str, set[str]] = {}
            self.pending_table: dict[str, set[str]] | None = None
            self.notified: set[str] = set()
            self.inbox: list[Notification] = []
            self.watch: RecoveryWatch | None = None
            self._next_id = 1

    # ---- 内部工具（调用方须持锁） ----

    def _fault_upstreams(self, service: str, table: dict[str, set[str]]) -> set[str]:
        """沿依赖链（传递闭包）找出当前处于故障状态的上游。"""
        seen: set[str] = set()
        bad: set[str] = set()
        stack = list(table.get(service, ()))
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            if self.status.get(node, STATUS_OK) == STATUS_FAULT:
                bad.add(node)
            stack.extend(table.get(node, ()))
        return bad

    def _watch_scope(self, target: str, table: dict[str, set[str]]) -> set[str]:
        """观察计时范围：目标自身 + 全部直接/间接上游。仅在启动/换表时调用。"""
        return {target} | upstream_closure(target, table)

    def _watch_on_fault(self, service: str) -> None:
        """故障上报时维护观察（不遍历依赖图，仅做范围成员判断）。"""
        watch = self.watch
        if watch is not None and service in watch.scope:
            watch.on_fault(service)

    def _watch_on_recovery(self, service: str) -> None:
        """恢复上报时维护观察（不遍历依赖图，仅做范围成员判断）。"""
        watch = self.watch
        if watch is not None and service in watch.scope:
            watch.on_recovery(service)

    def _notify(self, service: str, reason: str) -> Notification | None:
        """发送通知；同一故障episode内已通知过则跳过。"""
        if service in self.notified:
            return None
        self.notified.add(service)
        note = Notification(
            id=self._next_id,
            service=service,
            message=f"服务 {service} 故障告警",
            reason=reason,
            ts=time.time(),
        )
        self._next_id += 1
        self.inbox.append(note)
        return note

    def _catch_up(self, table: dict[str, set[str]], reason: str) -> list[str]:
        """为所有仍在故障、未被通知且已无故障上游的服务补发通知。"""
        sent: list[str] = []
        for svc in sorted(self.status):
            if self.status[svc] != STATUS_FAULT or svc in self.notified:
                continue
            if self._fault_upstreams(svc, table):
                continue
            if self._notify(svc, reason):
                sent.append(svc)
        return sent

    # ---- 故障 / 恢复上报 ----

    def report_fault(self, service: str) -> dict:
        service = (service or "").strip()
        if not service:
            return {"ok": False, "error": "服务名不能为空"}
        with self._lock:
            self.status[service] = STATUS_FAULT
            self._watch_on_fault(service)
            bad = sorted(self._fault_upstreams(service, self.active_table))
            if bad:
                # 有故障上游 -> 暂缓通知
                return {"ok": True, "service": service, "notified": False, "suppressed_by": bad}
            note = self._notify(service, REASON_FAULT)
            return {"ok": True, "service": service, "notified": note is not None, "suppressed_by": []}

    def report_recovery(self, service: str) -> dict:
        service = (service or "").strip()
        if not service:
            return {"ok": False, "error": "服务名不能为空"}
        with self._lock:
            self.status[service] = STATUS_OK
            # 故障episode结束，下次故障可重新通知
            self.notified.discard(service)
            self._watch_on_recovery(service)
            # 上游恢复后，为仍在故障且已无故障上游的服务补发
            sent = self._catch_up(self.active_table, REASON_UPSTREAM_RECOVERED)
            return {"ok": True, "recovered": service, "catch_up": sent}

    # ---- 依赖表：提交校验 -> 待确认 -> 确认启用 ----

    def submit_table(self, text: str) -> dict:
        """校验并暂存依赖表。校验/待确认期间告警仍按原表处理。"""
        try:
            deps = parse_table_text(text)
        except TableFormatError as exc:
            return {"ok": False, "error": str(exc)}
        cycle = find_cycle(deps)
        if cycle:
            return {"ok": False, "error": "依赖表存在环，拒绝提交", "cycle": cycle}
        with self._lock:
            self.pending_table = deps
            return {
                "ok": True,
                "services": len(deps),
                "edges": sum(len(v) for v in deps.values()),
                "message": "校验通过，待确认启用（期间告警仍按原表处理）",
            }

    def confirm_table(self) -> dict:
        """确认启用待确认的依赖表。

        成功：按整份新表 + 当前故障状态计算补发通知，然后原子切换。
        失败：沿用原表，本次换表不留下任何通知。
        """
        with self._lock:
            if self.pending_table is None:
                return {"ok": False, "error": "没有待确认的依赖表"}
            candidate = self.pending_table

            # 确认时再次校验；失败则沿用原表，且不做任何状态变更（不留通知）
            cycle = find_cycle(candidate)
            if cycle:
                self.pending_table = None
                return {"ok": False, "error": "依赖表存在环，启用失败，已沿用原表", "cycle": cycle}

            # 先算后改：按新表与当时的故障状态决定补发对象
            targets = [
                svc
                for svc in sorted(self.status)
                if self.status[svc] == STATUS_FAULT
                and svc not in self.notified
                and not self._fault_upstreams(svc, candidate)
            ]

            # 原子提交：换表 + 补发
            self.active_table = candidate
            self.pending_table = None
            for svc in candidate:
                self.status.setdefault(svc, STATUS_OK)
            sent = [svc for svc in targets if self._notify(svc, REASON_TABLE_SWITCH)]
            watch_reset = self._watch_on_table_switch()
            result = {"ok": True, "message": "新依赖表已启用", "catch_up": sent}
            if watch_reset:
                result["watch_reset"] = True
            return result

    def _watch_on_table_switch(self) -> bool:
        """换表后维护观察。调用方须持锁且已切换到新表。

        新表下目标的上游集合与观察范围一致则沿用计时；
        集合变化则按新范围从头观察。返回是否重置了观察。
        """
        watch = self.watch
        if watch is None:
            return False
        scope = self._watch_scope(watch.target, self.active_table)
        if scope == watch.scope:
            return False
        now = time.monotonic()
        faulty = {svc for svc in scope if self.status.get(svc, STATUS_OK) == STATUS_FAULT}
        watch.reset(scope, faulty, now)
        return True

    def discard_pending_table(self) -> dict:
        with self._lock:
            had = self.pending_table is not None
            self.pending_table = None
            return {"ok": True, "discarded": had}

    # ---- 恢复流量观察 ----

    def start_watch(self, service: str, required_seconds) -> dict:
        """开始观察某个服务的恢复流量。同一时间只允许一场观察。

        计时范围为目标 + 当前启用依赖表下它的全部直接/间接上游。
        """
        service = (service or "").strip()
        if not service:
            return {"ok": False, "error": "请选择要恢复流量的服务"}
        required = _parse_required_seconds(required_seconds)
        if required is None:
            return {"ok": False, "error": "所需连续健康秒数必须是大于 0 的数字"}
        with self._lock:
            if self.watch is not None:
                return {
                    "ok": False,
                    "error": f"已有进行中的观察（{self.watch.target}），请先取消",
                    "watch": self.watch.view(time.monotonic()),
                }
            now = time.monotonic()
            scope = self._watch_scope(service, self.active_table)
            self.status.setdefault(service, STATUS_OK)
            faulty = {svc for svc in scope if self.status.get(svc, STATUS_OK) == STATUS_FAULT}
            self.watch = RecoveryWatch(
                target=service,
                required=required,
                scope=frozenset(scope),
                started_at=now,
                since=now,
                deadline=now + required,
                dirty=faulty,
            )
            return {"ok": True, "watch": self.watch.view(now)}

    def watch_status(self) -> dict:
        """当前观察快照（页面轮询刷新不会改变计时状态）。"""
        with self._lock:
            if self.watch is None:
                return {"active": False}
            return self.watch.view(time.monotonic())

    def confirm_watch(self) -> dict:
        """确认恢复流量。服务端按确认这一刻的状态判定：
        达标则结束观察，未达标则观察继续。"""
        with self._lock:
            if self.watch is None:
                return {"ok": False, "error": "当前没有进行中的观察"}
            now = time.monotonic()
            if not self.watch.is_satisfied(now):
                return {
                    "ok": False,
                    "error": "尚未达标，观察继续",
                    "watch": self.watch.view(now),
                }
            watch = self.watch
            self.watch = None
            return {
                "ok": True,
                "message": f"服务 {watch.target} 已连续健康达标，恢复流量",
                "target": watch.target,
                "healthy_seconds": round(watch.healthy_for(now), 3),
                "scope": sorted(watch.scope),
                "watch": {"active": False},
            }

    def cancel_watch(self) -> dict:
        with self._lock:
            had = self.watch is not None
            target = self.watch.target if had else None
            self.watch = None
            return {"ok": True, "cancelled": had, "target": target, "watch": {"active": False}}

    # ---- 收件箱与状态快照 ----

    def clear_inbox(self) -> dict:
        with self._lock:
            n = len(self.inbox)
            self.inbox.clear()
            return {"ok": True, "cleared": n}

    def snapshot(self) -> dict:
        with self._lock:
            services = []
            for name in sorted(self.status):
                entry = {
                    "name": name,
                    "status": self.status[name],
                    "notified": name in self.notified,
                }
                if self.status[name] == STATUS_FAULT and name not in self.notified:
                    entry["suppressed_by"] = sorted(
                        self._fault_upstreams(name, self.active_table)
                    )
                services.append(entry)
            return {
                "services": services,
                "active_table": {k: sorted(v) for k, v in sorted(self.active_table.items())},
                "pending_table": (
                    {k: sorted(v) for k, v in sorted(self.pending_table.items())}
                    if self.pending_table is not None
                    else None
                ),
                "inbox": [asdict(n) for n in reversed(self.inbox)],
                "watch": (
                    self.watch.view(time.monotonic())
                    if self.watch is not None
                    else {"active": False}
                ),
            }

"""恢复流量观察测试，逐条对应需求。"""
import pytest

import app.alert_core as core
from app.alert_core import AlertCenter


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def monotonic(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    fake = FakeClock()
    monkeypatch.setattr(core.time, "monotonic", fake.monotonic)
    return fake


@pytest.fixture
def center(clock):
    """启用 web->db->disk、cache->db 的表，清空收件箱。"""
    c = AlertCenter()
    assert c.submit_table("web -> db\ndb -> disk\ncache -> db")["ok"]
    assert c.confirm_table()["ok"]
    c.clear_inbox()
    return c


# ------------------------------------------------------------ 开始 / 唯一性

def test_start_watch_requires_service_and_positive_seconds(center):
    assert center.start_watch("", 60)["ok"] is False
    assert center.start_watch("web", 0)["ok"] is False
    assert center.start_watch("web", -1)["ok"] is False
    assert center.start_watch("web", "abc")["ok"] is False
    assert center.watch_status() == {"active": False}


def test_only_one_watch_at_a_time(center):
    assert center.start_watch("web", 60)["ok"]
    r = center.start_watch("db", 30)
    assert r["ok"] is False
    assert "已有进行中的观察" in r["error"]
    # 原观察未被替换
    assert center.watch_status()["target"] == "web"


def test_watch_scope_includes_all_direct_and_indirect_upstreams(center):
    r = center.start_watch("web", 60)
    assert set(r["watch"]["scope"]) == {"web", "db", "disk"}
    # cache 不是 web 的上游
    assert "cache" not in r["watch"]["scope"]


# ------------------------------------------------------------ 连续健康计时

def test_counts_continuous_healthy_seconds(center, clock):
    center.start_watch("web", 60)
    clock.advance(30)
    st = center.watch_status()
    assert st["phase"] == "counting"
    assert st["satisfied"] is False
    assert st["healthy_seconds"] == 30
    assert st["countdown_seconds"] == 30
    clock.advance(31)
    assert center.watch_status()["satisfied"] is True


def test_page_refresh_does_not_reset_timer(center, clock):
    center.start_watch("web", 60)
    for _ in range(5):
        clock.advance(10)
        center.watch_status()
        center.snapshot()
    assert center.watch_status()["healthy_seconds"] == 50


def test_fault_anywhere_in_scope_blocks_and_restarts(center, clock):
    center.start_watch("web", 60)
    clock.advance(40)          # 已连续健康 40 秒
    center.report_fault("disk")  # 传递上游故障
    st = center.watch_status()
    assert st["phase"] == "blocked"
    assert st["faulty_services"] == ["disk"]
    assert st["satisfied"] is False
    clock.advance(40)
    center.report_recovery("disk")  # 全部恢复 -> 从此刻重新计时
    clock.advance(30)
    st = center.watch_status()
    assert st["phase"] == "counting"
    assert st["healthy_seconds"] == 30
    assert st["satisfied"] is False
    clock.advance(31)
    assert center.watch_status()["satisfied"] is True


def test_short_fault_between_page_refreshes_still_breaks_timer(center, clock):
    """两次页面刷新之间发生又恢复的短故障，也必须打断计时。"""
    center.start_watch("web", 60)
    clock.advance(30)
    center.report_fault("db")
    center.report_recovery("db")   # 页面还没刷新，故障已恢复
    clock.advance(31)
    st = center.watch_status()
    assert st["satisfied"] is False   # 原有的 30 秒作废
    assert st["healthy_seconds"] == 31


def test_fault_on_unrelated_service_does_not_affect_watch(center, clock):
    center.start_watch("web", 60)
    clock.advance(20)
    center.report_fault("cache")   # cache 不在 web 的上游范围
    assert center.watch_status()["healthy_seconds"] == 20
    clock.advance(41)
    assert center.watch_status()["satisfied"] is True


def test_preexisting_fault_must_recover_before_timer_starts(center, clock):
    center.report_fault("db")
    center.start_watch("web", 60)
    st = center.watch_status()
    assert st["phase"] == "blocked"
    assert st["faulty_services"] == ["db"]
    clock.advance(100)
    assert center.watch_status()["satisfied"] is False
    center.report_recovery("db")
    clock.advance(59)
    assert center.watch_status()["satisfied"] is False
    clock.advance(2)
    assert center.watch_status()["satisfied"] is True


# ------------------------------------------------------------ 确认 / 取消

def test_confirm_before_threshold_keeps_watch_running(center, clock):
    center.start_watch("web", 60)
    clock.advance(59)
    r = center.confirm_watch()
    assert r["ok"] is False
    assert center.watch_status()["active"] is True
    clock.advance(2)
    assert center.confirm_watch()["ok"] is True
    assert center.watch_status() == {"active": False}


def test_confirm_uses_state_at_confirmation_moment(center, clock):
    center.start_watch("web", 60)
    clock.advance(61)              # 单看时间已达标
    center.report_fault("disk")    # 但确认那一刻磁盘故障
    r = center.confirm_watch()
    assert r["ok"] is False
    assert r["watch"]["phase"] == "blocked"
    assert center.watch_status()["active"] is True


def test_confirm_catches_fault_that_happened_and_recovered(center, clock):
    center.start_watch("web", 60)
    clock.advance(61)
    center.report_fault("web")
    center.report_recovery("web")  # 短故障已恢复，但计时已重来
    assert center.confirm_watch()["ok"] is False


def test_cancel_watch(center, clock):
    center.start_watch("web", 60)
    clock.advance(10)
    r = center.cancel_watch()
    assert r["ok"] is True and r["cancelled"] is True
    assert center.watch_status() == {"active": False}
    assert center.cancel_watch()["cancelled"] is False
    # 取消后可以开始新的观察
    assert center.start_watch("db", 10)["ok"]


def test_reset_clears_watch(center):
    center.start_watch("web", 60)
    center.reset()
    assert center.watch_status() == {"active": False}


# ------------------------------------------------------------ 换表与观察

def test_table_switch_with_same_scope_keeps_timer(center, clock):
    center.start_watch("web", 60)
    clock.advance(40)
    # 新表下 web 的上游集合仍为 {db, disk}，只是多了无关服务
    assert center.submit_table("web -> db\ndb -> disk\ncache -> db\nother")["ok"]
    r = center.confirm_table()
    assert r["ok"] is True
    assert "watch_reset" not in r
    assert center.watch_status()["healthy_seconds"] == 40


def test_table_switch_with_changed_scope_restarts_from_new_scope(center, clock):
    center.start_watch("web", 60)
    clock.advance(40)
    # 新表下 web 不再依赖 disk
    assert center.submit_table("web -> db\ndb\ncache -> db")["ok"]
    r = center.confirm_table()
    assert r["watch_reset"] is True
    clock.advance(5)
    st = center.watch_status()
    assert set(st["scope"]) == {"web", "db"}
    assert st["healthy_seconds"] == 5
    assert st["satisfied"] is False


def test_table_switch_restart_reflects_fault_state(center, clock):
    center.report_fault("disk")
    center.start_watch("web", 60)
    clock.advance(10)
    # 新表下 web 不再依赖 disk -> 范围变化，按新范围从头观察
    assert center.submit_table("web -> db\ndb\ncache -> db")["ok"]
    center.confirm_table()
    st = center.watch_status()
    assert st["phase"] == "counting"
    assert st["healthy_seconds"] == 0
    clock.advance(61)
    assert center.watch_status()["satisfied"] is True


def test_pending_table_does_not_affect_watch_scope(center, clock):
    center.start_watch("web", 60)
    center.submit_table("web")   # 只待确认，尚未启用
    clock.advance(30)
    st = center.watch_status()
    assert set(st["scope"]) == {"web", "db", "disk"}
    assert st["healthy_seconds"] == 30


# ------------------------------------------------- 故障/恢复上报不做额外遍历

def test_fault_and_recovery_reports_do_not_walk_graph_for_watch(center, monkeypatch):
    center.start_watch("web", 60)

    calls = []
    real_closure = core.upstream_closure

    def counting_closure(service, table):
        calls.append(service)
        return real_closure(service, table)

    monkeypatch.setattr(core, "upstream_closure", counting_closure)
    center.report_fault("db")
    center.report_recovery("db")
    center.report_fault("unrelated")
    center.report_recovery("unrelated")
    assert calls == []   # 观察维护只做范围成员查找，不遍历依赖图


# ------------------------------------------------------------ HTTP API

def test_http_watch_endpoints(center, clock):
    from app import create_app

    client = create_app(center).test_client()

    r = client.post("/api/watch/start", json={"service": "web", "seconds": 60})
    assert r.status_code == 200 and r.get_json()["ok"]
    assert client.post("/api/watch/start", json={"service": "db", "seconds": 5}).status_code == 400
    assert client.post("/api/watch/start", json={"service": "web", "seconds": 0}).status_code == 400

    assert client.get("/api/watch").get_json()["active"] is True
    assert client.get("/api/state").get_json()["watch"]["target"] == "web"

    clock.advance(30)
    r = client.post("/api/watch/confirm")
    assert r.status_code == 409 and r.get_json()["ok"] is False
    assert client.get("/api/watch").get_json()["active"] is True

    clock.advance(31)
    r = client.post("/api/watch/confirm")
    assert r.status_code == 200 and r.get_json()["ok"] is True
    assert client.get("/api/watch").get_json() == {"active": False}

    # 没有观察时确认 / 取消
    assert client.post("/api/watch/confirm").status_code == 409
    assert client.post("/api/watch/cancel").get_json()["cancelled"] is False

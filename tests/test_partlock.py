# -*- coding: utf-8 -*-
"""合并期标称片长锁 · 三面一致与并发保护验收。

失败测甲：合并卡片仍显示进行中，但策略附页标称片长被改写为 2MB。
失败测乙：分片落盘详情把未获准的 2MB 误标为已生效。
争用失败测：两路并发把 MRG-RUN 片长改向不同兆数造成互相覆盖。
以及：不停服热修压测期间锁定防线不得失效，且压测零失败。
"""
import os
import sqlite3

import pytest

SEED_MERGE = "MRG-RUN"
SEED_SESSION = "SES-RUN"
SEED_SIZE = 8.0
REJECT = "合并进行中，拒绝修改标称片长"


@pytest.fixture(autouse=True)
def lab(tmp_path, monkeypatch):
    monkeypatch.setenv("OBJSHARD_DATA", str(tmp_path / "lab"))
    from db import connect, ensure_db
    from seed import seed_data

    seed_data()
    ensure_db()
    yield tmp_path / "lab"


def _db():
    from db import connect

    return connect()


def _session_size(session_no=SEED_SESSION):
    with _db() as conn:
        row = conn.execute(
            "SELECT part_size FROM shard_session WHERE session_no=? ORDER BY id DESC LIMIT 1",
            (session_no,),
        ).fetchone()
    return None if row is None else float(row["part_size"])


def _set_merge_status(merge_no, status):
    with _db() as conn:
        conn.execute(
            "UPDATE merge_complete SET status=? WHERE merge_no=?",
            (status, merge_no),
        )
        conn.commit()


def _views():
    from services import partlock

    return partlock.view_payload("MRG-RUN")


# ---------------------------------------------------------------------------
# 基线：三面唯一口径
# ---------------------------------------------------------------------------
def test_all_three_surfaces_show_locked_8mb():
    from services import partlock

    board = partlock.board()
    view = partlock.view(SEED_MERGE)
    assert view["merge_in_progress"] is True
    assert view["effective_size"] == SEED_SIZE
    assert view["display"] == "8MB"
    assert view["new_size_effective"] is False
    # 三页各自通过 page_bundle 读到同一口径。
    from services import completes_svc, parts_svc, sessions_svc

    for svc in (sessions_svc, parts_svc, completes_svc):
        lock = svc.page_bundle()["partlock"]
        assert lock["banner"] == REJECT
        assert any(v["merge_no"] == SEED_MERGE and v["effective_size"] == SEED_SIZE for v in lock["views"])


def test_no_shadow_size_before_rejection():
    view = _views()["view"]
    assert view["pending_size"] is None
    assert view["applied_size"] is None


# ---------------------------------------------------------------------------
# 失败测甲
# ---------------------------------------------------------------------------
def test_mutation_during_merge_rejected_and_附页_stays_8mb():
    from services import partlock

    result = partlock.request_change(SEED_MERGE, 2, "tester")
    assert result["result"] == "拒绝"
    assert result["code"] == 409
    assert result["effective_size"] == SEED_SIZE
    assert result["merge_in_progress"] is True

    # 片长主行纹丝不动；卡片仍进行中；附页仍 8MB。
    assert _session_size() == SEED_SIZE
    view = _views()["view"]
    assert view["merge_in_progress"] is True
    assert view["effective_size"] == SEED_SIZE
    assert view["pending_size"] is None
    assert view["new_size_effective"] is False


def test_策略附页_form_write_is_blocked():
    from services import sessions_svc

    with pytest.raises(ValueError) as exc:
        sessions_svc.create_item(
            {
                "session_no": SEED_SESSION,
                "bucket_code": "BKT-HOT",
                "object_key": "reports/2026/live.bin",
                "part_size": "2MB",
                "declared_parts": 2,
            },
            "admin",
        )
    assert REJECT in str(exc.value)
    # 没有新增会话行，现行片长仍为 8MB。
    assert _session_size() == SEED_SIZE
    with _db() as conn:
        count = conn.execute("SELECT COUNT(*) AS c FROM shard_session").fetchone()["c"]
    assert count == 3


# ---------------------------------------------------------------------------
# 失败测乙
# ---------------------------------------------------------------------------
def test_parts_detail_never_marks_unapproved_2mb_effective():
    from services import partlock, parts_svc

    # 直接走接口式改参被驳回。
    rejected = partlock.request_change(SEED_MERGE, 2, "tester")
    assert rejected["result"] == "拒绝"
    bundle = parts_svc.page_bundle()["partlock"]
    target = [v for v in bundle["views"] if v["merge_no"] == SEED_MERGE][0]
    assert target["effective_size"] == SEED_SIZE
    assert target["applied_size"] is None
    assert target["new_size_effective"] is False
    assert target["banner"] == REJECT


def test_new_size_only_effective_after_settle():
    from services import partlock

    _set_merge_status(SEED_MERGE, "已合并")
    after = partlock.view(SEED_MERGE)
    assert after["merge_in_progress"] is False
    assert after["effective_size"] == SEED_SIZE

    ok = partlock.request_change(SEED_MERGE, 2, "tester")
    assert ok["result"] == "已生效"
    assert ok["effective_size"] == 2.0
    view = partlock.view(SEED_MERGE)
    assert view["effective_size"] == 2.0
    assert view["new_size_effective"] is True
    assert view["merge_in_progress"] is False
    assert _session_size() == 2.0


def test_merging_and_new_size_flags_never_both_true():
    from services import partlock

    # 合并期
    during = partlock.view(SEED_MERGE)
    assert not (during["merge_in_progress"] and during["new_size_effective"])
    # 收口 + 改参后
    _set_merge_status(SEED_MERGE, "已合并")
    partlock.request_change(SEED_MERGE, 2, "tester")
    after = partlock.view(SEED_MERGE)
    assert not (after["merge_in_progress"] and after["new_size_effective"])
    assert after["banner"] == ""


# ---------------------------------------------------------------------------
# 争用失败测：并发改参
# ---------------------------------------------------------------------------
def _spawn_request(size, expected_size, expected_revision, barrier, out):
    from services import partlock

    barrier.wait(timeout=10)
    out.append(partlock.request_change(
        SEED_MERGE, size, "racer",
        expected_size=expected_size,
        expected_revision=expected_revision,
    ))


def test_concurrent_changes_do_not_overwrite():
    import threading

    from services import partlock

    _set_merge_status(SEED_MERGE, "已合并")
    base = partlock.view(SEED_MERGE)
    assert base["merge_in_progress"] is False

    barrier = threading.Barrier(2)
    results = []
    threads = [
        threading.Thread(target=_spawn_request, args=(2, base["effective_size"], base["revision"], barrier, results)),
        threading.Thread(target=_spawn_request, args=(4, base["effective_size"], base["revision"], barrier, results)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    outcomes = sorted(r["result"] for r in results)
    assert outcomes == ["冲突", "已生效"], results
    # 生效只有一路，且片长主行与锁行账实一致，绝不互相覆盖。
    final = partlock.view(SEED_MERGE)
    effective = next(r for r in results if r["result"] == "已生效")["effective_size"]
    assert final["effective_size"] == effective
    assert _session_size() == effective


def test_concurrent_changes_while_merging_all_rejected():
    import threading

    barrier = threading.Barrier(2)
    results = []
    threads = [
        threading.Thread(target=_spawn_request, args=(2, None, None, barrier, results)),
        threading.Thread(target=_spawn_request, args=(4, None, None, barrier, results)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert all(r["result"] == "拒绝" for r in results), results
    assert _session_size() == SEED_SIZE
    assert _views()["view"]["effective_size"] == SEED_SIZE


# ---------------------------------------------------------------------------
# 不停服热修压测：零失败，且锁定防线不失效
# ---------------------------------------------------------------------------
def test_hotpatch_stress_keeps_lock_intact():
    import threading
    import random
    import time

    from services import hotpatch, partlock, shard_core

    loaded = shard_core.load_parts(
        [
            {"part_number": 1, "hex": "73686172642d706172742d616c7068612d3031"},
            {"part_number": 2, "hex": "73686172642d706172742d627261766f2d30322121"},
        ]
    )["parts"]
    merged_ok = shard_core.complete_merge(loaded)
    assert merged_ok["status"] == "成功"

    failures = []
    stop = threading.Event()

    def patcher():
        n = 0
        while not stop.is_set():
            variant = "v1" if n % 2 == 0 else "v2"
            hotpatch.install(variant=variant)
            n += 1
            time.sleep(0.01)

    def merger():
        for _ in range(40):
            try:
                out = shard_core.complete_merge(loaded)
                if out["status"] != "成功":
                    failures.append(("merge", out))
            except Exception as exc:  # noqa: BLE001
                failures.append(("merge", repr(exc)))

    def locker():
        for _ in range(40):
            try:
                view = partlock.view(SEED_MERGE)
                change = partlock.request_change(SEED_MERGE, random.choice([2, 4, 16]), "racer")
                # 合并期任何改参都必须被驳回，且现行仍为 8MB。
                if change["result"] != "拒绝":
                    failures.append(("lock", change))
                if view["effective_size"] != SEED_SIZE:
                    failures.append(("view", view))
                if partlock.view(SEED_MERGE)["effective_size"] != SEED_SIZE:
                    failures.append(("post", "effective moved"))
                if _session_size() != SEED_SIZE:
                    failures.append(("db", "session moved"))
            except Exception as exc:  # noqa: BLE001
                failures.append(("lock", repr(exc)))

    p = threading.Thread(target=patcher)
    p.start()
    try:
        threads = [threading.Thread(target=merger) for _ in range(3)] + [
            threading.Thread(target=locker) for _ in range(3)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
    finally:
        stop.set()
        p.join(timeout=10)
        hotpatch.restore()

    assert not failures, failures[:5]
    assert partlock.view(SEED_MERGE)["effective_size"] == SEED_SIZE
    assert _session_size() == SEED_SIZE


def test_hotpatch_slot_and_lock_are_independent():
    from services import hotpatch, partlock, shard_core

    baseline = partlock.view(SEED_MERGE)
    hotpatch.install(variant="v1")
    patched = partlock.view(SEED_MERGE)
    assert patched["effective_size"] == baseline["effective_size"] == SEED_SIZE
    assert patched["merge_in_progress"] == baseline["merge_in_progress"] is True
    assert shard_core.verify_etag is not None
    hotpatch.restore()
    assert partlock.view(SEED_MERGE)["effective_size"] == SEED_SIZE


# ---------------------------------------------------------------------------
# HTTP 接入面
# ---------------------------------------------------------------------------
def test_http_partlock_endpoints():
    from http_core import boot, handle

    boot()
    status, body, _c, cookie, *_ = handle(
        "POST", "/api/login", {"username": "admin", "password": "admin123"}, {}, {}
    )
    assert status == 200
    token = cookie[1]
    cookies = {"objshard_session": token}

    code, payload, *_ = handle("GET", "/api/partlock/board", None, cookies, {})
    assert code == 200
    import json

    data = json.loads(payload)
    assert data["banner"] == REJECT
    assert any(v["merge_no"] == SEED_MERGE and v["display"] == "8MB" for v in data["views"])

    code, payload, *_ = handle(
        "POST", "/api/partlock/change",
        {"merge_no": SEED_MERGE, "part_size": 2}, cookies, {},
    )
    assert code == 409
    data = json.loads(payload)
    assert data["result"] == "拒绝"
    assert data["effective_size"] == SEED_SIZE


def test_http_session_form_rejects_shadow_write():
    from http_core import boot, handle
    import json

    boot()
    status, _b, _c, cookie, *_ = handle(
        "POST", "/api/login", {"username": "admin", "password": "admin123"}, {}, {}
    )
    token = cookie[1]
    cookies = {"objshard_session": token}
    code, payload, *_ = handle(
        "POST", "/api/sessions",
        {
            "session_no": SEED_SESSION,
            "bucket_code": "BKT-HOT",
            "object_key": "reports/2026/live.bin",
            "part_size": "2",
            "declared_parts": 2,
        },
        cookies, {},
    )
    assert code == 400
    assert REJECT in json.loads(payload)["error"]


def test_gate_flags_partsize_divergence():
    from services import shard_gate

    # 注入一条合并期内的影子尺寸，gate 必须报阻断。
    with _db() as conn:
        conn.execute(
            "UPDATE shard_partsize_lock SET requested_size=? WHERE merge_no=?",
            (2.0, SEED_MERGE),
        )
        conn.commit()
    items = [i for i in shard_gate.triage()["items"] if i["kind"] == "片长锁"]
    assert items and any("影子" in i["text"] for i in items)
    with _db() as conn:
        conn.execute("UPDATE shard_partsize_lock SET requested_size=NULL WHERE merge_no=?", (SEED_MERGE,))
        conn.commit()

# -*- coding: utf-8 -*-
"""合并期标称片长锁定 · 单一事实源。

三条页面（分片会话策略附页、合并完成卡片、分片落盘详情）必须从同一处
`view()` 读取现行片长，禁止各自回读 `shard_session.part_size`。

约束：
* 字节流合并尚未收口（merge_complete.status == 进行中）时，标称片长
  严格锁死为启动合并时捕获的原始值，任何改参请求一律驳回。
* 合并收口后才允许改参；收口是事务内的原子状态迁移。
* 并发改参靠 BEGIN IMMEDIATE + 版本号/期望值 CAS 保护，
  绝不出现两路并发互相覆盖片长主行。
* 锁定判定不依赖合并校验实现，热替换 `shard_core.verify_etag`
  不会击穿这道防线。
"""
from __future__ import annotations

import sqlite3
from typing import Any

from db import audit, connect, now_iso

MERGE_RUNNING = "合并中"
MERGE_SETTLED = "已收口"
MERGE_NONE = "未锁定"

REJECT_REASON = "合并进行中，拒绝修改标称片长"
CONFLICT_REASON = "并发冲突：片长已被他人改写，请刷新后再提交"
NO_MERGE_REASON = "合并任务不存在"

_IN_PROGRESS = {"进行中"}
_SETTLED = {"已合并", "待出站", "已完成", "已签发"}


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _fmt_num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def normalize_size(value: Any) -> float | None:
    """把 '8' / '8MB' / 8 统一成数值；数值口径保持使用者输入的兆数，不做字节换算。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        upper = text.upper()
        if upper.endswith("MB"):
            text = text[:-2].strip()
        elif upper.endswith("M"):
            text = text[:-1].strip()
        value = text
    num = _fmt_num(value)
    if num is None or num <= 0:
        return None
    return num


def _same(a: Any, b: Any) -> bool:
    x, y = _fmt_num(a), _fmt_num(b)
    if x is None or y is None:
        return x is None and y is None
    return abs(x - y) < 1e-9


def size_label(value: Any) -> str:
    num = _fmt_num(value)
    if num is None:
        return "—"
    if abs(num - round(num)) < 1e-9:
        return str(int(round(num))) + "MB"
    return str(round(num, 4)) + "MB"


def _event(conn: sqlite3.Connection, *, merge_no, session_no, action, frm, to, result, detail, actor) -> None:
    conn.execute(
        "INSERT INTO shard_partsize_event(merge_no, session_no, action, from_size, to_size, result, detail, actor, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (merge_no, session_no, action, _fmt_num(frm), _fmt_num(to), result, detail, actor, now_iso()),
    )


def _audit_conn(conn: sqlite3.Connection, table: str, row_id: int, action: str, detail: str, actor: str) -> None:
    """事务内审计，复用同一写连接，避免另开连接死锁。"""
    conn.execute(
        "INSERT INTO audit_log(table_name, row_id, action, detail, actor, created_at) VALUES (?,?,?,?,?,?)",
        (table, row_id, action, detail, actor, now_iso()),
    )


# ---------------------------------------------------------------------------
# 库内读取
# ---------------------------------------------------------------------------
def _lock_row(conn: sqlite3.Connection, merge_no: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM shard_partsize_lock WHERE merge_no=?", (merge_no,)
    ).fetchone()
    return dict(row) if row else None


def _merge_row(conn: sqlite3.Connection, merge_no: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM merge_complete WHERE merge_no=? ORDER BY id DESC LIMIT 1", (merge_no,)
    ).fetchone()
    return dict(row) if row else None


def _session_of_merge(conn: sqlite3.Connection, merge_no: str) -> str:
    merge = _merge_row(conn, merge_no)
    chain_no = str((merge or {}).get("chain_no") or "")
    if not chain_no:
        return ""
    row = conn.execute(
        "SELECT session_no FROM etag_chain WHERE chain_no=? ORDER BY id DESC LIMIT 1", (chain_no,)
    ).fetchone()
    return str(row["session_no"] or "") if row else ""


def _session_row(conn: sqlite3.Connection, session_no: str) -> dict[str, Any] | None:
    if not session_no:
        return None
    row = conn.execute(
        "SELECT * FROM shard_session WHERE session_no=? ORDER BY id DESC LIMIT 1", (session_no,)
    ).fetchone()
    return dict(row) if row else None


def _merge_state(merge: dict[str, Any] | None) -> str:
    status = str((merge or {}).get("status") or "")
    if status in _IN_PROGRESS:
        return MERGE_RUNNING
    if status in _SETTLED:
        return MERGE_SETTLED
    return MERGE_NONE


def _write_conn() -> sqlite3.Connection:
    conn = connect()
    conn.isolation_level = None  # 手动事务，保证 BEGIN IMMEDIATE 语义
    return conn


def _begin(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")


def _rollback(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error:
        pass


def _insert_lock(conn: sqlite3.Connection, merge_no: str, session_no: str, chain_no: str,
                 captured: float, state: str) -> dict[str, Any]:
    ts = now_iso()
    conn.execute(
        "INSERT INTO shard_partsize_lock(merge_no, session_no, chain_no, state, locked_size, "
        "captured_size, applied_size, requested_size, merge_status, revision, note, actor, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            merge_no, session_no, chain_no, state, captured, captured,
            captured if state == MERGE_SETTLED else None,
            None, "进行中" if state == MERGE_RUNNING else "已收口",
            0, "启动合并时冻结标称片长", "partlock", ts, ts,
        ),
    )
    return _lock_row(conn, merge_no) or {}


def _sync_lock(conn: sqlite3.Connection, merge_no: str, actor: str = "partlock") -> dict[str, Any] | None:
    """在写事务内把锁行与合并状态对齐：启动即捕获，收口即原子迁移。"""
    merge = _merge_row(conn, merge_no)
    if not merge:
        return None
    session_no = _session_of_merge(conn, merge_no)
    chain_no = str(merge.get("chain_no") or "")
    lock = _lock_row(conn, merge_no)
    mstate = _merge_state(merge)

    if lock is None:
        if mstate == MERGE_RUNNING:
            session = _session_row(conn, session_no)
            captured = _fmt_num((session or {}).get("part_size"))
            if captured is None:
                return None
            lock = _insert_lock(conn, merge_no, session_no, chain_no, captured, MERGE_RUNNING)
            _event(conn, merge_no=merge_no, session_no=session_no, action="capture",
                   frm=captured, to=captured, result="已锁定",
                   detail="启动合并时捕获标称片长", actor=actor)
            _audit_conn(conn, "shard_partsize_lock", int(lock.get("id") or 0), "capture",
                        "合并启动捕获片长 " + size_label(captured), actor)
            return lock
        # 合并已收口且从未锁定（如历史上线前已完成的合并）：无需补锁。
        return None

    # 已有锁：合并已收口但锁仍标记合并中 → 原子迁移，绝不同时保留两个标记。
    if mstate == MERGE_SETTLED and str(lock.get("state")) == MERGE_RUNNING:
        pending = _fmt_num(lock.get("requested_size"))
        locked = _fmt_num(lock.get("locked_size"))
        target = pending if pending is not None else locked
        ts = now_iso()
        conn.execute(
            "UPDATE shard_partsize_lock SET state=?, applied_size=?, requested_size=NULL, "
            "merge_status=?, revision=revision+1, updated_at=? WHERE id=? AND state=? AND revision=?",
            (MERGE_SETTLED, target, "已收口", ts, int(lock["id"]), MERGE_RUNNING, int(lock["revision"])),
        )
        session = _session_row(conn, session_no or str(lock.get("session_no") or ""))
        if session and pending is not None:
            conn.execute(
                "UPDATE shard_session SET part_size=?, part_size_rev=part_size_rev+1, "
                "part_size_changed_at=?, updated_at=? WHERE id=?",
                (pending, ts, ts, int(session["id"])),
            )
        _event(conn, merge_no=merge_no, session_no=session_no, action="settle",
               frm=locked, to=target, result="已收口",
               detail="字节流合并收口，片长守卫解除", actor=actor)
        _audit_conn(conn, "shard_partsize_lock", int(lock["id"]), "settle",
                    "合并收口写入生效片长 " + size_label(target), actor)
        lock = _lock_row(conn, merge_no)

    return lock


# ---------------------------------------------------------------------------
# 视图：三处页面唯一口径
# ---------------------------------------------------------------------------
def _view_from(lock: dict[str, Any] | None, session: dict[str, Any] | None,
               session_no: str = "", merge_no: str = "") -> dict[str, Any]:
    stored = _fmt_num((session or {}).get("part_size"))
    if lock is None:
        return {
            "merge_no": merge_no,
            "session_no": session_no,
            "state": MERGE_NONE,
            "locked_size": None,
            "effective_size": stored,
            "applied_size": stored,
            "pending_size": None,
            "revision": 0,
            "merge_in_progress": False,
            "new_size_effective": False,
            "change_allowed": True,
            "banner": "",
            "display": size_label(stored),
        }

    state = str(lock.get("state") or MERGE_RUNNING)
    locked = _fmt_num(lock.get("locked_size"))
    applied = _fmt_num(lock.get("applied_size"))
    pending = _fmt_num(lock.get("requested_size"))
    merging = state == MERGE_RUNNING
    effective = locked if merging else applied
    changed = (not merging) and _fmt_num(lock.get("captured_size")) is not None and not _same(applied, locked)
    banner = REJECT_REASON if merging else ""
    if merging:
        # 合并期的影子尺寸只记录在 requested_size，绝不对外充当现行参数。
        display_note = "启动合并时冻结为 " + size_label(locked)
    elif changed:
        display_note = "合并收口后生效为 " + size_label(effective)
    else:
        display_note = "现行片长 " + size_label(effective)
    return {
        "merge_no": str(lock.get("merge_no") or ""),
        "session_no": session_no or str(lock.get("session_no") or ""),
        "state": state,
        "locked_size": locked,
        "effective_size": effective,
        "applied_size": applied,
        "pending_size": pending,  # 影子值，仅在合并期可非空，永不冒充 effective
        "revision": int(lock.get("revision") or 0),
        "merge_in_progress": merging,
        "new_size_effective": bool(changed) and not merging,
        "change_allowed": not merging,
        "banner": banner,
        "note": display_note,
        "display": size_label(effective),
    }


def _view_for_merge(merge_no: str, *, sync: bool = True, actor: str = "partlock") -> dict[str, Any] | None:
    conn = _write_conn()
    try:
        if sync:
            _begin(conn)
            lock = _sync_lock(conn, merge_no, actor)
            conn.execute("COMMIT")
        else:
            lock = _lock_row(conn, merge_no)
        merge = _merge_row(conn, merge_no)
        if merge is None and lock is None:
            return None
        session_no = str((lock or {}).get("session_no") or _session_of_merge(conn, merge_no))
        session = _session_row(conn, session_no)
        if lock is None:
            mstate = _merge_state(merge)
            if mstate != MERGE_RUNNING:
                return _view_from(None, session, session_no, merge_no)
            return None
        return _view_from(lock, session, session_no, merge_no)
    finally:
        conn.close()


def view(merge_no: str | None = None, session_no: str | None = None) -> dict[str, Any] | None:
    """对外唯一入口：返回某合并/某会话的现行片长视图。"""
    merge_no = str(merge_no or "").strip()
    session_no = str(session_no or "").strip()
    if merge_no:
        return _view_for_merge(merge_no)
    if not session_no:
        # 没指定键时优先给出当前合并中的任务。
        with _ro_conn() as conn:
            row = conn.execute(
                "SELECT merge_no FROM shard_partsize_lock WHERE state=? ORDER BY id DESC LIMIT 1",
                (MERGE_RUNNING,),
            ).fetchone()
        if row:
            return _view_for_merge(str(row["merge_no"]))
        return None
    return view_for_session(session_no)


def _ro_conn() -> sqlite3.Connection:
    return connect()


def view_for_session(session_no: str) -> dict[str, Any] | None:
    session_no = str(session_no or "").strip()
    if not session_no:
        return None
    with _ro_conn() as conn:
        session = _session_row(conn, session_no)
        row = conn.execute(
            "SELECT * FROM shard_partsize_lock WHERE session_no=? "
            "ORDER BY (state=?) DESC, id DESC LIMIT 1",
            (session_no, MERGE_RUNNING),
        ).fetchone()
    lock = dict(row) if row else None
    # 保证锁与合并状态同步（例如合并已收口但锁尚未迁移）。
    if lock is not None:
        refreshed = _view_for_merge(str(lock.get("merge_no") or ""))
        if refreshed is not None:
            return refreshed
    return _view_from(None, session, session_no, merge_no=str((lock or {}).get("merge_no") or ""))


def board() -> dict[str, Any]:
    """三页共享的片长面板数据。"""
    conn = _write_conn()
    views: list[dict[str, Any]] = []
    try:
        _begin(conn)
        merges = [dict(r) for r in conn.execute("SELECT merge_no FROM merge_complete ORDER BY id").fetchall()]
        for item in merges:
            merge_no = str(item.get("merge_no") or "")
            if not merge_no:
                continue
            lock = _sync_lock(conn, merge_no, "partlock")
            session_no = str((lock or {}).get("session_no") or _session_of_merge(conn, merge_no))
            session = _session_row(conn, session_no) if session_no else None
            if lock is not None or session is not None:
                views.append(_view_from(lock, session, session_no, merge_no))
        conn.execute("COMMIT")
    except sqlite3.Error:
        _rollback(conn)
        raise
    finally:
        conn.close()

    merging = [v for v in views if v.get("merge_in_progress")]
    return {
        "title": "合并期标称片长锁",
        "count": len(views),
        "merging_count": len(merging),
        "banner": REJECT_REASON if merging else "",
        "in_progress": bool(merging),
        "effective_rule": "合并进行中一律显示启动时的原始片长；收口后才允许新值生效。",
        "views": views,
    }


def view_payload(merge_no: str | None = None, session_no: str | None = None,
                 actor: str = "partlock") -> dict[str, Any]:
    """给页面/接口用的带三条面视图的载荷。"""
    one = view(merge_no, session_no)
    data = board()
    data["view"] = one
    return data


# ---------------------------------------------------------------------------
# 写入口：驳回 / 生效 / 并发保护
# ---------------------------------------------------------------------------
def request_change(merge_no: str, new_size: Any, actor: str = "system",
                   expected_size: Any = None, expected_revision: Any = None,
                   session_no: str | None = None) -> dict[str, Any]:
    """提交标称片长改参请求。

    合并进行中 → 一律驳回，锁行与片长主行原地不动。
    合并已收口 → 以 CAS 生效，并发冲突返回 conflict 而非互相覆盖。
    """
    merge_no = str(merge_no or "").strip()
    size = normalize_size(new_size)
    if not merge_no:
        return {"status": "失败", "result": "拒绝", "reason": NO_MERGE_REASON, "code": 404}
    if size is None:
        return {"status": "失败", "result": "拒绝", "reason": "标称片长须为正数", "code": 400}

    # 并发保护：入口处抓取共享版本号。两路并发基于同一旧版本时，
    # 只有一路能以 UPDATE ... WHERE revision=? 生效，另一路必然落空为冲突。
    entry_rev: int | None = int(expected_revision) if expected_revision is not None else None
    if entry_rev is None:
        try:
            with _ro_conn() as probe:
                row = probe.execute(
                    "SELECT revision FROM shard_partsize_lock WHERE merge_no=?", (merge_no,)
                ).fetchone()
            entry_rev = int(row["revision"]) if row else None
        except sqlite3.Error:
            entry_rev = None

    last_error: Exception | None = None
    for _attempt in range(6):
        conn = _write_conn()
        try:
            _begin(conn)
            lock = _sync_lock(conn, merge_no, actor)
            if lock is None:
                _rollback(conn)
                return {"status": "失败", "result": "拒绝", "reason": NO_MERGE_REASON, "code": 404}

            state = str(lock.get("state") or "")
            locked = _fmt_num(lock.get("locked_size"))
            session_no_eff = str(lock.get("session_no") or session_no or "")
            if state == MERGE_RUNNING:
                # 合并期：不落 pending，不改锁行，不改片长主行。影子尺寸不得冒充现行参数。
                conn.execute(
                    "UPDATE shard_partsize_lock SET requested_size=NULL, updated_at=? WHERE id=?",
                    (now_iso(), int(lock["id"])),
                )
                _event(conn, merge_no=merge_no, session_no=session_no_eff, action="change",
                       frm=locked, to=size, result="拒绝",
                       detail=REJECT_REASON + "；现行仍为" + size_label(locked), actor=actor)
                conn.execute("COMMIT")
                return {
                    "status": "失败",
                    "result": "拒绝",
                    "reason": REJECT_REASON,
                    "code": 409,
                    "merge_no": merge_no,
                    "session_no": session_no_eff,
                    "effective_size": locked,
                    "display": size_label(locked),
                    "requested_size": size,
                    "merge_in_progress": True,
                    "new_size_effective": False,
                }

            # 合并已收口：CAS 校验后再生效。
            applied = _fmt_num(lock.get("applied_size"))

            # 同会话若还有另一个合并仍在运行，改片长会撕开正在合并的字节流，必须拒绝。
            sibling = conn.execute(
                "SELECT merge_no FROM shard_partsize_lock WHERE session_no=? AND state=? AND merge_no<>? LIMIT 1",
                (session_no_eff, MERGE_RUNNING, merge_no),
            ).fetchone()
            if sibling is not None:
                _event(conn, merge_no=merge_no, session_no=session_no_eff, action="change",
                       frm=applied, to=size, result="拒绝",
                       detail="同会话合并仍在运行：" + str(sibling["merge_no"]), actor=actor)
                conn.execute("COMMIT")
                return {
                    "status": "失败",
                    "result": "拒绝",
                    "reason": "同一会话下另一合并仍在运行，拒绝修改标称片长",
                    "code": 409,
                    "merge_no": merge_no,
                    "session_no": session_no_eff,
                    "effective_size": applied,
                    "display": size_label(applied),
                    "merge_in_progress": True,
                    "new_size_effective": False,
                }

            if expected_size is not None and not _same(applied, expected_size):
                _event(conn, merge_no=merge_no, session_no=session_no_eff, action="change",
                       frm=applied, to=size, result="冲突",
                       detail=CONFLICT_REASON, actor=actor)
                conn.execute("COMMIT")
                return {"status": "失败", "result": "冲突", "reason": CONFLICT_REASON, "code": 409}

            target_rev = int(expected_revision) if expected_revision is not None else entry_rev
            if target_rev is not None and int(lock.get("revision") or 0) != target_rev:
                _event(conn, merge_no=merge_no, session_no=session_no_eff, action="change",
                       frm=applied, to=size, result="冲突",
                       detail=CONFLICT_REASON, actor=actor)
                conn.execute("COMMIT")
                return {"status": "失败", "result": "冲突", "reason": CONFLICT_REASON, "code": 409}

            new_rev = int(lock.get("revision") or 0) + 1
            ts = now_iso()
            changed = conn.execute(
                "UPDATE shard_partsize_lock SET applied_size=?, requested_size=NULL, revision=?, "
                "updated_at=? WHERE id=? AND revision=? AND state=?",
                (size, new_rev, ts, int(lock["id"]), int(lock.get("revision") or 0), MERGE_SETTLED),
            ).rowcount
            if changed != 1:
                _rollback(conn)
                return {"status": "失败", "result": "冲突", "reason": CONFLICT_REASON, "code": 409}

            session = _session_row(conn, session_no_eff)
            if session is not None:
                conn.execute(
                    "UPDATE shard_session SET part_size=?, part_size_rev=part_size_rev+1, "
                    "part_size_changed_at=?, updated_at=? WHERE id=?",
                    (size, ts, ts, int(session["id"])),
                )
            _event(conn, merge_no=merge_no, session_no=session_no_eff, action="change",
                   frm=applied, to=size, result="已生效",
                   detail="合并收口后片长生效 " + size_label(applied) + " -> " + size_label(size),
                   actor=actor)
            _audit_conn(conn, "shard_partsize_lock", int(lock["id"]), "change",
                        "片长改参 " + size_label(applied) + " -> " + size_label(size), actor)
            conn.execute("COMMIT")
            refreshed = _view_for_merge(merge_no, sync=False)
            out = {
                "status": "成功",
                "result": "已生效",
                "code": 200,
                "merge_no": merge_no,
                "session_no": session_no_eff,
                "previous_size": applied,
                "effective_size": size,
                "display": size_label(size),
                "revision": new_rev,
                "merge_in_progress": False,
                "new_size_effective": True,
            }
            if refreshed:
                out["view"] = refreshed
            return out
        except sqlite3.OperationalError as exc:  # busy / lock contention：退避重试
            last_error = exc
            _rollback(conn)
            continue
        except sqlite3.Error as exc:
            _rollback(conn)
            return {"status": "失败", "result": "异常", "reason": "片长写入异常：" + str(exc), "code": 500}
        finally:
            conn.close()
    return {
        "status": "失败",
        "result": "冲突",
        "reason": CONFLICT_REASON + "（写锁重试耗尽）",
        "code": 409,
        "detail": str(last_error) if last_error else "",
    }


def guard_session_write(session_no: str, new_size: Any, actor: str = "system",
                        merge_no: str | None = None) -> None:
    """拦截经“分片会话策略附页”直接提交的片长改参。

    合并进行中且新值与现行值不同 → 抛 ValueError（HTTP 400），锁行不动。
    同值提交放行（不改现行口径）。
    """
    target = normalize_size(new_size)
    if target is None:
        return
    key_merge = str(merge_no or "").strip()
    if key_merge:
        current = view(key_merge, session_no)
    else:
        current = view(None, session_no)
    if not current or not current.get("merge_in_progress"):
        return
    if not _same(target, current.get("effective_size")):
        raise ValueError(
            REJECT_REASON
            + "（"
            + str(current.get("merge_no") or "")
            + " 现行 "
            + size_label(current.get("effective_size"))
            + "）"
        )


def capture_on_merge(merge_no: str, actor: str = "system") -> dict[str, Any] | None:
    """合并启动/登记时捕获原始片长。"""
    merge_no = str(merge_no or "").strip()
    if not merge_no:
        return None
    conn = _write_conn()
    try:
        _begin(conn)
        lock = _sync_lock(conn, merge_no, actor)
        conn.execute("COMMIT")
        return lock
    except sqlite3.Error:
        _rollback(conn)
        return None
    finally:
        conn.close()


def settle_merge(merge_no: str, actor: str = "system") -> dict[str, Any] | None:
    """显式收口：合并跑完后调用，原子解除锁并允许新值生效。"""
    merge_no = str(merge_no or "").strip()
    if not merge_no:
        return None
    conn = _write_conn()
    try:
        _begin(conn)
        lock = _sync_lock(conn, merge_no, actor)
        conn.execute("COMMIT")
        return _view_for_merge(merge_no, sync=False)
    except sqlite3.Error:
        _rollback(conn)
        return None
    finally:
        conn.close()


def ensure_locks() -> None:
    """不停服升级：为既有的“进行中”合并补建锁，为已收口的锁做迁移。"""
    with _ro_conn() as conn:
        merges = [dict(r) for r in conn.execute("SELECT merge_no, status FROM merge_complete").fetchall()]
    for item in merges:
        merge_no = str(item.get("merge_no") or "")
        if not merge_no:
            continue
        capture_on_merge(merge_no, "boot")

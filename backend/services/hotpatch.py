# -*- coding: utf-8 -*-
"""不停服热修：合并校验逻辑的可替换缝。

* 合并校验实现可在运行期原子替换，期间不重启进程。
* 片长锁的判定完全不经过此缝，故热修不得改变锁的结论。
* 每次替换保留上一版，可回滚；每次替换单调递增版本号。
"""
from __future__ import annotations

import threading
from typing import Any

_lock = threading.RLock()
_state: dict[str, Any] = {
    "version": 0,
    "base": None,
    "current": None,
    "history": [],
    "swaps": 0,
}


def _core():
    from services import shard_core

    return shard_core


def _ensure_base() -> Any:
    if _state["base"] is None:
        _state["base"] = _core().verify_etag
    return _state["base"]


def _patched_v1(parts, expect=None):
    """热修第一批：独立重写的校验实现，语义与基线一致。"""
    core = _core()
    chain = core.assemble_chain(parts)
    if chain.get("status") != "成功":
        return chain
    wanted = (expect or "").strip().lower()
    got = str(chain.get("composite_etag"))
    if wanted and got != wanted:
        return {"status": "失败", "reason": "ETag链与期望不符：期望" + wanted + " 实得" + got}
    return chain


def _patched_v2(parts, expect=None):
    """热修第二批：加一层字节账实复核后再比摘要。"""
    core = _core()
    chain = core.assemble_chain(parts)
    if chain.get("status") != "成功":
        return chain
    blob = chain.get("merged")
    if isinstance(blob, (bytes, bytearray)):
        expect_bytes = sum(int(len(item.get("data") or b"")) for item in parts if "data" in item)
        if int(chain.get("merged_bytes") or 0) != expect_bytes:
            return {"status": "失败", "reason": "合并字节与分片实长不符"}
    wanted = (expect or "").strip().lower()
    got = str(chain.get("composite_etag"))
    if wanted and got != wanted:
        return {"status": "失败", "reason": "ETag链与期望不符：期望" + wanted + " 实得" + got}
    return chain


_PATCHES = {"v1": _patched_v1, "v2": _patched_v2}


def current_verify(parts, expect=None):
    """热修缝当前实现；基线未装时直接走基线。"""
    impl = _state.get("current")
    if impl is None:
        return _ensure_base()(parts, expect)
    return impl(parts, expect)


def install(impl: Any = None, variant: str = "v1") -> dict[str, Any]:
    """原子替换合并校验逻辑；缺省装载等价重写实现。"""
    with _lock:
        base = _ensure_base()
        if impl is None:
            impl = _PATCHES.get(variant) or _patched_v1
        _state["history"].append(_state["current"] if _state["current"] is not None else base)
        _state["current"] = impl
        _state["version"] += 1
        _state["swaps"] += 1
        return status()


def rollback() -> dict[str, Any]:
    """回滚到上一版热修。"""
    with _lock:
        base = _ensure_base()
        if _state["history"]:
            prev = _state["history"].pop()
            _state["current"] = None if prev is base else prev
        else:
            _state["current"] = None
        _state["version"] += 1
        return status()


def restore() -> dict[str, Any]:
    """恢复基线校验逻辑（用于测试收尾）。"""
    with _lock:
        _state["history"].clear()
        _state["current"] = None
        return status()


def status() -> dict[str, Any]:
    with _lock:
        base = _state["base"]
        current = _state["current"]
        return {
            "version": _state["version"],
            "swaps": _state["swaps"],
            "patched": current is not None and current is not base,
            "history": len(_state["history"]),
            "lock_independent": True,
            "note": "片长锁不依赖合并校验实现，热修不改变锁定结论。",
        }

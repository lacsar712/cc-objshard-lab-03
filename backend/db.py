# -*- coding: utf-8 -*-
from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS bucket_book(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  bucket_code TEXT NOT NULL,
  region_code TEXT NOT NULL,
  quota_gb REAL NOT NULL,
  storage_class TEXT NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS shard_session(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_no TEXT NOT NULL,
  bucket_code TEXT NOT NULL,
  object_key TEXT NOT NULL,
  part_size REAL NOT NULL,
  declared_parts REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS shard_part(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  part_no TEXT NOT NULL,
  session_no TEXT NOT NULL,
  byte_len REAL NOT NULL,
  body_md5 TEXT NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS etag_chain(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  chain_no TEXT NOT NULL,
  session_no TEXT NOT NULL,
  part_count REAL NOT NULL,
  composite_etag TEXT NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS merge_complete(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  merge_no TEXT NOT NULL,
  chain_no TEXT NOT NULL,
  object_etag TEXT NOT NULL,
  merged_bytes REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS lifecycle_policy(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  policy_no TEXT NOT NULL,
  bucket_code TEXT NOT NULL,
  abort_days REAL NOT NULL,
  expire_days REAL NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS outbound_sign(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  sign_no TEXT NOT NULL,
  merge_no TEXT NOT NULL,
  signer TEXT NOT NULL,
  ticket TEXT NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS shard_partsize_lock(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  merge_no TEXT NOT NULL UNIQUE,
  session_no TEXT NOT NULL,
  chain_no TEXT,
  state TEXT NOT NULL,
  locked_size REAL NOT NULL,
  captured_size REAL NOT NULL,
  applied_size REAL,
  requested_size REAL,
  merge_status TEXT,
  revision INTEGER NOT NULL DEFAULT 0,
  note TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS shard_partsize_event(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  merge_no TEXT,
  session_no TEXT,
  action TEXT NOT NULL,
  from_size REAL,
  to_size REAL,
  result TEXT NOT NULL,
  detail TEXT,
  actor TEXT,
  created_at TEXT
);

CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT UNIQUE NOT NULL,
  password TEXT NOT NULL,
  role TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  table_name TEXT,
  row_id INTEGER,
  action TEXT,
  detail TEXT,
  actor TEXT,
  created_at TEXT
);
"""


def data_dir() -> Path:
    return Path(os.environ.get("OBJSHARD_DATA") or "/data")


def db_path() -> Path:
    folder = data_dir()
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "objshard.sqlite3"


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def connect(timeout: float = 5.0) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path(), timeout=timeout)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    # WAL + NORMAL：并发写不阻塞读，提交无逐次 fsync，账实一致仍受事务保护。
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    except sqlite3.Error:
        pass
    return conn


def _ensure_columns(conn: sqlite3.Connection) -> None:
    """补齐既有库里的片长版本列，保证升级不停服。"""
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(shard_session)").fetchall()}
    if "part_size_rev" not in columns:
        conn.execute("ALTER TABLE shard_session ADD COLUMN part_size_rev INTEGER NOT NULL DEFAULT 0")
    if "part_size_changed_at" not in columns:
        conn.execute("ALTER TABLE shard_session ADD COLUMN part_size_changed_at TEXT")


def ensure_db() -> None:
    with connect() as conn:
        # 并发保护需要 WAL + IMMEDIATE 事务；WAL 同时把提交代价从 fsync 降到帧写。
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error:
            pass
        conn.executescript(SCHEMA)
        _ensure_columns(conn)
        conn.commit()


def audit(table: str, row_id: int, action: str, detail: str, actor: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO audit_log(table_name, row_id, action, detail, actor, created_at) VALUES (?,?,?,?,?,?)",
            (table, row_id, action, detail, actor, now_iso()),
        )
        conn.commit()

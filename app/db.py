"""SQLite 持久化：池容量/初始水量配置、流水账、更正单。

约定：
- ledger 按 id 递增即流水先后顺序（同一连接 + 全局锁，单调自增），
  其中只保存“已生效的账”；更正生效前以 pending 形态存在 corrections 表，
  不影响任何查询与核账，apply 通过原地更新 ledger 行生效。
- 流水有三种 kind：
  * backfill 普通补记（direction + amount_lo/hi 区间 + 可选实测）；
  * intake  船闸确定取水（单点 amount，lock_id）；
  * overflow 溢水补记（poured_total 倒入池口总量；overflow_lo/hi 为
    量桶测得的本笔溢水闭区间，可空；amount_* 留空，direction 约定 'in'）。
- 沿用仓库自带的旧 SQLite 库 data/demo.db：启动时检测旧表结构并原地
  重建迁移（保留全部历史行与更正单），无需手工搬库。
"""

from __future__ import annotations

import os
import sqlite3
import threading

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    capacity INTEGER NOT NULL,
    initial_level INTEGER NOT NULL,
    CHECK (capacity >= 0 AND initial_level >= 0 AND initial_level <= capacity)
);

CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('backfill', 'intake', 'overflow')),
    direction TEXT NOT NULL CHECK (direction IN ('in', 'out')),
    amount_lo INTEGER CHECK (amount_lo IS NULL OR amount_lo >= 0),
    amount_hi INTEGER CHECK (
        amount_hi IS NULL OR (amount_hi >= 0 AND amount_hi >= amount_lo)
    ),
    measured_after INTEGER CHECK (measured_after IS NULL OR measured_after >= 0),
    lock_id INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    poured_total INTEGER CHECK (poured_total IS NULL OR poured_total >= 0),
    overflow_lo INTEGER CHECK (overflow_lo IS NULL OR overflow_lo >= 0),
    overflow_hi INTEGER CHECK (
        overflow_hi IS NULL OR (overflow_hi >= 0 AND overflow_hi >= overflow_lo)
    ),
    CHECK (kind = 'intake' OR lock_id IS NULL),
    CHECK (kind IN ('backfill', 'overflow') OR measured_after IS NULL),
    CHECK (
        (kind = 'overflow' AND poured_total IS NOT NULL AND amount_lo IS NULL)
        OR (kind <> 'overflow' AND poured_total IS NULL)
    ),
    CHECK (overflow_lo IS NULL OR kind = 'overflow')
);

CREATE TABLE IF NOT EXISTS corrections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id INTEGER NOT NULL REFERENCES ledger(id),
    direction TEXT CHECK (direction IN ('in', 'out')),
    amount_lo INTEGER CHECK (amount_lo IS NULL OR amount_lo >= 0),
    amount_hi INTEGER CHECK (
        amount_hi IS NULL OR (amount_hi >= 0 AND amount_hi >= amount_lo)
    ),
    measured_after INTEGER CHECK (measured_after IS NULL OR measured_after >= 0),
    poured_total INTEGER CHECK (poured_total IS NULL OR poured_total >= 0),
    overflow_lo INTEGER CHECK (overflow_lo IS NULL OR overflow_lo >= 0),
    overflow_hi INTEGER CHECK (
        overflow_hi IS NULL OR (overflow_hi >= 0 AND overflow_hi >= overflow_lo)
    ),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'applied', 'cancelled')),
    conflict_json TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    applied_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_corrections_status ON corrections(status, id);
"""

# 旧版 ledger/corrections（无溢水列、amount 非空）→ 新版表的重建迁移。
_MIGRATION_SQL = """
BEGIN;
CREATE TABLE ledger_new (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('backfill', 'intake', 'overflow')),
    direction TEXT NOT NULL CHECK (direction IN ('in', 'out')),
    amount_lo INTEGER CHECK (amount_lo IS NULL OR amount_lo >= 0),
    amount_hi INTEGER CHECK (
        amount_hi IS NULL OR (amount_hi >= 0 AND amount_hi >= amount_lo)
    ),
    measured_after INTEGER CHECK (measured_after IS NULL OR measured_after >= 0),
    lock_id INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    poured_total INTEGER CHECK (poured_total IS NULL OR poured_total >= 0),
    overflow_lo INTEGER CHECK (overflow_lo IS NULL OR overflow_lo >= 0),
    overflow_hi INTEGER CHECK (
        overflow_hi IS NULL OR (overflow_hi >= 0 AND overflow_hi >= overflow_lo)
    ),
    CHECK (kind = 'intake' OR lock_id IS NULL),
    CHECK (kind IN ('backfill', 'overflow') OR measured_after IS NULL),
    CHECK (
        (kind = 'overflow' AND poured_total IS NOT NULL AND amount_lo IS NULL)
        OR (kind <> 'overflow' AND poured_total IS NULL)
    ),
    CHECK (overflow_lo IS NULL OR kind = 'overflow')
);
INSERT INTO ledger_new
    (id, kind, direction, amount_lo, amount_hi, measured_after, lock_id,
     created_at, poured_total, overflow_lo, overflow_hi)
SELECT id, kind, direction, amount_lo, amount_hi, measured_after, lock_id,
       created_at, NULL, NULL, NULL
FROM ledger;
DROP TABLE ledger;
ALTER TABLE ledger_new RENAME TO ledger;

CREATE TABLE corrections_new (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id INTEGER NOT NULL REFERENCES ledger(id),
    direction TEXT CHECK (direction IN ('in', 'out')),
    amount_lo INTEGER CHECK (amount_lo IS NULL OR amount_lo >= 0),
    amount_hi INTEGER CHECK (
        amount_hi IS NULL OR (amount_hi >= 0 AND amount_hi >= amount_lo)
    ),
    measured_after INTEGER CHECK (measured_after IS NULL OR measured_after >= 0),
    poured_total INTEGER CHECK (poured_total IS NULL OR poured_total >= 0),
    overflow_lo INTEGER CHECK (overflow_lo IS NULL OR overflow_lo >= 0),
    overflow_hi INTEGER CHECK (
        overflow_hi IS NULL OR (overflow_hi >= 0 AND overflow_hi >= overflow_lo)
    ),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'applied', 'cancelled')),
    conflict_json TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    applied_at TEXT
);
INSERT INTO corrections_new
    (id, entry_id, direction, amount_lo, amount_hi, measured_after,
     status, conflict_json, created_at, applied_at,
     poured_total, overflow_lo, overflow_hi)
SELECT id, entry_id, direction, amount_lo, amount_hi, measured_after,
       status, conflict_json, created_at, applied_at, NULL, NULL, NULL
FROM corrections;
DROP TABLE corrections;
ALTER TABLE corrections_new RENAME TO corrections;
CREATE INDEX idx_corrections_status ON corrections(status, id);
COMMIT;
"""


class Database:
    def __init__(self, path: str):
        self.path = path
        # check_same_thread=False：访问由 self.lock 串行化
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA foreign_keys=ON;")
        self.lock = threading.RLock()
        with self.lock:
            self._migrate_if_needed()
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    def close(self) -> None:
        with self.lock:
            self.conn.close()

    def _table_sql(self, name: str) -> str | None:
        row = self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone()
        return row["sql"] if row else None

    def _migrate_if_needed(self) -> None:
        """旧库缺少溢水列时，按重建表方式迁移并保留全部数据。"""
        ledger_sql = self._table_sql("ledger")
        if ledger_sql is None or "poured_total" in ledger_sql:
            return
        # 重建被外键引用的表时关闭外键检查（PRAGMA 不能在事务内切换，
        # 此时连接上没有未提交事务）。
        self.conn.execute("PRAGMA foreign_keys=OFF;")
        try:
            self.conn.executescript(_MIGRATION_SQL)
        finally:
            self.conn.execute("PRAGMA foreign_keys=ON;")
        self.conn.commit()

    # ---------- meta ----------
    def get_meta(self) -> dict:
        with self.lock:
            row = self.conn.execute(
                "SELECT capacity, initial_level FROM meta WHERE id = 1"
            ).fetchone()
            return {"capacity": row["capacity"], "initial_level": row["initial_level"]}

    def ensure_meta(self, capacity: int, initial_level: int) -> None:
        with self.lock:
            self.conn.execute(
                "INSERT OR IGNORE INTO meta(id, capacity, initial_level) "
                "VALUES (1, ?, ?)",
                (capacity, initial_level),
            )
            self.conn.commit()

    def reset(self, capacity: int, initial_level: int) -> None:
        """演示用清空重开（POST /admin/reset）。"""
        with self.lock:
            self.conn.execute("DELETE FROM corrections")
            self.conn.execute("DELETE FROM ledger")
            # 重置自增序列，保证演示重置后流水 id 从 1 开始
            self.conn.execute(
                "DELETE FROM sqlite_sequence WHERE name IN "
                "('ledger', 'corrections')"
            )
            self.conn.execute(
                "INSERT INTO meta(id, capacity, initial_level) VALUES (1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET capacity=excluded.capacity, "
                "initial_level=excluded.initial_level",
                (capacity, initial_level),
            )
            self.conn.commit()

    # ---------- ledger ----------
    def add_entry(
        self,
        kind: str,
        direction: str,
        amount_lo: int | None,
        amount_hi: int | None,
        measured_after: int | None,
        lock_id: int | None = None,
        poured_total: int | None = None,
        overflow_lo: int | None = None,
        overflow_hi: int | None = None,
    ) -> int:
        with self.lock:
            cur = self.conn.execute(
                "INSERT INTO ledger(kind, direction, amount_lo, amount_hi, "
                "measured_after, lock_id, poured_total, overflow_lo, "
                "overflow_hi) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (kind, direction, amount_lo, amount_hi, measured_after, lock_id,
                 poured_total, overflow_lo, overflow_hi),
            )
            self.conn.commit()
            return int(cur.lastrowid)

    def list_entries(self) -> list[sqlite3.Row]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM ledger ORDER BY id ASC"
            ).fetchall()
            return list(rows)

    def get_entry(self, entry_id: int) -> sqlite3.Row | None:
        with self.lock:
            return self.conn.execute(
                "SELECT * FROM ledger WHERE id = ?", (entry_id,)
            ).fetchone()

    def next_entry_id(self) -> int:
        with self.lock:
            row = self.conn.execute(
                "SELECT COALESCE(MAX(id), 0) + 1 AS next_id FROM ledger"
            ).fetchone()
            return int(row["next_id"])

    def apply_correction(
        self,
        entry_id: int,
        direction: str | None,
        amount_lo: int | None,
        amount_hi: int | None,
        measured_after: int | None,
        correction_id: int,
        poured_total: int | None = None,
        overflow_lo: int | None = None,
        overflow_hi: int | None = None,
    ) -> None:
        with self.lock:
            self.conn.execute(
                "UPDATE ledger SET direction=?, amount_lo=?, amount_hi=?, "
                "measured_after=?, poured_total=?, overflow_lo=?, "
                "overflow_hi=? WHERE id=?",
                (direction, amount_lo, amount_hi, measured_after,
                 poured_total, overflow_lo, overflow_hi, entry_id),
            )
            self.conn.execute(
                "UPDATE corrections SET status='applied', "
                "applied_at=datetime('now'), conflict_json=NULL WHERE id=?",
                (correction_id,),
            )
            self.conn.commit()

    # ---------- corrections ----------
    def add_correction(
        self,
        entry_id: int,
        direction: str | None,
        amount_lo: int | None,
        amount_hi: int | None,
        measured_after: int | None,
        conflict_json: str | None,
        poured_total: int | None = None,
        overflow_lo: int | None = None,
        overflow_hi: int | None = None,
    ) -> int:
        with self.lock:
            cur = self.conn.execute(
                "INSERT INTO corrections(entry_id, direction, amount_lo, "
                "amount_hi, measured_after, conflict_json, poured_total, "
                "overflow_lo, overflow_hi) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (entry_id, direction, amount_lo, amount_hi, measured_after,
                 conflict_json, poured_total, overflow_lo, overflow_hi),
            )
            self.conn.commit()
            return int(cur.lastrowid)

    def get_correction(self, correction_id: int) -> sqlite3.Row | None:
        with self.lock:
            return self.conn.execute(
                "SELECT * FROM corrections WHERE id = ?", (correction_id,)
            ).fetchone()

    def list_corrections(self, status: str | None = None) -> list[sqlite3.Row]:
        with self.lock:
            if status:
                rows = self.conn.execute(
                    "SELECT * FROM corrections WHERE status=? ORDER BY id ASC",
                    (status,),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT * FROM corrections ORDER BY id ASC"
                ).fetchall()
            return list(rows)

    def cancel_correction(self, correction_id: int) -> None:
        with self.lock:
            self.conn.execute(
                "UPDATE corrections SET status='cancelled' WHERE id=? "
                "AND status='pending'",
                (correction_id,),
            )
            self.conn.commit()


def db_path_from_env() -> str:
    return os.getenv("DB_PATH", "/data/waterhall.db")

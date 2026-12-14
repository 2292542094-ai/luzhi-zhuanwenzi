"""字幕库：转写过的录屏全部入库，可按中文任意片段搜索。

设计取舍：
- 用 SQLite 单文件，不依赖外部服务，随包带走即可。
- 中文用 LIKE '%关键词%' 做子串匹配（而不是 FTS5）。原因：FTS5 默认分词器
  不切中文词、trigram 分词器又不支持两个字的关键词；LIKE 虽然要扫表，但
  十万句量级只需几十毫秒，行为也和"搜到就是有"一致。
"""
from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

DB_PATH = Path(os.environ.get("ASR_LIB", str(Path(__file__).parent / "data" / "library.db")))


def _conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute(
        """CREATE TABLE IF NOT EXISTS docs(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT '',
            duration REAL NOT NULL DEFAULT 0,
            cue_count INTEGER NOT NULL DEFAULT 0,
            created REAL NOT NULL
        )"""
    )
    c.execute(
        """CREATE TABLE IF NOT EXISTS cues(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            doc_id INTEGER NOT NULL,
            start REAL NOT NULL,
            end REAL NOT NULL,
            text TEXT NOT NULL
        )"""
    )
    c.execute("CREATE INDEX IF NOT EXISTS idx_cues_doc ON cues(doc_id, start)")
    return c


def has_source(source: str) -> bool:
    if not source:
        return False
    with _conn() as c:
        row = c.execute("SELECT id FROM docs WHERE source = ?", (source,)).fetchone()
    return row is not None


def add_doc(title: str, source: str, duration: float, cues: list[dict]) -> int:
    """入库一份文字稿；同一个 source 再入会先删旧的（重跑不重复）。"""
    rows = [(float(c["start"]), float(c["end"]), (c["text"] or "").strip()) for c in cues]
    rows = [r for r in rows if r[2]]
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        if source:
            old = c.execute("SELECT id FROM docs WHERE source = ?", (source,)).fetchall()
            for r in old:
                c.execute("DELETE FROM cues WHERE doc_id = ?", (r["id"],))
                c.execute("DELETE FROM docs WHERE id = ?", (r["id"],))
        cur = c.execute(
            "INSERT INTO docs(title, source, duration, cue_count, created) VALUES (?,?,?,?,?)",
            (title, source, duration, len(rows), time.time()),
        )
        doc_id = int(cur.lastrowid)
        c.executemany(
            "INSERT INTO cues(doc_id, start, end, text) VALUES (?,?,?,?)",
            [(doc_id, a, b, t) for a, b, t in rows],
        )
    return doc_id


def docs() -> list[dict]:
    with _conn() as c:
        rows = c.execute(
            "SELECT id, title, source, duration, cue_count, created FROM docs ORDER BY created DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def doc(doc_id: int) -> dict | None:
    with _conn() as c:
        row = c.execute(
            "SELECT id, title, source, duration, cue_count, created FROM docs WHERE id = ?", (doc_id,)
        ).fetchone()
    return dict(row) if row else None


def doc_cues(doc_id: int) -> list[dict]:
    with _conn() as c:
        rows = c.execute(
            "SELECT start, end, text FROM cues WHERE doc_id = ? ORDER BY start", (doc_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def delete_doc(doc_id: int) -> None:
    with _conn() as c:
        c.execute("DELETE FROM cues WHERE doc_id = ?", (doc_id,))
        c.execute("DELETE FROM docs WHERE id = ?", (doc_id,))


def search(q: str, limit: int = 100) -> list[dict]:
    """返回命中句 + 它前后各一句（前后文用同一份时间轴查）。"""
    q = (q or "").strip()
    if not q:
        return []
    like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    with _conn() as c:
        hits = c.execute(
            """SELECT cu.id, cu.doc_id, cu.start, cu.text, d.title, d.source
               FROM cues cu JOIN docs d ON d.id = cu.doc_id
               WHERE cu.text LIKE ? ESCAPE '\\'
               ORDER BY d.created DESC, cu.start
               LIMIT ?""",
            (like, limit),
        ).fetchall()
        out = []
        for h in hits:
            prev = c.execute(
                "SELECT text FROM cues WHERE doc_id=? AND start<? ORDER BY start DESC LIMIT 1",
                (h["doc_id"], h["start"]),
            ).fetchone()
            nxt = c.execute(
                "SELECT text FROM cues WHERE doc_id=? AND start>? ORDER BY start ASC LIMIT 1",
                (h["doc_id"], h["start"]),
            ).fetchone()
            out.append(
                {
                    "doc_id": h["doc_id"],
                    "title": h["title"],
                    "source": h["source"],
                    "start": h["start"],
                    "text": h["text"],
                    "before": prev["text"] if prev else "",
                    "after": nxt["text"] if nxt else "",
                }
            )
    return out


def stats() -> dict:
    with _conn() as c:
        d = c.execute("SELECT COUNT(*) n, COALESCE(SUM(duration),0) sec FROM docs").fetchone()
        u = c.execute("SELECT COUNT(*) n FROM cues").fetchone()
    return {"docs": d["n"], "cues": u["n"], "seconds": d["sec"]}

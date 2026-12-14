"""任务/结果落盘。一个任务 = 一个 json 文件 + 一个媒体文件。"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path

DATA = Path(os.environ.get("ASR_DATA", str(Path(__file__).parent / "data")))
JOBS = DATA / "jobs"
CLIPS = DATA / "clips"
TMP = DATA / "tmp"

for _d in (JOBS, CLIPS, TMP):
    _d.mkdir(parents=True, exist_ok=True)

# 读-改-写要在同一把锁里：后台识别线程的进度回调和「停止」接口可能同时写同一个任务，
# 不然迟到的进度会把已取消的任务改回「识别中」。
_LOCK = threading.Lock()


def new_id() -> str:
    return uuid.uuid4().hex[:12]


def job_dir(job_id: str) -> Path:
    p = JOBS / job_id
    p.mkdir(parents=True, exist_ok=True)
    return p


def save(job: dict) -> dict:
    job["updated"] = time.time()
    d = job_dir(job["id"])
    tmp = d / "job.json.tmp"
    tmp.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
    for delay in (.02, .05, .1, .2, None):
        try:
            os.replace(tmp, d / "job.json")
            break
        except PermissionError:
            if delay is None:
                raise
            time.sleep(delay)
    return job


def load(job_id: str) -> dict | None:
    p = JOBS / job_id / "job.json"
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        import logging
        logging.getLogger("uvicorn.error").warning("任务记录不可读 %s (%s)", p.parent.name, type(exc).__name__)
        return None


def create(**fields) -> dict:
    job = {
        "id": new_id(),
        "status": "new",
        "progress": 0.0,
        "message": "",
        "title": "",
        "source": "",
        "kind": "url",
        "duration": 0.0,
        "cues": [],
        "created": time.time(),
        "updated": time.time(),
    }
    job.update(fields)
    return save(job)


def update(job_id: str, **fields) -> dict | None:
    with _LOCK:
        job = load(job_id)
        if not job:
            return None
        job.update(fields)
        return save(job)


def update_if(job_id: str, cond, **fields) -> dict | None:
    """条件写：读、判、写在同一把锁里。cond(job) 返回假就整次丢掉（返回 None）。"""
    with _LOCK:
        job = load(job_id)
        if not job or not cond(job):
            return None
        job.update(fields)
        return save(job)


def list_jobs(limit: int | None = 30) -> list[dict]:
    out = []
    for p in JOBS.iterdir():
        if not p.is_dir():
            continue
        j = load(p.name)
        if j:
            out.append(j)
    out.sort(key=lambda j: j.get("created", 0), reverse=True)
    return out[:limit]


def recycle(path: Path) -> None:
    target = DATA / "_回收站" / time.strftime("%Y-%m-%d")
    target.mkdir(parents=True, exist_ok=True)
    path.rename(target / (new_id() + "-" + path.name))


def delete(job_id: str) -> None:
    d = JOBS / job_id
    if d.exists():
        recycle(d)


def purge_older_than(days: float = 7.0) -> int:
    """删掉过期任务目录和孤立切片。返回删除的任务数。"""
    cutoff = time.time() - days * 86400
    n = 0
    for p in JOBS.iterdir():
        if not p.is_dir():
            continue
        j = load(p.name)
        if j and j.get("status") in {"done", "failed", "cancelled"} and j.get("updated", 0) < cutoff:
            recycle(p)
            n += 1
    for p in CLIPS.iterdir():
        try:
            if p.is_file() and p.stat().st_mtime < cutoff:
                recycle(p)
        except OSError:
            pass
    return n

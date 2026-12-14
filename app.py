"""录屏转文字 —— 贴个链接，出文字稿，点一句切片段，一键导出 Word。"""
from __future__ import annotations

import hashlib
import hmac
import io
import itertools
import os
import math
import logging
import queue
import re
import threading
import time
from pathlib import Path

from fastapi import (Depends, FastAPI, HTTPException, Request, UploadFile,
                     Form)
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               Response, StreamingResponse)

import docx_out
import downloader
import engine as engines
import library
import media
import netdisk
import store

HERE = Path(__file__).parent
STATIC = HERE / "static"
PASSWORD = os.environ.get("ASR_PASSWORD", "").strip()
SECRET = os.environ.get("ASR_SECRET", "asr-local-secret")
KEEP_DAYS = float(os.environ.get("ASR_KEEP_DAYS", "7"))
MAX_CLIP_SECONDS = float(os.environ.get("ASR_MAX_CLIP", "300"))

app = FastAPI(title="录屏转文字")

# ---------------------------------------------------------------- 登录态

def make_token() -> str:
    ts = str(int(time.time()))
    sig = hmac.new(SECRET.encode(), f"asr|{ts}".encode(), hashlib.sha256).hexdigest()[:32]
    return f"{ts}.{sig}"


def token_ok(tok: str) -> bool:
    try:
        ts, sig = (tok or "").split(".", 1)
        int(ts)
    except ValueError:
        return False
    want = hmac.new(SECRET.encode(), f"asr|{ts}".encode(), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(sig, want):
        return False
    return time.time() - int(ts) < 30 * 86400


def require_auth(request: Request):
    if not PASSWORD:
        return
    if not token_ok(request.cookies.get("asr_auth") or ""):
        raise HTTPException(status_code=401, detail="需要密码")


@app.post("/api/login")
async def api_login(payload: dict, response: Response):
    if not PASSWORD:
        response.set_cookie("asr_auth", make_token(), max_age=30 * 86400,
                            httponly=True, samesite="lax", path="/")
        return {"ok": True}
    if not hmac.compare_digest(str(payload.get("password") or ""), PASSWORD):
        raise HTTPException(status_code=403, detail="密码不对")
    response.set_cookie("asr_auth", make_token(), max_age=30 * 86400,
                        httponly=True, samesite="lax", path="/")
    return {"ok": True}


@app.get("/api/me")
async def api_me(request: Request):
    return {"ok": token_ok(request.cookies.get("asr_auth") or "") or not PASSWORD}


# ---------------------------------------------------------------- 网盘登录态

@app.get("/api/netdisk", dependencies=[Depends(require_auth)])
async def api_netdisk_get():
    creds = netdisk.load_creds()
    return {
        "ok": True,
        "items": [{"kind": k, "name": netdisk.SERVICE_NAMES[k],
                   "state": netdisk.mask(creds.get(k, "")),
                   "set": bool(creds.get(k))}
                  for k in ("quark", "baidu")],
    }


@app.post("/api/netdisk", dependencies=[Depends(require_auth)])
async def api_netdisk_set(payload: dict):
    netdisk.save_creds({k: payload.get(k) for k in ("quark", "baidu")
                        if k in payload})
    creds = netdisk.load_creds()
    return {"ok": True,
            "items": [{"kind": k, "name": netdisk.SERVICE_NAMES[k],
                       "state": netdisk.mask(creds.get(k, "")),
                       "set": bool(creds.get(k))}
                      for k in ("quark", "baidu")]}


@app.post("/api/netdisk/test", dependencies=[Depends(require_auth)])
async def api_netdisk_test(payload: dict):
    kind = str(payload.get("kind") or "")
    if kind not in netdisk.SERVICE_NAMES:
        raise HTTPException(status_code=400, detail="不认识的网盘")
    cookie = netdisk.load_creds().get(kind, "")
    if not cookie:
        raise HTTPException(status_code=400, detail="还没贴登录态")
    return netdisk.check(kind, cookie)


# ---------------------------------------------------------------- 后台队列

Q: queue.PriorityQueue = queue.PriorityQueue()
# 排队优先级：识别比下载先跑。不然一次贴 8 个 P，会先把 8 个视频全下完才轮到第 1 个出稿
PRIO = {"transcribe": 1, "download": 2, "batch": 2}
_seq = itertools.count()
# 队列里还等着跑的任务（已取消的不算），页面/健康检查报「排队中」用这个，别把停掉的也算进去
WAITING = set()
_wait_lock = threading.RLock()
STOP = {}
_active = {}
_log = logging.getLogger("uvicorn.error")


class Stopped(downloader.Cancelled):
    """本轮停止，不能影响下一轮。"""


def stop_event(jid):
    with _wait_lock:
        return STOP.setdefault(jid, threading.Event())


def check_stop(jid):
    if stop_event(jid).is_set():
        raise Stopped(jid)


def enqueue(kind, jid, **kw):
    # 每个队列项独占停止事件。重开只替换登记，不复用旧事件。
    with _wait_lock:
        if kind == "transcribe" and "run" not in kw:
            job = store.load(jid)
            if job and job["status"] in {"done", "failed", "ready", "cancelled"}:
                _schedule(job, kw)
            return
        run = kw.get("run")
        key = (jid, run)
        if key in WAITING:
            return
        event = STOP[jid] = threading.Event()
        WAITING.add(key)
        Q.put((PRIO[kind], next(_seq), dict(kind=kind, jid=jid, event=event, **kw)))


def _throttle(min_gap: float = 0.8):
    state = {"t": 0.0}

    def inner(cb):
        def wrapped(*a, **kw):
            now = time.time()
            if now - state["t"] < min_gap:
                return
            state["t"] = now
            cb(*a, **kw)
        return wrapped
    return inner


def _mark_cancelled(jid: str, message: str = "已停止（这段没转完，重新转即可）") -> None:
    """已经在别处标成 cancelled 就别覆盖，避免「正在停止…」这种中间态留在页面上。"""
    store.update_if(jid, lambda job: job.get("status") != "cancelled",
                    status="cancelled", message=message, progress=0.0)


def _was_cancelled(jid: str) -> bool:
    """用户点过停止（含后台线程还没来得及收尾的情况）。"""
    return stop_event(jid).is_set() or (store.load(jid) or {}).get("status") == "cancelled"


def _write_live(jid: str, **fields) -> bool:
    """不带轮次的写入：任务一旦被停止，迟到的进度回调就整次丢弃，不许再改状态和提示。"""
    event = stop_event(jid)
    def ok(job: dict) -> bool:
        return job.get("status") != "cancelled" and not event.is_set()
    return store.update_if(jid, ok, **fields) is not None


def _write_progress(jid, run, **fields):
    return store.update_if(jid, lambda j: j.get("run") == run and
                           j["status"] == "transcribing", **fields) is not None


def _execute(task):
    jid, event = task["jid"], task["event"]
    run = task.get("run")
    with _wait_lock:
        WAITING.discard((jid, run))
        if event.is_set():
            if STOP.get(jid) is event:
                STOP.pop(jid, None)
            return
        _active.update(jid=jid, event=event)
    try:
        if task["kind"] == "download":
            do_download(jid, task["url"])
        else:
            do_transcribe(jid, task.get("start"), task.get("end"),
                          task.get("language", "zh"), run, event)
    except Stopped:
        pass  # 取消接口已按轮次落盘
    except Exception as exc:
        store.update_if(jid, lambda j: j.get("run") == run and
                        j["status"] not in ("done", "cancelled"),
                        status="failed", message=f"{type(exc).__name__}: {exc}"[:500])
    finally:
        with _wait_lock:
            _active.clear()
            if STOP.get(jid) is event:
                STOP.pop(jid, None)


def worker_loop():
    while True:
        try:
            _, _, task = Q.get()
            _execute(task)
        except Exception as exc:
            _log.error("任务处理失败，保留上一次记录 (%s)", type(exc).__name__)
        finally:
            Q.task_done()


_worker = threading.Thread(target=worker_loop, daemon=True)
_worker.start()


def _has_media(job):
    name = job.get("media")
    return bool(name and Path(name).name == name and
                (store.job_dir(job["id"]) / name).is_file())


def _recover_stuck():
    for job in store.list_jobs(limit=None):
        if job["status"] not in ("queued", "working", "downloading", "transcribing"):
            continue
        jid = job["id"]
        try:
            req = job.get("request")
            if req and _has_media(job):
                _schedule(job, req)
            elif (job["kind"] == "url" and not req and not job.get("media")
                  and job["status"] in ("queued", "downloading")
                  and downloader.detect(job.get("source")) != "bad"):
                enqueue("download", jid, url=job["source"])
            else:
                store.update(jid, status="failed", progress=0,
                             message="上次任务中断，旧稿已保留。请确认识别区间或重新提供文件")
        except Exception as exc:
            _log.error("无法恢复任务 %s (%s)", jid, type(exc).__name__)


def do_download(jid: str, url: str) -> None:
    if (store.load(jid) or {}).get("status") == "cancelled":   # 排队时就被停了，别再下
        return
    if not _write_live(jid, status="downloading", progress=0.0, message="开始下载"):
        return                                     # 这会儿已经被停了，别再往下走
    last = _throttle()
    d = store.job_dir(jid)
    job = store.load(jid) or {}

    def prog(got: int, total: int | None):
        def apply():
            check_stop(jid)                    # 下载也能停
            if total:
                pct = min(0.99, got / total)
                _write_live(jid, progress=pct,
                            message=f"下载中 {got / 1048576:.0f}MB / {total / 1048576:.0f}MB")
            else:
                _write_live(jid, message=f"下载中 {got / 1048576:.0f}MB")
        last(apply)()

    started = time.monotonic()
    path, title = downloader.download(url, d, prog,
                                      audio_only=(job.get("mode") == "audio"))
    check_stop(jid)
    play, info = prepare_play(jid, path, d)
    if _was_cancelled(jid):                # 下载完才发现用户早点了停止：别复活成「可以转写」
        _mark_cancelled(jid, "已停止")
        return
    auto = job.get("batch_language")
    saved = _write_live(
        jid,
        download_seconds=round(time.monotonic()-started, 3),
        status="queued" if auto else "ready",
        progress=1.0,
        message="排队等识别" if auto else "下载完成，可以转写",
        request=dict(start=0, end=0, language=auto) if auto else None,
        title=(title or path.stem)[:120],
        media=path.name,
        play=play,
        duration=info["duration"],
        has_video=info["has_video"],
    )
    if saved and auto:
        with _wait_lock:
            current = store.load(jid)
            if current and current["status"] == "queued":
                _schedule(current, current["request"])


AUDIO_OK = (".mp3", ".m4a", ".aac", ".ogg", ".wav")

# 浏览器/手机能直接播的音视频后缀；不认识的才转码，别浪费 CPU
VIDEO_OK = ("h264", "avc1")


def prepare_play(jid: str, path: Path, d: Path) -> tuple[str, dict]:
    """决定前端用哪个文件播放，返回 (play 文件名, probe 信息)。

    - 有画面但编码不是 h264 且不太长 → 转 preview.mp4（手机都能播）
    - 纯音频且后缀手机放不了（flac 之类）且不太长 → 转 preview.m4a
    - 其余直接放原文件
    """
    info = media.probe(path)
    play = path.name
    if info["has_video"]:
        if info["vcodec"] not in VIDEO_OK and info["duration"] <= 900:
            _write_live(jid, message="转成手机能播的格式…", progress=0.99)
            out = d / "preview.mp4"
            try:
                media.to_h264(path, out)
                play = out.name
            except Exception:                        # noqa: BLE001
                play = path.name
    elif path.suffix.lower() not in AUDIO_OK and info["duration"] <= 1800:
        _write_live(jid, message="转成手机能播的音频…", progress=0.99)
        out = d / "preview.m4a"
        try:
            media.to_m4a(path, out)
            play = out.name
        except Exception:                            # noqa: BLE001
            play = path.name
    return play, info


def shift_cues(cues: list[dict], offset: float) -> list[dict]:
    """识别的是片段音频（从 0 开始），时间戳要挪回整片的真实位置。"""
    out = []
    for c in cues:
        out.append({"start": round(float(c["start"]) + offset, 2),
                    "end": round(float(c["end"]) + offset, 2),
                    "text": c["text"]})
    return out


def do_transcribe(jid, start, end, language, run=None, event=None):
    job = store.load(jid)
    if not job:
        return
    event = event or stop_event(jid)
    def check():
        if event.is_set():
            raise Stopped(jid)

    check()
    src = store.job_dir(jid) / job["media"]
    start = float(start or 0)
    end = float(end or job.get("duration") or 0)
    if end and end <= start:
        raise ValueError("结束时间必须晚于开始时间")
    started = time.monotonic()
    timings = {"queue": round(max(0, time.time()-job.get("queued_at", time.time())), 3)}
    if not store.update_if(jid, lambda j: j.get("run") == run and
                           j["status"] in ("queued", "ready"),
                           status="transcribing", progress=0., message="抽取音频"):
        return
    wav = src.parent / "audio.wav"
    stats = {}
    try:
        media.extract_wav(src, wav, start or None, end or None, should_stop=event.is_set)
        check()
        duration = media.probe(wav)["duration"] or (end - start)
        end = min(end, start+duration) if end else start+duration
        eng = engines.get_engine()
        timings["extract"] = round(time.monotonic()-started, 3)
        timings["audio_seconds"] = round(duration, 3)
        _write_progress(jid, run, message="准备识别", timings=timings)
        if isinstance(eng, engines.LocalWhisper):
            load_start = time.monotonic()
            eng._load()
            timings["load"] = round(time.monotonic()-load_start, 3)
        throttle = _throttle()

        def progress(p):
            check()
            attempt = len(getattr(eng, "last_attempts", [])) + 1
            throttle(lambda: _write_progress(
                jid, run, progress=round(p, 3),
                message=f"第 {attempt} 遍识别 {p:.0%}（约 {duration/60:.1f} 分钟音频）"))()

        # 唯一工作线程直接持有模型，取消接口只置位。旧轮退出后才能复用设备。
        t = time.monotonic()
        options = {}
        if isinstance(eng, engines.LocalWhisper):
            def begin_attempt():
                check()
                n = len(eng.last_attempts) + 1
                _write_progress(jid, run, timings=timings, progress=0.,
                                message=f"第 {n} 遍识别" + ("（换参数重试）" if n > 1 else ""))
            options["before_attempt"] = begin_attempt
            options["retry_sparse"] = (job.get("request") or {}).get("retry_sparse", False)
        cues = eng.transcribe(wav, language, on_progress=progress, duration=duration, **options)
        check()
        timings.update(recognize=round(time.monotonic()-t, 3),
                       attempts=getattr(eng, "last_attempts", []),
                       device=getattr(eng, "device", None), model=getattr(eng, "model_size", None))
        t = time.monotonic()
        if engines.pending(cues or []) and hasattr(eng, "repair"):
            def repairing(i, total, cue):
                check()
                _write_progress(jid, run, timings=timings, message=f"局部补听 {i}/{total}")
            cues = eng.repair(cues, wav, language, on_progress=repairing)
            stats = getattr(eng, "last_repair", {}) or {}
        timings["repair"] = round(time.monotonic()-t, 3)
        check()
    finally:
        try:
            wav.unlink(missing_ok=True)
        except OSError:
            _log.warning("临时音频清理失败 %s", jid)
    cues = shift_cues(cues or [], start)
    if not cues:
        store.update_if(jid, lambda j: j.get("run") == run and j["status"] == "transcribing",
                        status="failed", progress=0, timings=timings,
                        message="未识别到文字，请检查音频或语言" + ("。已保留上次稿件" if job.get("cues") else ""))
        return
    msg = f"识别完成，共 {len(cues)} 句"
    attempts = timings.get("attempts", [])
    if attempts and max(x["coverage"] for x in attempts) < .55 and not options.get("retry_sparse"):
        msg += "（字幕覆盖较低，如有漏句可勾选低覆盖重试）"
    if stats.get("failed"):
        msg += f"（补听失败 {stats['failed']} 段，已保留原句）"
    done = store.update_if(jid, lambda j: j.get("run") == run and j["status"] == "transcribing",
                           status="done", progress=1., message=msg, cues=cues,
                           timings=timings, repair=stats, indexed=False,
                           transcribed_range=[round(start, 2), round(end, 2)])
    if not done:
        return
    t = time.monotonic()
    indexed = False
    try:
        library.add_doc(job.get("title") or job.get("source") or jid,
                        job.get("source") or jid, float(job.get("duration") or 0), cues)
        indexed = True
    except Exception as exc:
        _log.error("字幕索引失败 %s (%s)", jid, type(exc).__name__)
        msg += "（搜索入库失败，文字稿已保存）"
    timings["index"] = round(time.monotonic()-t, 3)
    store.update_if(jid, lambda j: j.get("run") == run and j["status"] == "done",
                    indexed=indexed, timings=timings, message=msg)


# ---------------------------------------------------------------- 任务接口

@app.post("/api/jobs/batch", dependencies=[Depends(require_auth)])
async def api_job_batch(payload: dict):
    """一次贴一堆链接：逐个下载 + 转写 + 入库，不用守着。"""
    raw = payload.get("urls")
    if not isinstance(raw, (str, list)) or len(raw) > (410000 if isinstance(raw, str) else 50):
        raise HTTPException(400, "一次最多 50 条，请检查链接长度")
    if isinstance(raw, str):
        lines = raw.splitlines()
    else:
        lines = [str(x) for x in (raw or [])]
    urls = []
    for ln in lines:
        u = ln.strip()
        if u and downloader.detect(u) == "bad":
            raise HTTPException(400, "链接无效或过长")
        if len(urls) >= 50 and u and u not in urls:
            raise HTTPException(400, "一次最多 50 条")
        if u and u not in urls:
            urls.append(u)
    if not urls:
        raise HTTPException(status_code=400, detail="没看到链接")
    if len(urls) > 50:
        raise HTTPException(status_code=400, detail="一次最多 50 条")
    language = str(payload.get("language") or "zh")
    pairs = []
    for u in urls:
        job = store.create(kind="url", source=u, title=u, status="queued",
                           message="批量排队中", mode="audio", batch_language=language)
        pairs.append((job["id"], u))
    for jid, url in pairs:
        enqueue("download", jid, url=url)
    return {"count": len(pairs), "ids": [p[0] for p in pairs]}


@app.post("/api/jobs/url", dependencies=[Depends(require_auth)])
async def api_job_url(payload: dict):
    url = str(payload.get("url") or "").strip()
    if downloader.detect(url) == "bad":
        raise HTTPException(status_code=400, detail="请输入有效的 HTTP 或 HTTPS 链接")

    # 多 P 视频：几个 P 就建几个任务，不然只会转第 1 P
    pages = []
    if downloader.detect(url) == "bilibili":
        pages = await run_in_threadpool(downloader.bili_pages, url)
    if len(pages) > 1:
        jobs = []
        for pg in pages:
            u = downloader.with_p(url, pg["p"])
            job = store.create(kind="url", source=u, title=pg["title"],
                               status="queued", message="排队中")
            enqueue("download", job["id"], url=u)
            jobs.append(store.load(job["id"]) or job)
        first = dict(jobs[0])
        first["count"] = len(jobs)
        first["ids"] = [j["id"] for j in jobs]
        return first

    job = store.create(kind="url", source=url, title=url, status="queued",
                       message="排队中")
    enqueue("download", job["id"], url=url)
    return job


@app.post("/api/jobs/file", dependencies=[Depends(require_auth)])
async def api_job_file(file: UploadFile):
    job = store.create(kind="file", source=file.filename or "上传文件",
                       title=(file.filename or "上传文件")[:120], status="working",
                       message="正在接收文件")
    d = store.job_dir(job["id"])
    safe = re.sub(r"[^\w.\-]", "_", Path(file.filename or "src.mp4").name)[-120:] or "src.mp4"
    dst = d / ("up_" + safe)
    try:
        with open(dst, "wb") as f:
            while chunk := await file.read(1024 * 1024):
                check_stop(job["id"])
                f.write(chunk)
            if not f.tell():
                raise ValueError("空文件")
        play, info = await run_in_threadpool(prepare_play, job["id"], dst, d)
        _write_live(job["id"], status="ready", progress=1., media=dst.name,
                    play=play, duration=info["duration"], has_video=info["has_video"],
                    message="好了，可以转写")
    except Stopped:
        pass
    except Exception as exc:
        _write_live(job["id"], status="failed", message=f"上传失败：{exc}"[:300])
    finally:
        with _wait_lock:
            STOP.pop(job["id"], None)
    return store.load(job["id"])


@app.get("/api/jobs", dependencies=[Depends(require_auth)])
async def api_jobs(limit: int = 30):
    return {"jobs": [trim(j) for j in store.list_jobs(limit)]}


@app.get("/api/jobs/{jid}", dependencies=[Depends(require_auth)])
async def api_job(jid: str, light: int = 0):
    """light=1 只给状态和进度，不带字幕正文——轮询用它，页面才不会因为几千句话卡住。"""
    job = store.load(jid)
    if not job:
        raise HTTPException(status_code=404, detail="没有这个任务")
    return trim(job) if light else job


def trim(job: dict) -> dict:
    out = {k: v for k, v in job.items() if k != "cues"}
    if job.get("status") == "queued" and (event := _active.get("event")) and event.is_set():
        out["message"] = "等待上一轮识别释放设备"
    out["cue_count"] = len(job.get("cues") or [])
    return out


@app.delete("/api/jobs/{jid}", dependencies=[Depends(require_auth)])
async def api_job_delete(jid: str):
    with _wait_lock:
        if (store.load(jid) or {}).get("status") in {"queued", "transcribing", "working", "downloading"}:
            raise HTTPException(409, "请先停止任务")
        store.delete(jid)
    return {"ok": True}


@app.post("/api/jobs/{jid}/cancel", dependencies=[Depends(require_auth)])
async def api_cancel(jid: str):
    """停止：正在转的、正在下的、还在排队的，都能停。"""
    with _wait_lock:
        job = store.load(jid)
        if not job:
            raise HTTPException(404, "没有这个任务")
        stopped = store.update_if(
            jid, lambda j: j["status"] in {"working", "queued", "downloading", "transcribing"},
            status="cancelled", message="已停止（这段没转完，重新转即可）", progress=0.)
        if stopped:
            stop_event(jid).set()
            WAITING.discard((jid, job.get("run")))
        return {"ok": True, "job": trim(stopped or store.load(jid) or job)}


def _schedule(job, request):
    jid = job["id"]
    run = int(job.get("run") or 0) + 1
    if not store.update_if(jid, lambda j: j.get("run") == job.get("run") and
                           j["status"] == job["status"], run=run, request=request,
                           status="queued", queued_at=time.time(), progress=0.,
                           timings={}, repair={}, message="排队等识别"):
        raise HTTPException(409, "任务状态已变化，请刷新")
    enqueue("transcribe", jid, run=run, **request)


@app.post("/api/jobs/{jid}/transcribe", dependencies=[Depends(require_auth)])
async def api_transcribe(jid: str, payload: dict):
    with _wait_lock:
        job = store.load(jid)
        if not job:
            raise HTTPException(404, "没有这个任务")
        if job["status"] not in {"ready", "done", "failed", "cancelled"}:
            raise HTTPException(409, "任务已经在处理")
        if not _has_media(job):
            raise HTTPException(409, "没有可识别的文件，请重新下载或上传")
        try:
            start = float(payload.get("start") or 0)
            end = float(payload.get("end") or 0)
        except (ValueError, TypeError):
            raise HTTPException(400, "请检查时间格式")
        if (not math.isfinite(start+end) or start < 0 or (end and end <= start)
                or (job.get("duration") and start >= job["duration"])):
            raise HTTPException(400, "请检查起止时间")
        request = dict(start=start, end=end, language=str(payload.get("language", "zh")),
                       retry_sparse=payload.get("retry_sparse") is True)
        _schedule(job, request)
    return {"ok": True}


@app.post("/api/jobs/{jid}/clip", dependencies=[Depends(require_auth)])
async def api_clip(jid: str, payload: dict):
    job = store.load(jid)
    if not job:
        raise HTTPException(status_code=404, detail="没有这个任务")
    start = max(0.0, float(payload.get("start") or 0))
    end = float(payload.get("end") or (start + 15))
    if end - start > MAX_CLIP_SECONDS:
        end = start + MAX_CLIP_SECONDS
    if end <= start:
        end = start + 5
    src = store.job_dir(jid) / job["media"]
    import asyncio

    suffix = media.clip_suffix(bool(job.get("has_video")))
    name = f"{jid}-{int(start)}-{int(end)}-{int(time.time())}{suffix}"
    dst = store.CLIPS / name
    await asyncio.get_event_loop().run_in_executor(
        None, media.make_clip, src, dst, start, end)
    size = dst.stat().st_size
    return {"url": f"api/clips/{name}",
            "name": f"{job.get('title', '')[:24]}-{fmt_ts(start).replace(':', '-')}{suffix}",
            "size": size}


@app.get("/api/clips/{name}", dependencies=[Depends(require_auth)])
async def api_clip_get(name: str):
    p = store.CLIPS / re.sub(r"[^\w.\-]", "_", name)
    if not p.exists():
        raise HTTPException(status_code=404, detail="切片不存在")
    return FileResponse(p, media_type="video/mp4", filename=p.name)


@app.get("/api/jobs/{jid}/media", dependencies=[Depends(require_auth)])
async def api_media(jid: str, request: Request):
    job = store.load(jid)
    if not job:
        raise HTTPException(status_code=404, detail="没有这个任务")
    p = store.job_dir(jid) / (job.get("play") or job.get("media"))
    if not p.exists():
        raise HTTPException(status_code=404, detail="文件没了")
    ctype = "video/mp4" if p.suffix.lower() in (".mp4", ".m4v", ".mov") else "audio/mpeg"
    return ranged(p, request, ctype)


def ranged(path: Path, request: Request, media_type: str) -> Response:
    size = path.stat().st_size
    rng = request.headers.get("range") or ""
    m = re.match(r"bytes=(\d*)-(\d*)", rng)
    if not m:
        return FileResponse(path, media_type=media_type,
                            headers={"Accept-Ranges": "bytes"})
    start = int(m.group(1) or 0)
    end = int(m.group(2)) if m.group(2) else size - 1
    end = min(end, size - 1)
    if start > end:
        return Response(status_code=416)

    def it():
        with open(path, "rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(1024 * 1024, left))
                if not chunk:
                    break
                left -= len(chunk)
                yield chunk

    headers = {
        "Content-Range": f"bytes {start}-{end}/{size}",
        "Accept-Ranges": "bytes",
        "Content-Length": str(end - start + 1),
    }
    return StreamingResponse(it(), status_code=206, headers=headers,
                             media_type=media_type)


# ---------------------------------------------------------------- 导出

def fmt_ts(sec: float) -> str:
    sec = max(0, int(sec or 0))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def cues_of(job: dict) -> list[dict]:
    cues = job.get("cues") or []
    if not cues:
        raise HTTPException(status_code=400, detail="还没转写，没文字可导")
    return cues


def build_docx(job: dict) -> bytes:
    return docx_out.build_docx(job)


def build_srt(job: dict) -> str:
    return docx_out.build_srt(job)


def build_txt(job: dict) -> str:
    return docx_out.build_txt(job)


@app.get("/api/jobs/{jid}/export", dependencies=[Depends(require_auth)])
async def api_export(jid: str, fmt: str = "docx"):
    job = store.load(jid)
    if not job:
        raise HTTPException(status_code=404, detail="没有这个任务")
    cues_of(job)
    base = re.sub(r"[^\w\u4e00-\u9fa5\-]", "_", (job.get("title") or "文字稿"))[:40] or "文字稿"
    if fmt == "docx":
        data = build_docx(job)
        return Response(
            data,
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            headers={"Content-Disposition":
                     f"attachment; filename*=UTF-8''{_quote(base)}.docx"},
        )
    if fmt == "srt":
        return Response(build_srt(job), media_type="text/plain; charset=utf-8",
                        headers={"Content-Disposition":
                                 f"attachment; filename*=UTF-8''{_quote(base)}.srt"})
    return Response(build_txt(job), media_type="text/plain; charset=utf-8",
                    headers={"Content-Disposition":
                             f"attachment; filename*=UTF-8''{_quote(base)}.txt"})


def _quote(s: str) -> str:
    import urllib.parse

    return urllib.parse.quote(s, safe="")


# ---------------------------------------------------------------- 页面

@app.get("/api/health")
async def api_health():
    with _wait_lock:
        return {"ok": _worker.is_alive(), "engine": engines.get_engine().name,
                "queue": len(WAITING), "draining": bool(_active and _active["event"].is_set()),
                "auth": bool(PASSWORD), "revision": "local-slices-1"}


# ---------------------------------------------------------------- 字幕库（搜索）

def _export_response(job: dict, fmt: str) -> Response:
    base = re.sub(r"[^\w\u4e00-\u9fa5\-]", "_", (job.get("title") or "文字稿"))[:40] or "文字稿"
    if fmt == "docx":
        return Response(
            docx_out.build_docx(job),
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{_quote(base)}.docx"},
        )
    if fmt == "srt":
        return Response(docx_out.build_srt(job), media_type="text/plain; charset=utf-8",
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{_quote(base)}.srt"})
    return Response(docx_out.build_txt(job), media_type="text/plain; charset=utf-8",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{_quote(base)}.txt"})


@app.get("/api/library", dependencies=[Depends(require_auth)])
async def api_library():
    return {"docs": library.docs(), "stats": library.stats()}


@app.get("/api/library/search", dependencies=[Depends(require_auth)])
async def api_library_search(q: str = "", limit: int = 100):
    hits = library.search(q, max(1, min(limit, 300)))
    return {"q": q, "hits": hits, "stats": library.stats()}


@app.get("/api/library/{doc_id}/export", dependencies=[Depends(require_auth)])
async def api_library_export(doc_id: int, fmt: str = "docx"):
    d = library.doc(doc_id)
    if not d:
        raise HTTPException(status_code=404, detail="库里没有这份")
    cues = library.doc_cues(doc_id)
    if not cues:
        raise HTTPException(status_code=400, detail="这份没有文字")
    return _export_response({"title": d["title"], "source": d["source"],
                             "duration": d["duration"], "cues": cues}, fmt)


@app.post("/api/library/{doc_id}/delete", dependencies=[Depends(require_auth)])
async def api_library_delete(doc_id: int):
    library.delete_doc(doc_id)
    return {"ok": True}


@app.get("/search", response_class=HTMLResponse)
async def search_page():
    f = STATIC / "search.html"
    if not f.exists():
        return HTMLResponse("<h1>static/search.html 不见了</h1>", status_code=500)
    return HTMLResponse(f.read_text(encoding="utf-8"))


@app.get("/", response_class=HTMLResponse)
async def index():
    f = STATIC / "index.html"
    if not f.exists():
        return HTMLResponse("<h1>static/index.html 不见了</h1>", status_code=500)
    return HTMLResponse(f.read_text(encoding="utf-8"))


# 清理只在独立维护时执行，启动与恢复均不移动历史文件。
# 所有函数都定义完了再恢复，否则 worker 会在 do_download 还没定义时就去调它
_recover_stuck()

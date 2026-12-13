"""录屏转文字 —— 贴个链接，出文字稿，点一句切片段，一键导出 Word。"""
from __future__ import annotations

import hashlib
import hmac
import io
import itertools
import os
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
WAITING: set[str] = set()
_wait_lock = threading.Lock()
_trans_q: set[str] = set()        # 已经排上「识别」的任务，防止重复排

# 每个任务一个「停止」旗子。点了停止就把旗子立起来，跑着的循环看到就自己收手。
STOP: dict[str, threading.Event] = {}
# 被「停止」甩掉的识别线程还有几个没死透（GPU 还被它占着），下一个任务先等等它
ORPHANS = 0
# ORPHANS 的加减要跟「线程是否还活着」在同一个锁下判断，否则线程刚好在主流程
# 打标记前退出时，计数只加不减，后面排队的任务就永远等下去。
_orphan_lock = threading.Lock()
# 每次识别给一个编号。光凭 jid 分不出「这是第几轮」，取消后重开时上一轮没死透的
# 进度回调就会来写新一轮的进度；带上编号，对不上就整次丢掉。
_RUNSEQ = itertools.count(1)


class Stopped(Exception):
    """用户点了停止。不当成错误处理，任务状态记 cancelled。"""


def stop_event(jid: str) -> threading.Event:
    ev = STOP.get(jid)
    if ev is None:
        ev = threading.Event()
        STOP[jid] = ev
    return ev


def check_stop(jid: str) -> None:
    if stop_event(jid).is_set():
        raise Stopped(jid)


def _clear_stop(jid: str) -> None:
    STOP.pop(jid, None)


def enqueue(kind: str, jid: str, **kw) -> None:
    with _wait_lock:
        if kind == "transcribe":
            if jid in _trans_q:          # 同一个任务别排两次（自动转写 + 用户点了一下）
                return
            _trans_q.add(jid)
        WAITING.add(jid)
    Q.put((PRIO.get(kind, 2), next(_seq), {"kind": kind, "jid": jid, **kw}))


def _deq_trans(jid: str) -> None:
    with _wait_lock:
        _trans_q.discard(jid)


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


def do_batch(pairs: list[tuple[str, str]], language: str = "zh") -> None:
    """一条龙：逐个下载 → 转写 → 入库。用户不用守着点「开始转写」。"""
    for jid, url in pairs:
        try:
            do_download(jid, url)
            job = store.load(jid) or {}
            if job.get("status") != "ready":
                continue
            do_transcribe(jid, 0, 0, language)
        except Exception as e:                       # noqa: BLE001
            store.update(jid, status="failed",
                         message=f"{type(e).__name__}: {e}"[:300])


def _mark_cancelled(jid: str, message: str = "已停止（这段没转完，重新转即可）") -> None:
    """已经在别处标成 cancelled 就别覆盖，避免「正在停止…」这种中间态留在页面上。"""
    store.update_if(jid, lambda job: job.get("status") != "cancelled",
                    status="cancelled", message=message, progress=0.0)


def _was_cancelled(jid: str) -> bool:
    """用户点过停止（含后台线程还没来得及收尾的情况）。"""
    return stop_event(jid).is_set() or (store.load(jid) or {}).get("status") == "cancelled"


def _write_live(jid: str, **fields) -> bool:
    """不带轮次的写入：任务一旦被停止，迟到的进度回调就整次丢弃，不许再改状态和提示。"""
    def ok(job: dict) -> bool:
        return job.get("status") != "cancelled" and not stop_event(jid).is_set()
    return store.update_if(jid, ok, **fields) is not None


def _write_progress(jid: str, run: int, **fields) -> bool:
    """识别过程中的进度写：必须还是这一轮、也还没被停，才许写。

    取消之后迟到的回调不能覆盖取消状态、提示、结果；用户停了又重新开始，
    上一轮没死透的线程因为 run 对不上，也影响不到新一轮。
    """
    def ok(job: dict) -> bool:
        return (job.get("run") == run
                and job.get("status") != "cancelled"
                and not stop_event(jid).is_set())
    return store.update_if(jid, ok, **fields) is not None


def worker_loop():
    while True:
        _prio, _n, task = Q.get()
        jid = task["jid"]
        with _wait_lock:
            WAITING.discard(jid)
        if task["kind"] == "transcribe":
            _deq_trans(jid)          # 已经在跑了，允许之后重新排（比如用户重转）
        try:
            if stop_event(jid).is_set():          # 排队期间就被停了
                _mark_cancelled(jid, "已停止")
                continue
            while ORPHANS:                        # 等被停掉的那个识别线程真正退出
                time.sleep(1)
            if task["kind"] == "download":
                do_download(jid, task["url"])
            elif task["kind"] == "transcribe":
                do_transcribe(jid, task.get("start"), task.get("end"),
                              task.get("language") or "zh")
            elif task["kind"] == "batch":
                do_batch(task.get("pairs") or [], task.get("language") or "zh")
        except Stopped:
            _mark_cancelled(jid, "已停止（这段没转完）")
        except Exception as e:                       # noqa: BLE001
            store.update(jid, status="failed", message=f"{type(e).__name__}: {e}"[:500])
        finally:
            _clear_stop(jid)
            Q.task_done()


threading.Thread(target=worker_loop, daemon=True).start()


def _recover_stuck() -> None:
    """重启以后把没跑完的任务接回去，别让它们永远停在「排队中/下载中」。"""
    n = 0
    for job in store.list_jobs(limit=500):
        st = job.get("status")
        jid = job["id"]
        if st not in ("queued", "downloading", "transcribing", "working"):
            continue
        if job.get("media") and (store.job_dir(jid) / job["media"]).exists():
            # 文件已经在本地了，只差识别
            if not job.get("cues"):
                enqueue("transcribe", jid, start=None, end=None, language="zh")
                n += 1
        elif job.get("source"):
            enqueue("download", jid, url=job["source"])
            n += 1
    if n:
        print(f"[恢复] 把 {n} 个没跑完的任务重新排上", flush=True)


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

    path, title = downloader.download(url, d, prog,
                                      audio_only=(job.get("mode") == "audio"))
    play, info = prepare_play(jid, path, d)
    if _was_cancelled(jid):                # 下载完才发现用户早点了停止：别复活成「可以转写」
        _mark_cancelled(jid, "已停止")
        return
    _write_live(
        jid,
        status="ready",
        progress=1.0,
        message="下载完成，可以转写",
        title=(title or path.stem)[:120],
        media=path.name,
        play=play,
        duration=info["duration"],
        has_video=info["has_video"],
    )
    # 下完就停在这儿，等用户自己点「开始识别」，不自动转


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


def do_transcribe(jid: str, start, end, language: str) -> None:
    global ORPHANS
    job = store.load(jid)
    if not job:
        return
    d = store.job_dir(jid)
    src = d / job["media"]
    start = float(start or 0)
    end = float(end) if end not in (None, "", 0) else float(job.get("duration") or 0)
    if end <= start:
        end = start + 60
    # 这一轮识别的编号：光凭 jid 认不出自己是哪一轮，取消后重开时上一轮没死透的线程
    # 会来写新一轮的进度，带上编号对不上就丢。
    run = next(_RUNSEQ)
    if not _write_live(jid, status="transcribing", progress=0.0,
                       message="抽取音频", run=run):
        return                                      # 排队时就点了停止，别再复活
    check_stop(jid)
    wav = d / "audio.wav"
    try:
        # 长录屏抽音频要一两分钟，这期间点停止也得立刻停：直接杀掉 ffmpeg
        media.extract_wav(src, wav, start if start > 0 else None, end,
                          should_stop=lambda: stop_event(jid).is_set())
    except media.MediaError as e:
        if "已停止" in str(e):
            _mark_cancelled(jid)
            return
        raise
    seg_dur = media.probe(wav)["duration"] or (end - start)
    eng = engines.get_engine()
    _write_progress(jid, run, message=f"识别中（{eng.name}）")
    last = _throttle()

    def prog(p: float):
        def apply():
            check_stop(jid)                    # 点了停止就抛出去，别等转完
            _write_progress(jid, run, progress=round(p, 3),
                            message=f"识别中 {p * 100:.0f}%（约 {seg_dur / 60:.1f} 分钟音频）")
        last(apply)()

    # 单开一个线程跑识别，主流程盯着「停止」旗子：
    # 就算卡死不吐进度，也能马上把界面放出来，不用等它自己结束。
    box: dict = {}

    def _run():
        try:
            box["cues"] = eng.transcribe(wav, language, on_progress=prog,
                                         duration=seg_dur)
            # 唱歌/BGM 段常被压成一句（见 engine.SUSPECT 注释），这里把那几段单独重跑拆开
            # 判断统一交给 engine.pending：极长句子（30 秒 ≤12 字）也算，别只看 SUSPECT 漏掉
            n_bad = len(engines.pending(box["cues"] or []))
            if n_bad and hasattr(eng, "repair"):
                _write_progress(jid, run, message=f"有 {n_bad} 段像被吞了，逐段重跑")

                def rprog(i, total, cue):
                    check_stop(jid)
                    _write_progress(jid, run, message=f"修补吞字段 {i}/{total}")

                box["cues"] = eng.repair(box["cues"], wav, language, on_progress=rprog)
                stats = getattr(eng, "last_repair", None) or {}
                if stats.get("failed"):
                    _write_progress(jid, run, message=f"修补有 {stats['failed']} 段失败，见日志")
        except Stopped as e:
            box["err"] = e
        except Exception as e:                 # noqa: BLE001
            box["err"] = e
        finally:
            global ORPHANS
            with _orphan_lock:
                if not box.get("abandoned"):
                    return
                ORPHANS = max(0, ORPHANS - 1)

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    while th.is_alive():
        th.join(0.5)
        if stop_event(jid).is_set():
            # 和线程自己的收尾抢同一把锁：线程已经退出就不加，免得只加不减把队列卡死
            with _orphan_lock:
                if th.is_alive():
                    box["abandoned"] = True
                    ORPHANS += 1           # 这个线程还在收尾，等它自己死
            try:
                wav.unlink()
            except OSError:
                pass
            _mark_cancelled(jid)
            return
    if isinstance(box.get("err"), Stopped):
        _mark_cancelled(jid)
        return
    if box.get("err"):
        raise box["err"]
    cues = shift_cues(box.get("cues") or [], start)
    try:
        wav.unlink()
    except OSError:
        pass
    if _was_cancelled(jid):                # 收尾这段时间用户点了停止：别写成完成
        _mark_cancelled(jid)
        return
    done = store.update_if(
        jid,
        lambda job: job.get("run") == run and job.get("status") != "cancelled",
        status="done",
        progress=1.0,
        message=f"识别完成，共 {len(cues)} 句",
        cues=cues,
        transcribed_range=[round(start, 2), round(end, 2)],
    )
    if not done:                           # 被取消或被新一轮顶掉：结果不写
        return
    # 入库，之后能在「录屏搜索」里搜到这句话
    try:
        job = store.load(jid) or {}
        library.add_doc(job.get("title") or job.get("source") or jid,
                        job.get("source") or jid,
                        float(job.get("duration") or 0), cues)
    except Exception as e:                            # noqa: BLE001
        print("[library] 入库失败", e)


# ---------------------------------------------------------------- 任务接口

@app.post("/api/jobs/batch", dependencies=[Depends(require_auth)])
async def api_job_batch(payload: dict):
    """一次贴一堆链接：逐个下载 + 转写 + 入库，不用守着。"""
    raw = payload.get("urls")
    if isinstance(raw, str):
        lines = raw.splitlines()
    else:
        lines = [str(x) for x in (raw or [])]
    urls = []
    for ln in lines:
        u = ln.strip()
        if u.startswith("http") and u not in urls:
            urls.append(u)
    if not urls:
        raise HTTPException(status_code=400, detail="没看到链接")
    if len(urls) > 50:
        raise HTTPException(status_code=400, detail="一次最多 50 条")
    language = str(payload.get("language") or "zh")
    pairs = []
    for u in urls:
        job = store.create(kind="url", source=u, title=u, status="queued",
                           message="批量排队中", mode="audio")
        pairs.append((job["id"], u))
    Q.put({"kind": "batch", "jid": pairs[0][0], "pairs": pairs, "language": language})
    return {"count": len(pairs), "ids": [p[0] for p in pairs]}


@app.post("/api/jobs/url", dependencies=[Depends(require_auth)])
async def api_job_url(payload: dict):
    url = str(payload.get("url") or "").strip()
    if not url.startswith("http"):
        raise HTTPException(status_code=400, detail="链接要 http 开头")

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
    safe = re.sub(r"[^\w.\-]", "_", Path(file.filename or "src.mp4").name) or "src.mp4"
    dst = d / ("up_" + safe)
    total = 0
    with open(dst, "wb") as f:
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            f.write(chunk)
            total += len(chunk)
    if total == 0:
        store.update(job["id"], status="failed", message="空文件")
        raise HTTPException(status_code=400, detail="空文件")
    play, info = prepare_play(job["id"], dst, d)
    return store.update(job["id"], status="ready", progress=1.0, media=dst.name,
                        play=play, duration=info["duration"],
                        has_video=info["has_video"], message="好了，可以转写")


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
    out["cue_count"] = len(job.get("cues") or [])
    return out


@app.delete("/api/jobs/{jid}", dependencies=[Depends(require_auth)])
async def api_job_delete(jid: str):
    store.delete(jid)
    return {"ok": True}


@app.post("/api/jobs/{jid}/cancel", dependencies=[Depends(require_auth)])
async def api_cancel(jid: str):
    """停止：正在转的、正在下的、还在排队的，都能停。"""
    job = store.load(jid)
    if not job:
        raise HTTPException(status_code=404, detail="没有这个任务")
    if job.get("status") in ("done", "failed", "cancelled", "ready"):
        return {"ok": True, "job": trim(job)}
    stop_event(jid).set()
    _deq_trans(jid)                 # 允许用户停了以后再重新排识别
    _mark_cancelled(jid)            # 立刻标成已停止，页面下一次轮询就看到，不等后台线程收尾
    return {"ok": True, "job": trim(store.load(jid) or job)}


@app.post("/api/jobs/{jid}/transcribe", dependencies=[Depends(require_auth)])
async def api_transcribe(jid: str, payload: dict):
    job = store.load(jid)
    if not job:
        raise HTTPException(status_code=404, detail="没有这个任务")
    start = float(payload.get("start") or 0)
    end = payload.get("end")
    end = float(end) if end not in (None, "") else 0.0
    lang = str(payload.get("language") or "zh")
    store.update(jid, status="queued", message="排队等识别", progress=0.0)
    enqueue("transcribe", jid, start=start, end=end, language=lang)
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
    return {"ok": True, "engine": engines.get_engine().name,
            "queue": len([j for j in list(WAITING)
                          if (store.load(j) or {}).get("status") != "cancelled"]),
            "auth": bool(PASSWORD)}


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


@app.on_event("startup")
async def _startup():
    try:
        n = store.purge_older_than(KEEP_DAYS)
        if n:
            print(f"[cleanup] 清掉了 {n} 个过期任务")
    except Exception as e:                            # noqa: BLE001
        print("[cleanup] 失败", e)


# 所有函数都定义完了再恢复，否则 worker 会在 do_download 还没定义时就去调它
_recover_stuck()

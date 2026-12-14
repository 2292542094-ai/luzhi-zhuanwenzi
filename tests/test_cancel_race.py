"""停止后迟到的进度回调不许覆盖取消状态（工单 DSH-20261214-01-R2）。

线上真出现过：状态是 cancelled，提示却被迟到的进度改成「识别中 74%」。
根子在「读-改-写」不是原子的：进度线程先过了 check_stop，停止接口在这中间写完
cancelled，进度线程随后把整个任务（含旧 message）写回去。这里逐条钉死：
迟到回调、重复停止、重新开始、正常完成、失败，以及接口和页面轮询看到的顺序。

不用真模型：假引擎按需发进度 / 卡住 / 抛错；ffmpeg 抽音频也换掉。
"""
import threading
import time

import pytest
from fastapi.testclient import TestClient

import app
import store

CANCEL_MSG = "已停止（这段没转完，重新转即可）"


# ------------------------------------------------------------------ 替换掉重型依赖

@pytest.fixture(autouse=True)
def _no_ffmpeg(monkeypatch, tmp_path):
    """不真跑 ffmpeg：抽音频就写个占位 wav，探测时长直接给 10 秒。"""
    def fake_extract(src, dst, start=None, end=None, should_stop=None):
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(b"RIFF" + b"0" * 200)

    monkeypatch.setattr(app.media, "extract_wav", fake_extract)
    monkeypatch.setattr(app.media, "probe", lambda p: {"duration": 10.0})


def _job(**fields):
    base = dict(status="ready", media="up_x.mp4", duration=10.0, title="回归用例")
    base.update(fields)
    job = store.create(**base)
    (store.job_dir(job["id"]) / base["media"]).touch()
    return job


def _wait(jid, statuses=("done", "failed", "cancelled"), timeout=20):
    t0 = time.time()
    while time.time() - t0 < timeout:
        job = store.load(jid) or {}
        if job.get("status") in statuses:
            return job
        time.sleep(0.05)
    raise AssertionError(f"任务超时，最后状态 {store.load(jid)}")


class FastEngine:
    name = "fake-fast"

    def transcribe(self, wav, language="zh", on_progress=None, duration=None):
        if on_progress:
            on_progress(0.5)
            on_progress(1.0)
        return [{"start": 0.2, "end": 1.4, "text": "你好呀"}]


class SlowEngine:
    """识别途中点停止，回调却照发（真实 whisper 跑完当前段才看旗子）。"""

    name = "fake-slow"

    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.late_ok = threading.Event()

    def transcribe(self, wav, language="zh", on_progress=None, duration=None):
        on_progress(0.1)
        self.started.set()
        self.release.wait(15)
        try:
            on_progress(0.74)          # 取消确认之后才到的进度
        except Exception:             # noqa: BLE001  被 Stopped 拦住也算没写进去
            pass
        self.late_ok.set()             # 确实发过这次迟到的进度
        return [{"start": 0.0, "end": 1.0, "text": "迟到的结果"}]


class BoomEngine:
    name = "fake-boom"

    def transcribe(self, wav, language="zh", on_progress=None, duration=None):
        if on_progress:
            on_progress(0.3)
        raise RuntimeError("识别崩了")


# ------------------------------------------------------------------ 守卫本身

def test_late_progress_after_cancel_is_ignored():
    """取消已落盘，迟到的进度写入必须整次丢掉，状态和提示都不许变。"""
    job = _job(status="transcribing", message="识别中 10%", progress=0.1, run=1)
    jid = job["id"]
    app._mark_cancelled(jid)
    assert app._write_progress(jid, 1, progress=0.74, message="识别中 74%") is False
    now = store.load(jid)
    assert now["status"] == "cancelled"
    assert now["message"] == CANCEL_MSG
    assert now["progress"] == 0.0


def test_cancel_wins_no_matter_which_write_lands_first():
    """两种交错都要落到 cancelled：进度先写、或者取消先写。"""
    job = _job(status="transcribing", message="识别中 10%", run=1)
    jid = job["id"]
    # 交错一：迟到的进度先到，取消后到
    app._write_progress(jid, 1, progress=0.5, message="识别中 50%")
    app._mark_cancelled(jid)
    assert store.load(jid)["message"] == CANCEL_MSG
    # 交错二：取消先到，迟到的进度后到
    assert app._write_progress(jid, 1, progress=0.9, message="识别中 90%") is False
    now = store.load(jid)
    assert (now["status"], now["message"], now["progress"]) == ("cancelled", CANCEL_MSG, 0.0)


def test_duplicate_stop_keeps_first_message():
    """重复点停止：不复活、不把提示改回「正在停止」。"""
    job = _job(status="transcribing", message="识别中 30%", run=1)
    jid = job["id"]
    app._mark_cancelled(jid)
    app._mark_cancelled(jid, "已停止（这段没转完）")
    now = store.load(jid)
    assert now["status"] == "cancelled"
    assert now["message"] == CANCEL_MSG


def test_late_callback_cannot_touch_restarted_run():
    """停了又重新开始：上一轮没死透的线程碰不到新一轮（run 对不上）。"""
    job = _job(status="transcribing", message="识别中 20%", run=1)
    jid = job["id"]
    store.update(jid, run=2, status="transcribing", message="识别中 0%")
    assert app._write_progress(jid, 1, progress=0.9, message="识别中 90%") is False
    now = store.load(jid)
    assert now["run"] == 2
    assert now["message"] == "识别中 0%"


def test_unrelated_job_still_writable():
    """守卫别误伤：没被停的任务照常写进度。"""
    job = _job(status="transcribing", message="识别中 0%", run=5)
    assert app._write_progress(job["id"], 5, progress=0.4, message="识别中 40%") is True
    assert store.load(job["id"])["message"] == "识别中 40%"


# ------------------------------------------------------------------ 端到端（走 worker）

def test_done_result_not_written_after_cancel(monkeypatch):
    """取消之后引擎才返回结果：结果和「识别完成」都不许落盘。"""
    eng = SlowEngine()
    monkeypatch.setattr(app.engines, "get_engine", lambda: eng)
    job = _job()
    jid = job["id"]

    app.enqueue("transcribe", jid, start=0, end=0, language="zh")
    assert eng.started.wait(10), "识别没跑起来"

    with TestClient(app.app) as client:
        r = client.post(f"/api/jobs/{jid}/cancel")
        assert r.status_code == 200, r.text
        # 接口当场就给取消态，页面下一次轮询就能看到
        body = client.get(f"/api/jobs/{jid}").json()
    assert body["status"] == "cancelled"
    assert body["message"] == CANCEL_MSG

    eng.release.set()                       # 让引擎带着「迟到的进度和结果」收尾
    now = _wait(jid, timeout=20)
    assert now["status"] == "cancelled"
    assert now["message"] == CANCEL_MSG
    assert now["cues"] == []                # 迟到的结果不许写进来
    assert eng.late_ok.wait(5), "迟到的进度没被拦住"


def test_restart_after_cancel_gets_its_own_result(monkeypatch):
    """停了再转：新一轮正常完成，旧一轮的迟到结果不许混进来。"""
    slow = SlowEngine()
    monkeypatch.setattr(app.engines, "get_engine", lambda: slow)
    job = _job()
    jid = job["id"]

    app.enqueue("transcribe", jid, start=0, end=0, language="zh")
    assert slow.started.wait(10)
    with TestClient(app.app) as client:
        client.post(f"/api/jobs/{jid}/cancel")
    slow.release.set()                       # 旧线程收尾（会吐「迟到的结果」）

    fast = FastEngine()
    monkeypatch.setattr(app.engines, "get_engine", lambda: fast)
    with TestClient(app.app) as client:
        r = client.post(f"/api/jobs/{jid}/transcribe", json={"start": 0, "end": 0})
        assert r.status_code == 200, r.text
    now = _wait(jid, timeout=30)
    assert now["status"] == "done", now.get("message")
    assert [c["text"] for c in now["cues"]] == ["你好呀"]
    assert now["message"].startswith("识别完成")


def test_normal_transcribe_writes_progress_and_done(monkeypatch):
    """没点停止：进度照写，结果照存，message 是完成提示。"""
    monkeypatch.setattr(app.engines, "get_engine", lambda: FastEngine())
    job = _job()
    jid = job["id"]
    app.enqueue("transcribe", jid, start=0, end=0, language="zh")
    now = _wait(jid)
    assert now["status"] == "done", now.get("message")
    assert now["progress"] == 1.0
    assert now["message"] == "识别完成，共 1 句"
    assert now["cues"][0]["text"] == "你好呀"
    assert now["run"] >= 1


def test_failure_still_reported(monkeypatch):
    """识别真失败：照旧标 failed 并带上原因，别被守卫吞掉。"""
    monkeypatch.setattr(app.engines, "get_engine", lambda: BoomEngine())
    job = _job()
    jid = job["id"]
    app.enqueue("transcribe", jid, start=0, end=0, language="zh")
    now = _wait(jid)
    assert now["status"] == "failed"
    assert "识别崩了" in now["message"]


def test_polling_after_cancel_stays_cancelled(monkeypatch):
    """页面连续刷新（多次轮询）：接口一直给 cancelled，不会过两秒又变回「识别中」。"""
    eng = SlowEngine()
    monkeypatch.setattr(app.engines, "get_engine", lambda: eng)
    job = _job()
    jid = job["id"]
    app.enqueue("transcribe", jid, start=0, end=0, language="zh")
    assert eng.started.wait(10)
    with TestClient(app.app) as client:
        client.post(f"/api/jobs/{jid}/cancel")
        seen = []
        for _ in range(4):
            b = client.get(f"/api/jobs/{jid}").json()
            seen.append((b["status"], b["message"]))
            time.sleep(0.2)
    eng.release.set()
    _wait(jid)
    assert seen == [("cancelled", CANCEL_MSG)] * 4
    final = store.load(jid)
    assert (final["status"], final["message"], final["cues"]) == ("cancelled", CANCEL_MSG, [])

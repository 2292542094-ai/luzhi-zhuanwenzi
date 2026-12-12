"""端到端：上传 → 识别（假引擎）→ 导 Word → 切片段。真的跑 ffmpeg。"""
import os
import subprocess
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app
import store

FFMPEG = os.environ.get("ASR_FFMPEG", "ffmpeg")


@pytest.fixture(scope="module")
def sample_mp4():
    """造一个 3 秒的 h264 样片，不用外部素材。"""
    d = Path(os.environ["ASR_DATA"]) / "testmedia"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "sample.mp4"
    cmd = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
           "-f", "lavfi", "-i", "testsrc=size=320x240:rate=15",
           "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000",
           "-t", "3", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
           str(p)]
    subprocess.run(cmd, check=True)
    return p


@pytest.fixture()
def client():
    return TestClient(app.app)


class FakeEngine:
    name = "fake"

    def transcribe(self, wav, language="zh", on_progress=None, **kw):   # duration= / repair= 等新参数照收
        if on_progress:
            on_progress(0.5)
            on_progress(1.0)
        return [{"start": 0.2, "end": 1.4, "text": "你好呀"},
                {"start": 1.5, "end": 2.8, "text": "这是第二句。"}]


def _wait(job_id, timeout=90):
    t0 = time.time()
    while time.time() - t0 < timeout:
        j = store.load(job_id)
        if j and j["status"] in ("done", "failed", "ready"):
            return j
        time.sleep(0.2)
    raise AssertionError("任务超时")


def test_health(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["ok"] is True


def test_index_served(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "录屏转文字" in r.text


def test_upload_transcribe_and_export(client, sample_mp4, monkeypatch):
    with open(sample_mp4, "rb") as f:
        r = client.post("/api/jobs/file", files={"file": ("sample.mp4", f, "video/mp4")})
    assert r.status_code == 200, r.text
    job = r.json()
    assert job["status"] == "ready"
    assert 2.5 < job["duration"] < 4.0
    assert job["play"] == "up_sample.mp4"      # 本来就是 h264，不重编码

    # 播放接口支持 Range
    mr = client.get(f"/api/jobs/{job['id']}/media", headers={"Range": "bytes=0-99"})
    assert mr.status_code == 206
    assert mr.headers["content-range"].startswith("bytes 0-99/")
    assert len(mr.content) == 100

    # 没转写前不能导出
    assert client.get(f"/api/jobs/{job['id']}/export?fmt=docx").status_code == 400

    monkeypatch.setattr(app.engines, "get_engine", lambda: FakeEngine())
    r = client.post(f"/api/jobs/{job['id']}/transcribe",
                    json={"start": 1.0, "end": 3.0, "language": "zh"})
    assert r.status_code == 200
    done = _wait(job["id"])
    assert done["status"] == "done", done.get("message")
    cues = done["cues"]
    assert len(cues) == 2
    # 片段音频从 0 开始识别，时间戳要加回起点 1.0
    assert cues[0]["start"] == 1.2
    assert cues[1]["text"] == "这是第二句。"

    docx = client.get(f"/api/jobs/{job['id']}/export?fmt=docx")
    assert docx.status_code == 200
    assert len(docx.content) > 5000
    assert "wordprocessingml" in docx.headers["content-type"]

    srt = client.get(f"/api/jobs/{job['id']}/export?fmt=srt")
    assert "00:00:01,200 --> 00:00:02,400" in srt.text

    clip = client.post(f"/api/jobs/{job['id']}/clip", json={"start": 1.0, "end": 2.2})
    assert clip.status_code == 200, clip.text
    got = client.get("/" + clip.json()["url"])
    assert got.status_code == 200
    assert len(got.content) > 1000

"""多 P 视频：一条链接要拆成多个任务，不然只会转第 1 P。"""
import pytest
from fastapi.testclient import TestClient

import app
import downloader
import store


class FakeSession:
    """只回 view 接口，够 bili_pages 用了。"""

    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def get(self, url, **kw):
        self.calls.append(url)

        class R:
            def __init__(self, data):
                self._data = data
                self.url = url
                self.text = ""

            def json(self):
                return self._data

        return R(self.payload)


def _view(pages):
    return {"code": 0, "data": {
        "bvid": "BV1iedXYdEea",
        "title": "2025.4.11 晚个播",
        "pages": pages,
    }}


PAGES = [{"page": 1, "part": "开场", "cid": 111, "duration": 266},
         {"page": 2, "part": "正片2", "cid": 222, "duration": 7954},
         {"page": 3, "part": "花絮1", "cid": 333, "duration": 259}]


def test_split_p_and_with_p_roundtrip():
    url = "https://www.bilibili.com/video/BV1iedXYdEea?spm_id_from=333.788&p=2"
    assert downloader.split_p(url) == 2
    assert downloader.split_p("https://www.bilibili.com/video/BV1iedXYdEea") == 1
    u3 = downloader.with_p(url, 3)
    assert "p=3" in u3 and "p=2" not in u3
    assert downloader.with_p(url, 1) == "https://www.bilibili.com/video/BV1iedXYdEea?spm_id_from=333.788"


def test_bili_pages_lists_every_part():
    pages = downloader.bili_pages("https://www.bilibili.com/video/BV1iedXYdEea",
                                  session=FakeSession(_view(PAGES)))
    assert [p["p"] for p in pages] == [1, 2, 3]
    assert pages[1]["title"] == "2025.4.11 晚个播 P2 正片2"
    assert pages[1]["cid"] == 222


def test_bili_pages_single_part_is_empty():
    one = [{"page": 1, "part": "整段", "cid": 9, "duration": 100}]
    assert downloader.bili_pages("https://www.bilibili.com/video/BV1iedXYdEea",
                                 session=FakeSession(_view(one))) == []


def test_bili_pages_ignores_error():
    assert downloader.bili_pages("https://www.bilibili.com/video/BV1iedXYdEea",
                                 session=FakeSession({"code": -404, "message": "啥"}) ) == []


def test_url_job_splits_multipart_into_jobs(monkeypatch):
    monkeypatch.setattr(app, "enqueue", lambda *a, **kw: None)
    monkeypatch.setattr(downloader, "bili_pages",
                        lambda url, session=None: [
                            {"p": p["page"], "title": f"晚个播 P{p['page']} {p['part']}",
                             "cid": p["cid"], "duration": p["duration"]} for p in PAGES])

    before = len(store.list_jobs(200))
    with TestClient(app.app) as client:
        r = client.post("/api/jobs/url",
                        json={"url": "https://www.bilibili.com/video/BV1iedXYdEea"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == 3
    assert len(body["ids"]) == 3
    jobs = store.list_jobs(200)
    assert len(jobs) == before + 3
    mine = {j["id"]: j for j in jobs if j["id"] in body["ids"]}
    assert mine[body["ids"][1]]["title"] == "晚个播 P2 正片2"
    assert "p=2" in mine[body["ids"][1]]["source"]


def test_url_job_single_video_stays_one(monkeypatch):
    monkeypatch.setattr(app, "enqueue", lambda *a, **kw: None)
    monkeypatch.setattr(downloader, "bili_pages", lambda url, session=None: [])
    with TestClient(app.app) as client:
        r = client.post("/api/jobs/url",
                        json={"url": "https://www.bilibili.com/video/BV1iedXYdEea"})
    body = r.json()
    assert "count" not in body
    assert body["status"] == "queued"


def test_cancelled_download_stays_cancelled(monkeypatch, tmp_path):
    """下载途中点了停止，下载完不该自己复活成「可以转写」。"""
    from pathlib import Path

    job = store.create(kind="url", source="https://example.com/x", title="t",
                       status="queued", message="排队中")
    jid = job["id"]
    fake = tmp_path / "src.mp4"
    fake.write_bytes(b"0" * 10)

    monkeypatch.setattr(app.downloader, "download", lambda *a, **kw: (fake, "t"))
    monkeypatch.setattr(app, "prepare_play", lambda *a, **kw: ("src.mp4", {
        "duration": 3.0, "has_video": True, "vcodec": "h264"}))

    app._mark_cancelled(jid)
    app.do_download(jid, "https://example.com/x")
    assert store.load(jid)["status"] == "cancelled"


def test_part_name_equal_to_title_not_repeated():
    pages = downloader.bili_pages("https://www.bilibili.com/video/BV1iedXYdEea",
                                  session=FakeSession(_view([
                                      {"page": 1, "part": "2025.4.11 晚个播", "cid": 1, "duration": 266},
                                      {"page": 2, "part": " 2025.4.11  晚个播 ", "cid": 2, "duration": 7954},
                                      {"page": 3, "part": "2025.4.11 晚个播2", "cid": 3, "duration": 100},
                                  ])))
    assert [p["title"] for p in pages] == ["2025.4.11 晚个播 P1",
                                           "2025.4.11 晚个播 P2",
                                           "2025.4.11 晚个播2 P3"]

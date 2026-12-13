"""下载完不许自动识别：必须等用户自己点「开始识别」。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def test_download_does_not_auto_transcribe(tmp_path, monkeypatch):
    import app as A

    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(A, "enqueue", lambda kind, jid, **kw: calls.append((kind, jid)))

    def fake_download(url, d, prog, audio_only=False):
        d.mkdir(parents=True, exist_ok=True)
        f = d / "src_0.mp4"
        f.write_bytes(b"x" * 16)
        return f, "测试标题"

    monkeypatch.setattr(A.downloader, "download", fake_download)
    monkeypatch.setattr(A, "prepare_play",
                        lambda jid, path, d: ("src_0.mp4", {"duration": 12.0, "has_video": True}))

    job = A.store.create(title="待测", source="https://example.com/v.mp4", kind="url")
    A.do_download(job["id"], "https://example.com/v.mp4")

    done = A.store.load(job["id"]) or {}
    assert done.get("status") == "ready", done.get("status")
    assert calls == [], "下载完自己偷偷排了识别：%s" % calls

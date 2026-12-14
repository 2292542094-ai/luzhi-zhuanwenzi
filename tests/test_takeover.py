import asyncio
import wave
import queue
from types import SimpleNamespace

import pytest
import app
import engine
import store
import downloader
import library


def cue(start, end, text="x"):
    return dict(start=start, end=end, text=text)


def test_clip_reads_only_selected_samples_and_restores_time(tmp_path, monkeypatch):
    path = tmp_path / "长录屏.wav"
    with wave.open(str(path), "wb") as w:
        w.setparams((1, 2, 16000, 0, "NONE", ""))
        w.writeframes(bytes(12*32000) + b"\x00\x40"*16000*11 + bytes(32000))
    calls = []

    def recognize(audio, **kw):
        calls.append(audio)
        return [SimpleNamespace(start=.25, end=4, text="abcdefgh")], None

    e = engine.LocalWhisper()
    monkeypatch.setattr(e, "_load", lambda: SimpleNamespace(transcribe=recognize))
    out = e.repair([cue(12, 23)], path)
    assert len(calls) == 1 and len(calls[0]) == 11*16000
    assert (calls[0] == .5).all()
    assert out == [cue(12.25, 16, "abcdefgh")]


def test_no_repeat_after_other_cue_improves(monkeypatch):
    e = engine.LocalWhisper()
    monkeypatch.setattr(e, "_load", lambda: None)
    calls = []

    def part(model, wav, c, language):
        calls.append(c["start"])
        return [] if not c["start"] else [cue(12, 24, "abcdefgh")]

    monkeypatch.setattr(e, "_clip", part)
    e.repair([cue(0, 12), cue(12, 24)], "x.wav")
    assert calls == [0, 12]


def test_failed_slice_visible(monkeypatch):
    e = engine.LocalWhisper()
    monkeypatch.setattr(e, "_load", lambda: None)
    e.repair([cue(0, 12)], slicer=lambda a,b: None)
    assert e.last_repair["failed"] == 1


def test_batch_queue_shape(monkeypatch):
    q = queue.PriorityQueue()
    monkeypatch.setattr(app, "Q", q)
    monkeypatch.setattr(app, "WAITING", set())
    result = asyncio.run(app.api_job_batch({"urls": ["https://example.org/1", "https://example.org/2"]}))
    assert q.qsize() == 2
    assert [q.get()[2]["jid"] for i in range(2)] == result["ids"]


def test_reopen_ignores_stale_cancel_and_progress(monkeypatch):
    monkeypatch.setattr(app, "enqueue", lambda *a, **kw: None)
    j = store.create(status="cancelled", run=99, media="m", duration=40)
    jid = j["id"]
    (store.job_dir(jid) / "m").touch()
    asyncio.run(app.api_transcribe(jid, dict(start=2,end=20,language="en")))
    assert not app._write_progress(jid, 99, progress=.8)
    assert store.load(jid)["request"]["start"] == 2
    with pytest.raises(app.HTTPException):
        asyncio.run(app.api_transcribe(jid, {}))


def test_missing_media(monkeypatch):
    monkeypatch.setattr(app, "enqueue", lambda *a, **kw: None)
    j = store.create(status="failed")
    with pytest.raises(app.HTTPException):
        asyncio.run(app.api_transcribe(j["id"], {}))


def test_recovery_preserves_intent(monkeypatch):
    req = dict(start=8, end=20, language="en")
    jobs = [store.create(status="transcribing",media="m",cues=[cue(1,2)],request=r) for r in (None,req)]
    for j in jobs:
        (store.job_dir(j["id"])/"m").touch()
    calls = []
    monkeypatch.setattr(store,"list_jobs",lambda **kw: jobs)
    monkeypatch.setattr(app,"enqueue",lambda k,j,**kw:calls.append((j,kw)))
    app._recover_stuck()
    assert store.load(jobs[0]["id"])["status"] == "failed"
    assert len(calls)==1 and calls[0][1]["start"]==8 and calls[0][1]["language"]=="en"


def test_unsafe_url():
    assert downloader.detect("httpjunk") == "bad"
    assert downloader.detect("https://example.org/bilibili.com") == "unknown"


def test_replace_retry(monkeypatch):
    old = store.os.replace
    tried = []
    def replace(a,b):
        if not tried:
            tried.append(True)
            raise PermissionError()
        old(a,b)
    monkeypatch.setattr(store.os, "replace", replace)
    assert store.create(status="ready")["status"] == "ready"


def test_cli_signature(monkeypatch,tmp_path):
    import batch
    def transcribe(path,language,on_progress):
        return [cue(0,1)]
    monkeypatch.setattr(engine,"get_engine",lambda:SimpleNamespace(transcribe=transcribe))
    assert batch.transcribe(tmp_path/"test.wav")==[cue(0,1)]


def test_do_not_purge_active(monkeypatch,tmp_path):
    monkeypatch.setattr(store,"JOBS",tmp_path)
    j = store.create(status="queued",created=1)
    store.purge_older_than(1)
    assert store.load(j["id"]) is not None

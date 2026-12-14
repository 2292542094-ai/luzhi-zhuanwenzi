import asyncio
import threading
from types import SimpleNamespace

import app
import engine
import netdisk
import pytest
import store


def test_range_server_ignores_initial_range(monkeypatch,tmp_path):
    response = SimpleNamespace(status_code=200, headers={}, iter_content=lambda n:[b"abc"], close=lambda:None)
    monkeypatch.setattr(netdisk, "_session", lambda *a: SimpleNamespace(get=lambda *a,**kw:response))
    p = tmp_path / "sample"
    assert netdisk._stream("fake", p, ranged=True) == p
    assert p.read_bytes() == b"abc"


def test_shortcut_low_coverage_keeps_empty_fallback(monkeypatch):
    e = engine.LocalWhisper()
    calls = []
    def fake(*args,**kw):
        calls.append(kw)
        return [] if len(calls)==1 else [dict(start=0,end=5,text="ok")]
    monkeypatch.setattr(e,"_run",fake)
    assert e.transcribe("fake.wav",duration=1800,retry_sparse=False)
    assert len(calls)==2


def setup_fake(monkeypatch):
    monkeypatch.setattr(app.media,"extract_wav",lambda *args,**kw:None)
    monkeypatch.setattr(app.media,"probe",lambda p:dict(duration=20))
    monkeypatch.setattr(app.library,"add_doc",lambda *a:1)


def wait_worker():
    done = threading.Event()
    def wait():
        app.Q.join()
        done.set()
    threading.Thread(target=wait,daemon=True).start()
    assert done.wait(5)


def test_batch_two_jobs_done_with_visible_repair_error(monkeypatch):
    setup_fake(monkeypatch)
    def download(url,d,*a,**kw):
        p=d/"fake.mp4"
        p.touch()
        return p,"test"
    monkeypatch.setattr(app.downloader,"download",download)
    monkeypatch.setattr(app,"prepare_play",lambda *a:("fake.mp4",dict(duration=20,has_video=True)))
    fake = SimpleNamespace(transcribe=lambda *a,**kw:[dict(start=0,end=12,text="x")],
                           repair=lambda cues,*a,**kw:cues,last_repair=dict(failed=1))
    monkeypatch.setattr(engine,"get_engine",lambda:fake)
    result=asyncio.run(app.api_job_batch(dict(urls=["https://example.org/1","https://example.org/2"])))
    wait_worker()
    for jid in result["ids"]:
        job=store.load(jid)
        assert job["status"]=="done" and "失败" in job["message"]
        assert job["indexed"] and "repair" in job["timings"]


def test_stop_reopen_before_old_engine_returns(monkeypatch):
    setup_fake(monkeypatch)
    started=threading.Event()
    release=threading.Event()
    calls=[]
    def transcribe(wav,language,on_progress,**kw):
        calls.append(language)
        if len(calls)==1:
            started.set()
            assert release.wait(5)
            on_progress(.7)
        return [dict(start=0,end=1,text="second")]
    monkeypatch.setattr(engine,"get_engine",lambda:SimpleNamespace(transcribe=transcribe,name='test'))
    jid=store.create(status="ready",media="x.mp4",duration=20)["id"]
    (store.job_dir(jid)/"x.mp4").touch()
    try:
        asyncio.run(app.api_transcribe(jid,{}))
        assert started.wait(3)
        asyncio.run(app.api_cancel(jid))
        asyncio.run(app.api_transcribe(jid,dict(language="en")))
        assert asyncio.run(app.api_health())["draining"]
    finally:
        release.set()
    wait_worker()
    assert calls==["zh","en"]
    assert store.load(jid)["status"]=="done"



def test_empty_retranscription_preserves_prior_text(monkeypatch):
    setup_fake(monkeypatch)
    monkeypatch.setattr(engine,"get_engine",lambda:SimpleNamespace(transcribe=lambda *a,**kw: []))
    old=[dict(start=0,end=2,text="original")]
    jid=store.create(status="done",media="x.mp4",duration=20,cues=old)["id"]
    (store.job_dir(jid)/"x.mp4").touch()
    asyncio.run(app.api_transcribe(jid,{}))
    wait_worker()
    assert store.load(jid)["cues"]==old
    assert store.load(jid)["status"]=="failed"


def test_test_database_is_isolated():
    from pathlib import Path
    assert Path(app.library.DB_PATH).is_relative_to(store.DATA)


def test_no_redundant_empty_fallback_auto(monkeypatch):
    e = engine.LocalWhisper()
    calls = []
    monkeypatch.setattr(e,"_run",lambda *a,**kw:calls.append(kw) or [])
    e.transcribe("fake.wav",language="",duration=10)
    assert len(calls) == 2

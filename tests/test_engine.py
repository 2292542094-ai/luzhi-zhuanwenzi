"""识别引擎的降级策略：句数为 0 就换参数再试。

不打模型，用假引擎验证「什么时候重试、重试几次、最后返回什么」。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import engine  # noqa: E402


class FakeModel(engine.LocalWhisper):
    """只在指定参数下出结果，用来模拟 VAD 把唱歌当静音。"""

    def __init__(self, ok):
        super().__init__(model="small", threads=1)
        self.ok = ok
        self.calls = []

    def _run(self, wav, language=None, vad_filter=True, on_progress=None):
        self.calls.append({"language": language, "vad_filter": vad_filter})
        if self.ok(language, vad_filter):
            return [{"start": 0.0, "end": 1.0, "text": "ok"}]
        return []


def test_uses_first_attempt_when_it_works():
    e = FakeModel(lambda lang, vad: vad)
    cues = e.transcribe("x.wav", language="zh")
    assert cues and len(e.calls) == 1
    assert e.calls[0] == {"language": "zh", "vad_filter": True}


class ChoppyModel(FakeModel):
    """覆盖满、但有几处吞字段（长句只有几个字）——真实直播就是这种。"""

    def _run(self, wav, language=None, vad_filter=True, on_progress=None):
        self.calls.append({"language": language, "vad_filter": vad_filter})
        if not vad_filter:
            return []
        return [{"start": 0.0, "end": 12.0, "text": "嗯"},
                {"start": 12.0, "end": 24.0, "text": "啊"},
                {"start": 24.0, "end": 36.0, "text": "呀"}]


def test_does_not_redo_whole_file_just_because_of_choppy_cues():
    """吞字段由 repair 单独重听，不该为它把整片重转 2 遍（那会慢 3 倍）。"""
    e = ChoppyModel(lambda lang, vad: vad)
    cues = e.transcribe("x.wav", language="zh", duration=36.0)
    assert len(e.calls) == 1, f"整片被重跑了 {len(e.calls)} 遍"
    assert len(cues) == 3


def test_falls_back_when_vad_swallows_everything():
    e = FakeModel(lambda lang, vad: not vad)          # 只有关掉 VAD 才说话
    cues = e.transcribe("x.wav", language="zh")
    assert len(cues) == 1
    assert e.calls == [{"language": "zh", "vad_filter": True},
                       {"language": "zh", "vad_filter": False}]


def test_falls_back_to_auto_language_last():
    e = FakeModel(lambda lang, vad: lang is None and not vad)
    cues = e.transcribe("x.wav", language="zh")
    assert len(cues) == 1
    assert [c["language"] for c in e.calls] == ["zh", "zh", None]


def test_returns_empty_when_all_attempts_fail():
    e = FakeModel(lambda lang, vad: False)
    assert e.transcribe("x.wav", language="zh") == []
    assert len(e.calls) == 3

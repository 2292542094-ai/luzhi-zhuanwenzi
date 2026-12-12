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

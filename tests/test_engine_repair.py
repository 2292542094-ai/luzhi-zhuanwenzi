"""整段次数与局部修补的回归测试（工单 DSH-20261214-01-R1 第 2 节）。

不打模型：用假引擎记录「整片跑了几遍、局部重听了哪些区间、每轮收益」，
断言落在返回的 cues 和记录下来的调用上。
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import engine  # noqa: E402


def cue(start, end, text):
    return {"start": float(start), "end": float(end), "text": text}


class Recorder(engine.LocalWhisper):
    """假引擎：整片/局部都按预设返回，同时记下每次请求。"""

    def __init__(self, full, clip=None, clip_file=None):
        super().__init__(model="small", threads=1)
        self.full = list(full)
        self.clip_fn = clip or (lambda c: [])
        self.clip_file_fn = clip_file or {}
        self.full_calls = []
        self.clip_calls = []

    def _load(self, *args, **kwargs):
        return "fake-model"

    def _run(self, wav, language=None, vad_filter=True, on_progress=None):
        self.full_calls.append({"language": language, "vad_filter": vad_filter})
        return [dict(c) for c in self.full]

    def _clip(self, model, wav, c, language):
        self.clip_calls.append((c["start"], c["end"]))
        return [dict(x) for x in self.clip_fn(c)]

    def _clip_file(self, model, path, offset, limit, language):
        return [dict(x) for x in self.clip_file_fn[(offset, limit)]]


EIGHT = "这是一句话共八字"          # 8 个字


def test_eight_char_segments_run_once_without_local_repair():
    """36 秒三段、每段 12 秒 8 个字：整片只跑一遍，也不补。"""
    segs = [cue(0, 12, EIGHT), cue(12, 24, EIGHT), cue(24, 36, EIGHT)]
    e = Recorder(segs)
    out = e.transcribe("x.wav", language="zh", duration=36.0)
    sliced = []
    out = e.repair(out, wav="x.wav", slicer=lambda s, en: sliced.append((s, en)) or None)

    assert len(e.full_calls) == 1, f"整片跑了 {len(e.full_calls)} 遍"
    assert sliced == [], f"不该补，却切了 {sliced}"
    assert [c["text"] for c in out] == [EIGHT] * 3


def test_one_char_segments_trigger_local_repair_and_report_coverage():
    """每段 1 个字：整片仍只跑一遍，局部请求另算，覆盖时长要报得出来。"""
    segs = [cue(0, 12, "嗯"), cue(12, 24, "啊"), cue(24, 36, "呀")]

    def clip(c):
        a = c["start"]
        return [cue(a, a + 6, "这是五个字"), cue(a + 6, a + 12, "另五个字呀")]

    e = Recorder(segs, clip=clip)
    out = e.transcribe("x.wav", language="zh", duration=36.0)
    out = e.repair(out, wav="x.wav")

    assert len(e.full_calls) == 1, f"整片跑了 {len(e.full_calls)} 遍"
    assert e.clip_calls == [(0.0, 12.0), (12.0, 24.0), (24.0, 36.0)]
    local_cover = sum(b - a for a, b in e.clip_calls)
    assert local_cover == pytest.approx(36.0), "局部重听覆盖时长要和可疑段对得上"
    assert len(out) == 6
    assert [c["start"] for c in out] == sorted(c["start"] for c in out)
    assert all(0 <= c["start"] < c["end"] <= 36.0 for c in out)


def test_low_coverage_retries_all_attempts_and_silence_returns_empty():
    """100 秒里只有前 36 秒有字：覆盖率 0.36 不够，三组参数都会试（真漏句别吞掉）。"""
    part = [cue(0, 12, "开头有字"), cue(12, 24, "中间有字"), cue(24, 36, "还在说话")]
    e = Recorder(part)
    out = e.transcribe("x.wav", language="zh", duration=100.0)
    assert len(e.full_calls) == 3, "低覆盖时不该只跑一遍就交差"
    assert len(out) == 3

    silent = Recorder([])
    assert silent.transcribe("x.wav", language="zh", duration=100.0) == []
    assert len(silent.full_calls) == 3


def test_non_improving_extreme_cue_does_not_hide_plain_suspects():
    """35 秒只有 8 个字：重听也拆不出更多字，但后面的普通可疑句不能被它挡住。"""
    extreme = cue(0, 35, EIGHT)
    plain = cue(35, 47, "嗯")

    def clip(c):
        if c["start"] == 0:
            return [cue(0, 35, EIGHT)]           # 极长句重听没有改善
        return [cue(35, 41, "这是五个字"), cue(41, 47, "另五个字呀")]

    e = Recorder([extreme, plain], clip=clip)
    out = e.repair([dict(extreme), dict(plain)], wav="x.wav")

    assert "嗯" not in [c["text"] for c in out], "普通可疑句被极长句挡住了，没修"


def test_slicer_exception_keeps_other_repairs_and_is_visible(capsys):
    """切片接口对某一段炸了：别的段照样修，失败要看得出来。"""
    first = cue(0, 12, "嗯")
    second = cue(12, 24, "啊")

    def slicer(start, end):
        if start < 1:
            raise RuntimeError("切片接口炸了")
        return "part_%d.wav" % int(start)

    e = Recorder([], clip_file={(12.0, 24.0): [cue(12, 18, "这是五个字"),
                                              cue(18, 24, "另五个字呀")]})
    out = e.repair([dict(first), dict(second)], slicer=slicer)

    assert "啊" not in [c["text"] for c in out], "一段切片失败把整轮修补拖垮了"
    assert "失败" in capsys.readouterr().err, "失败要写在日志里，不能悄悄吞掉"

"""ffmpeg 参数拼装：不真跑 ffmpeg，只验证「该截的截了、该从哪开始从哪开始」。

出过的事故：只给 end 不给 start 时没加 -t，整片 3 小时都被送去识别。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import media  # noqa: E402


def _args_for(**kwargs):
    seen = {}

    def fake_run(args, timeout=7200, **kw):   # should_stop=... 也要能吃下
        seen["args"] = args

        class P:
            returncode = 0
            stdout = ""
            stderr = ""
        return P()

    orig = media._run
    media._run = fake_run
    try:
        media.extract_wav("src.mp4", "out.wav", **kwargs)
    finally:
        media._run = orig
    return seen["args"]


def test_end_only_still_trims():
    args = _args_for(start=None, end=60)
    assert "-t" in args
    assert args[args.index("-t") + 1] == "60.000"
    assert "-ss" not in args


def test_start_zero_is_same_as_none():
    args = _args_for(start=0, end=60)
    assert args[args.index("-t") + 1] == "60.000"


def test_range_uses_duration_between_start_and_end():
    args = _args_for(start=30, end=90)
    assert args[args.index("-ss") + 1] == "30.000"
    assert args[args.index("-t") + 1] == "60.000"


def test_no_end_means_whole_file():
    args = _args_for(start=None, end=None)
    assert "-t" not in args
    assert "-ss" not in args

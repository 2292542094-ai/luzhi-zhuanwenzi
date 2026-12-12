"""media 的纯函数部分：后缀选择、封面图不算视频、切片参数。

出过的事故：
- flac 里带了封面图（attached_pic），被判成「有视频」，preview.mp4 转出 0 字节；
- 纯音频切片按 mp4 落盘，ffmpeg 直接报错 500。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import media  # noqa: E402

# ---------------------------------------------------------------- 后缀

def test_clip_suffix_video():
    assert media.clip_suffix(True) == ".mp4"


def test_clip_suffix_audio_only():
    assert media.clip_suffix(False) == ".m4a"


# ---------------------------------------------------------------- 切片参数

def _clip_args(suffix=".mp4"):
    seen = {}

    def fake_run(args, timeout=7200):
        seen["args"] = args

        class P:
            returncode = 0
            stdout = ""
            stderr = ""
        return P()

    orig_run, orig_probe = media._run, media.probe
    media._run = fake_run
    media.probe = lambda p: {"has_video": False, "height": 0, "vcodec": None,
                             "acodec": "flac", "duration": 10.0}
    try:
        media.make_clip("src.flac", "out" + suffix, 1.0, 6.0)
    finally:
        media._run, media.probe = orig_run, orig_probe
    return seen["args"]


def test_audio_only_clip_drops_fake_video_stream():
    args = _clip_args(".m4a")
    assert "-vn" in args, "纯音频切片必须丢封面图那条伪视频流"
    assert "libx264" not in args
    assert args[args.index("-t") + 1] == "5.000"


def test_audio_only_clip_keeps_faststart():
    args = _clip_args(".m4a")
    assert "+faststart" in args

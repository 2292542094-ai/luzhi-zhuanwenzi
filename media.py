"""ffmpeg / ffprobe 封装。默认用 PATH 上的 ffmpeg，可用环境变量覆盖。"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

FFMPEG = os.environ.get("ASR_FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("ASR_FFPROBE", "ffprobe")


class MediaError(RuntimeError):
    pass


def _run(args: list[str], timeout: int = 7200, should_stop=None) -> subprocess.CompletedProcess:
    """跑 ffmpeg；给了 should_stop 就边跑边看，用户点停止能立刻杀掉进程，不用等它跑完。"""
    if should_stop is None:
        p = subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=timeout)
        if p.returncode != 0:
            raise MediaError((p.stderr or p.stdout or "ffmpeg failed")[-500:])
        return p
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                            text=True, errors="replace")
    deadline = time.monotonic() + timeout
    try:
        while True:
            if should_stop():
                raise MediaError("已停止")
            if time.monotonic() >= deadline:
                raise MediaError("ffmpeg 超时")
            try:
                _, err = proc.communicate(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                continue
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    if proc.returncode != 0:
        raise MediaError(err[-500:] or "ffmpeg failed")
    return subprocess.CompletedProcess(args, 0, "", err)


def probe(path: str | Path) -> dict:
    """返回 {duration, has_video, vcodec, acodec, width, height}。"""
    p = subprocess.run(
        [FFPROBE, "-v", "error", "-print_format", "json",
         "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True, errors="replace", timeout=60,
    )
    if p.returncode != 0:
        raise MediaError((p.stderr or "ffprobe failed")[-300:])
    data = json.loads(p.stdout or "{}")
    streams = data.get("streams") or []

    def _is_pic(s: dict) -> bool:
        """封面图也算 video 流（mjpeg/png + attached_pic），不能当成真视频。"""
        if (s.get("disposition") or {}).get("attached_pic"):
            return True
        return s.get("codec_name") in ("mjpeg", "png", "bmp", "gif") and not s.get("avg_frame_rate")

    v = next((s for s in streams
              if s.get("codec_type") == "video" and not _is_pic(s)), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    dur = 0.0
    try:
        dur = float((data.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        dur = 0.0
    if dur <= 0 and v:
        try:
            dur = float(v.get("duration") or 0)
        except (TypeError, ValueError):
            dur = 0.0
    return {
        "duration": dur,
        "has_video": v is not None,
        "vcodec": (v or {}).get("codec_name"),
        "acodec": (a or {}).get("codec_name"),
        "width": int((v or {}).get("width") or 0),
        "height": int((v or {}).get("height") or 0),
    }


def extract_wav(src: str | Path, dst: str | Path,
                start: float | None = None, end: float | None = None,
                should_stop=None) -> Path:
    """抽 16k 单声道 wav。给了 start/end 就只抽这一段（省时间）。"""
    dst = Path(dst)
    base = float(start or 0)
    args = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error"]
    if base > 0:
        args += ["-ss", f"{base:.3f}"]
    args += ["-i", str(src)]
    # 只给了 end（从头截到 end）也要截，不然整片都会转
    if end is not None and float(end) > base:
        args += ["-t", f"{float(end) - base:.3f}"]
    args += ["-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(dst)]
    _run(args, should_stop=should_stop)
    return dst


def clip_suffix(has_video: bool) -> str:
    """切片落地用什么后缀：有画面就 mp4，纯音频就 m4a（手机都能放）。"""
    return ".mp4" if has_video else ".m4a"


def make_clip(src: str | Path, dst: str | Path, start: float, end: float) -> Path:
    """切一段并重编码，保证起点精确、手机能播。"""
    dst = Path(dst)
    dur = max(0.3, end - start)
    info = probe(src)
    args = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
            "-ss", f"{start:.3f}", "-i", str(src), "-t", f"{dur:.3f}"]
    if info["has_video"]:
        # 偶数高度，避免某些编码器报错；最长边限制 720 省 CPU
        h = info["height"] or 720
        scale = "scale='min(720,iw)':-2" if h >= 720 else "scale=iw:-2"
        args += ["-vf", scale, "-c:v", "libx264", "-preset", "veryfast",
                 "-crf", "23", "-pix_fmt", "yuv420p"]
    else:
        # 纯音频源：丢掉「封面图」那条伪视频流，只编音频
        args += ["-vn"]
    args += ["-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(dst)]
    _run(args)
    return dst


def to_m4a(src: str | Path, dst: str | Path) -> Path:
    """纯音频（flac/wav 等 iPhone 放不了、体积大）转成 m4a。"""
    dst = Path(dst)
    args = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-i", str(src),
            "-vn", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(dst)]
    _run(args)
    return dst


def to_h264(src: str | Path, dst: str | Path, max_height: int = 720) -> Path:
    """把 hevc 之类的源转成浏览器都能播的 h264。"""
    dst = Path(dst)
    args = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-i", str(src),
            "-vf", f"scale=-2:'min({max_height},ih)'",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "26",
            "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(dst)]
    _run(args)
    return dst

"""纯逻辑单测：时间格式、SRT、Word 导出、时间戳偏移、链接识别。"""
import inspect
import io
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app  # noqa: E402
import downloader  # noqa: E402

JOB = {
    "title": "测试录屏",
    "source": "https://example.com/a.mp4",
    "duration": 3725.0,
    "cues": [
        {"start": 0.5, "end": 3.2, "text": "第一句话。"},
        {"start": 3661.0, "end": 3663.5, "text": "第二句话。"},
    ],
}


def test_fmt_ts():
    assert app.fmt_ts(0) == "00:00"
    assert app.fmt_ts(65) == "01:05"
    assert app.fmt_ts(3725) == "01:02:05"


def test_shift_cues_offsets_to_whole_video():
    cues = [{"start": 1.0, "end": 2.5, "text": "a"},
            {"start": 60.0, "end": 61.0, "text": "b"}]
    out = app.shift_cues(cues, 300.0)
    assert out[0]["start"] == 301.0 and out[0]["end"] == 302.5
    assert out[1]["start"] == 360.0
    assert out[0]["text"] == "a"


def test_build_srt_format():
    srt = app.build_srt(JOB)
    assert srt.startswith("1\n00:00:00,500 --> 00:00:03,200\n第一句话。")
    assert "00:00:00" in srt and "01:01:01,000" in srt


def test_build_txt_has_timestamps():
    txt = app.build_txt(JOB)
    assert "[00:00] 第一句话。" in txt
    assert "测试录屏" in txt


def test_build_docx_readable():
    from docx import Document

    data = app.build_docx(JOB)
    assert len(data) > 5000
    doc = Document(io.BytesIO(data))
    text = "\n".join(p.text for p in doc.paragraphs)
    assert "测试录屏" in text
    assert "第一句话。" in text
    assert "1:02:05" in text


def test_detect_links():
    assert downloader.detect("https://www.bilibili.com/video/BV1xx411c7mD") == "bilibili"
    assert downloader.detect("https://b23.tv/abc") == "bilibili"
    assert downloader.detect("https://cdn.example.com/a.mp4?x=1") == "direct"
    assert downloader.detect("https://pan.baidu.com/s/1abc") == "netdisk"
    assert downloader.detect("hello") == "bad"


def test_douyin_is_no_longer_supported():
    """抖音支持已砍掉：链接不再被认成抖音，解析那套代码也不该留在下载器里。"""
    assert downloader.detect("https://v.douyin.com/abc/") == "unknown"
    assert not hasattr(downloader, "parse_douyin_html")
    assert "douyin" not in inspect.getsource(downloader).lower()


def test_find_bvid_from_various_urls():
    bv = downloader.find_bvid
    assert bv("https://www.bilibili.com/video/BV1GJ411x7h7") == "BV1GJ411x7h7"
    assert bv("https://www.bilibili.com/video/BV1GJ411x7h7?p=1&t=3") == "BV1GJ411x7h7"
    assert bv("https://player.bilibili.com/player.html?bvid=BV1ab411c7de") == "BV1ab411c7de"
    with pytest.raises(downloader.DownloadError):
        bv("https://example.com/whatever")

"""批量转写 + 入库 + 导 Word。

用法（在成品目录下，用 _venv 的 python 跑）：

    python batch.py urls.txt            # 一行一个链接（B站单条/合集/多P/收藏夹都行）
    python batch.py 合集链接 另外一条链接
    python batch.py --dir D:\\录屏      # 本机文件夹里的视频/音频

已是同一来源的会跳过，可随时中断重跑。转写完的文字稿进字幕库（data\\library.db），
同时在 data\\导出\\ 里留一份 .docx。
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).parent
DATA = Path(os.environ.get("ASR_DATA", str(HERE / "data")))
AUDIO = DATA / "audio"
EXPORT = DATA / "导出"
for _d in (AUDIO, EXPORT):
    _d.mkdir(parents=True, exist_ok=True)

import docx_out  # noqa: E402
import library  # noqa: E402

VIDEO_EXT = {".mp4", ".flv", ".mkv", ".mov", ".avi", ".wmv", ".ts", ".m4v",
             ".mp3", ".m4a", ".wav", ".aac", ".flac", ".ogg", ".opus"}


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def ytdlp(args: list[str]) -> subprocess.CompletedProcess:
    base = [sys.executable, "-m", "yt_dlp"]
    try:
        return subprocess.run(base + args, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=3600)
    except FileNotFoundError:
        return subprocess.run(["yt-dlp"] + args, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=3600)


def expand(url: str) -> list[dict]:
    """把一个链接展开成 [{url,title,duration}]；合集/多P/收藏夹会展开成多条。"""
    import downloader

    if downloader.detect(url) == "bilibili":            # 多 P 视频按分段展开
        pages = downloader.bili_pages(url)
        if len(pages) > 1:
            return [{"url": downloader.with_p(url, pg["p"]), "title": pg["title"],
                     "duration": pg["duration"]} for pg in pages]
    r = ytdlp(["--flat-playlist", "--dump-single-json", "--no-warnings", url])
    if r.returncode != 0 or not r.stdout.strip():
        # 不是合集，当成单条
        return [{"url": url, "title": "", "duration": 0}]
    import json

    try:
        info = json.loads(r.stdout)
    except Exception:
        return [{"url": url, "title": "", "duration": 0}]
    entries = info.get("entries") or []
    if not entries:
        return [{"url": url, "title": info.get("title") or "", "duration": info.get("duration") or 0}]
    out = []
    for e in entries:
        u = e.get("url") or e.get("webpage_url") or ""
        if u and not u.startswith("http"):
            u = info.get("webpage_url", url).split("?")[0] + u  # 兜底
        out.append({"url": u or url, "title": e.get("title") or "", "duration": e.get("duration") or 0})
    return out


def download(url: str) -> tuple[Path, str, float]:
    """下音频（不转码，whisper 能直接读 m4a/webm）。返回 (路径, 标题, 时长)。"""
    import json

    key = re.sub(r"[^\w\-]", "_", url)[-60:]
    target = AUDIO / key
    if target.with_suffix(".m4a").exists():
        p = target.with_suffix(".m4a")
        return p, p.stem, 0.0
    meta = ytdlp(["--no-playlist", "--dump-single-json", "--no-warnings", url])
    title, duration = "", 0.0
    if meta.returncode == 0 and meta.stdout.strip():
        try:
            info = json.loads(meta.stdout)
            title = info.get("title") or ""
            duration = float(info.get("duration") or 0)
        except Exception:
            pass
    r = ytdlp(["--no-playlist", "-f", "bestaudio/best", "-o", str(target) + ".%(ext)s",
               "--no-warnings", "--no-progress", url])
    if r.returncode != 0:
        raise RuntimeError((r.stderr or "")[-300:])
    found = sorted(AUDIO.glob(key + ".*"), key=lambda p: p.stat().st_size, reverse=True)
    if not found:
        raise RuntimeError("下载完没找到文件")
    return found[0], title or found[0].stem, duration


def transcribe(path: Path) -> list[dict]:
    import engine

    eng = engine.get_engine()
    cues: list[dict] = []
    t0 = time.time()
    for seg in eng.transcribe(str(path), language="zh", on_progress=lambda p: None):
        cues.append({"start": seg["start"], "end": seg["end"], "text": seg["text"].strip()})
        if len(cues) % 50 == 0:
            log(f"    ...{len(cues)} 句 / 已到 {docx_out.fmt_ts(seg['end'])}")
    log(f"    转写完成 {len(cues)} 句，用时 {int(time.time()-t0)} 秒")
    return [c for c in cues if c["text"]]


def do_one(url: str, title: str = "") -> None:
    if library.has_source(url):
        log(f"跳过（已入库）：{title or url}")
        return
    log(f"下载中：{title or url}")
    path, real_title, duration = download(url)
    log(f"转写中：{real_title}（{docx_out.fmt_ts(duration)}）")
    cues = transcribe(path)
    if not cues:
        log("  [!] 没识别出文字，跳过入库")
        return
    doc_id = library.add_doc(real_title, url, duration or (cues[-1]["end"] if cues else 0), cues)
    base = re.sub(r"[^\w\u4e00-\u9fa5\-]", "_", real_title)[:60] or f"文字稿_{doc_id}"
    (EXPORT / f"{base}.docx").write_bytes(
        docx_out.build_docx({"title": real_title, "source": url,
                             "duration": duration, "cues": cues})
    )
    log(f"  入库 #{doc_id}，Word 已存：{EXPORT / (base + '.docx')}")


def main() -> None:
    ap = argparse.ArgumentParser(description="批量转写并入库")
    ap.add_argument("urls", nargs="*", help="链接，或含链接的 txt 文件")
    ap.add_argument("--dir", help="本机文件夹（视频/音频）")
    args = ap.parse_args()

    targets: list[dict] = []
    for a in args.urls:
        if a.lower().endswith(".txt") and Path(a).exists():
            for line in Path(a).read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    targets.append({"url": line, "title": ""})
        else:
            targets.append({"url": a, "title": ""})
    if args.dir:
        for p in sorted(Path(args.dir).iterdir()):
            if p.suffix.lower() in VIDEO_EXT:
                targets.append({"url": "file:///" + str(p).replace("\\", "/"), "title": p.stem})

    if not targets:
        print(__doc__)
        return

    flat: list[dict] = []
    for t in targets:
        if t["url"].startswith("file:///"):
            flat.append(t)
            continue
        log(f"解析：{t['url']}")
        try:
            flat.extend(expand(t["url"]))
        except Exception as e:
            log(f"  展开失败，按单条处理：{e!r}")
            flat.append(t)
    log(f"共 {len(flat)} 条待处理")

    ok = fail = 0
    for i, t in enumerate(flat, 1):
        log(f"[{i}/{len(flat)}] {t.get('title') or t['url']}")
        try:
            if t["url"].startswith("file:///"):
                p = Path(t["url"][8:])
                if library.has_source(str(p)):
                    log("  跳过（已入库）")
                    continue
                cues = transcribe(p)
                if cues:
                    library.add_doc(p.stem, str(p), cues[-1]["end"], cues)
                ok += 1
            else:
                do_one(t["url"], t.get("title") or "")
                ok += 1
        except Exception as e:
            fail += 1
            log(f"  [x] 失败：{e!r}")
    log(f"完成：成功 {ok}，失败 {fail}。统计 {library.stats()}")


if __name__ == "__main__":
    main()

"""把识别模型下到本地（只下一次，断了能接着下）。

为什么不用 huggingface_hub 自动下：
  hf 官方镜像传 3GB 大文件经常断流，报 WinError 10061，用户看到的就是这个错。
  这里改成 ModelScope 优先（实测快 5 倍），断了从断点续传，hf-mirror 兜底。

用法：
    python 下模型.py            # 按 ASR_MODEL 下，默认 large-v3
    python 下模型.py medium     # 指定模型
产物：
    <ASR_MODEL_DIR>/<模型名>/model.bin 等文件（扁平目录，引擎直接读，不走缓存）
"""
from __future__ import annotations

import os
import sys
import time
import urllib.request
from pathlib import Path

# (用途, 候选文件名, 必须有?)  不同模型的词表文件名不一样：large-v3 是 vocabulary.json，
# tiny/small 是 vocabulary.txt；preprocessor_config.json 有的模型没有。
SLOTS = (
    ("config", ("config.json",), True),
    ("preprocessor", ("preprocessor_config.json",), False),
    ("tokenizer", ("tokenizer.json",), True),
    ("vocab", ("vocabulary.json", "vocabulary.txt"), True),
    ("weights", ("model.bin",), True),
)

# (名字, 地址模板)；模板里的 {repo} {file} 会被替换
SOURCES = (
    ("ModelScope", "https://www.modelscope.cn/models/{repo}/resolve/master/{file}"),
    ("hf-mirror", "https://hf-mirror.com/{repo}/resolve/main/{file}"),
)

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
CHUNK = 1 << 20            # 1MB
RETRY = 6


def _total_size(url: str) -> int:
    """问一下服务端这个文件多大（取 Content-Range 的 total）。"""
    req = urllib.request.Request(url, headers={**UA, "Range": "bytes=0-0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        cr = r.headers.get("Content-Range") or ""
        if "/" in cr:
            return int(cr.rsplit("/", 1)[1])
        return int(r.headers.get("Content-Length") or 0)


def _download(url: str, dst: Path, expected: int) -> bool:
    """断点续传到 dst；成功后大小必须等于 expected。"""
    part = dst.with_suffix(dst.suffix + ".part")
    for attempt in range(1, RETRY + 1):
        have = part.stat().st_size if part.is_file() else 0
        if expected and have == expected:
            break
        if expected and have > expected:      # 上次写坏了，重来
            part.unlink(missing_ok=True)
            have = 0
        headers = {**UA, "Range": "bytes=%d-" % have}
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as r:
                mode = "ab" if have and r.status == 206 else "wb"
                if mode == "wb":
                    have = 0
                t0 = time.time()
                last = 0.0
                with open(part, mode) as f:
                    while True:
                        buf = r.read(CHUNK)
                        if not buf:
                            break
                        f.write(buf)
                        have += len(buf)
                        now = time.time()
                        if now - last > 5:
                            last = now
                            speed = have / max(now - t0, 0.001) / 1048576 if have else 0
                            pct = (have / expected * 100) if expected else 0
                            print("    %5.1f%%  %6.1f/%.1f MB  %.1f MB/s" % (
                                pct, have / 1048576, expected / 1048576, speed), flush=True)
        except Exception as e:                # noqa: BLE001
            print("    第 %d 次中断：%s" % (attempt, str(e)[:100]), flush=True)
            time.sleep(2 * attempt)
            continue
        if not expected or have == expected:
            break
    if expected and part.is_file() and part.stat().st_size == expected:
        part.replace(dst)
        return True
    if not expected and part.is_file() and part.stat().st_size > 0:
        part.replace(dst)
        return True
    return False


def main() -> int:
    size = sys.argv[1] if len(sys.argv) > 1 else (os.environ.get("ASR_MODEL") or "large-v3")
    root = Path(os.environ.get("ASR_MODEL_DIR") or (Path(__file__).resolve().parent / "models"))
    dst_dir = root / size
    dst_dir.mkdir(parents=True, exist_ok=True)
    repo = "Systran/faster-whisper-%s" % size
    print("模型 %s → %s" % (size, dst_dir), flush=True)

    # 已经齐了就什么都不做（重复跑无副作用）
    missing = []
    for slot, names, need in SLOTS:
        if not any((dst_dir / n).is_file() for n in names):
            missing.append((slot, names, need))
    if not missing:
        print("已经齐了，不用下。", flush=True)
        return 0

    for slot, names, need in missing:
        done = False
        for name in names:
            for label, tpl in SOURCES:
                url = tpl.format(repo=repo, file=name)
                print("  %s ← %s" % (name, label), flush=True)
                try:
                    expected = _total_size(url)
                except Exception as e:        # noqa: BLE001
                    print("    连不上：%s" % str(e)[:80], flush=True)
                    continue
                print("    大小 %.1f MB" % (expected / 1048576), flush=True)
                if _download(url, dst_dir / name, expected):
                    done = True
                    break
                print("    这个源没下完，换下一个", flush=True)
            if done:
                break
        if not done:
            if not need:
                print("  - %s 这个模型没有，跳过（不影响转写）" % slot, flush=True)
                continue
            print("  [x] %s 下载失败：网络不稳就重跑一次本脚本，会接着下" % slot, flush=True)
            return 1

    print("模型下好了：%s" % dst_dir, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

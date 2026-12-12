"""装完依赖后跑一遍：把 faster-whisper 跟新版 av 对不上的那行改掉。

新版 av 的 av.open() 不再接受 metadata_errors 参数，faster-whisper 还在传，
结果就是一转写就报错。这个脚本把那句改成标准的 av.open(path, mode="r")。
跑几次都安全（已经改过就跳过）。
"""
import importlib.util
import re
import sys
from pathlib import Path

NEEDLE = "metadata_errors"


def main() -> int:
    spec = importlib.util.find_spec("faster_whisper")
    if not spec or not spec.submodule_search_locations:
        print("[fix] 没找到 faster_whisper，先跑 pip install -r requirements.txt")
        return 1
    audio = Path(list(spec.submodule_search_locations)[0]) / "audio.py"
    if not audio.is_file():
        print(f"[fix] 没找到 {audio}")
        return 1

    src = audio.read_text(encoding="utf-8")
    if NEEDLE not in src:
        print("[fix] 已经是好的，不用改")
        return 0

    # av.open(xxx, mode="r", metadata_errors="ignore")  ->  av.open(xxx, mode="r")
    new = re.sub(r'av\.open\(([^()]*?),\s*metadata_errors=[^()]*?\)',
                 r'av.open(\1)', src)
    if NEEDLE in new:
        new = re.sub(r',\s*metadata_errors\s*=\s*(["\'][^"\']*["\']|\w+)', "", src)
    if NEEDLE in new:
        print("[fix] 改不动，请手动打开这个文件删掉 metadata_errors:")
        print("      " + str(audio))
        return 1

    audio.write_text(new, encoding="utf-8")
    print(f"[fix] 已修好 {audio}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

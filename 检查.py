"""一键体检：跑完会告诉你哪儿没装好、哪儿没启动。

用法：双击「检查.cmd」，或者  python 检查.py
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
PORT = int(os.environ.get("ASR_PORT", "8766"))

ok_list, bad_list, tips = [], [], []


def ok(msg):
    ok_list.append(msg)
    print("  [OK]   " + msg)


def bad(msg, tip=""):
    bad_list.append(msg)
    print("  [!!]   " + msg)
    if tip:
        tips.append(tip)


def section(title):
    print("\n=== " + title + " ===")


def check_python():
    section("1. Python 版本")
    v = sys.version_info
    print("      " + sys.version.split()[0] + "  (" + sys.executable + ")")
    if v >= (3, 10):
        ok("Python 版本够用（需要 3.10 以上）")
    else:
        bad("Python 太旧：%s.%s" % (v[0], v[1]), "去 python.org 装 3.12，安装时勾 Add Python to PATH")


def check_venv():
    section("2. 独立环境 .venv")
    venv_py = HERE / ".venv" / "Scripts" / "python.exe"
    if venv_py.is_file():
        ok("找到 .venv（" + str(venv_py) + "）")
        return True
    print("      没有 .venv（如果是用别的 Python 环境装的，不影响使用）")
    return False


def check_deps():
    section("3. 依赖能不能导入")
    failed = []
    todo = [
        ("fastapi", "fastapi"),
        ("uvicorn", "uvicorn"),
        ("docx", "python-docx"),
        ("faster_whisper", "faster-whisper"),
        ("av", "av"),
        ("yt_dlp", "yt-dlp"),
    ]
    for mod, pipname in todo:
        try:
            m = __import__(mod)
            ver = getattr(m, "__version__", "")
            ok("%-16s %s" % (mod, ver))
        except Exception as e:
            failed.append(mod)
            bad("导入 %s 失败：%s" % (mod, str(e)[:60]), "重跑「装依赖.cmd」；还不行就把这行发我")
    return failed


def check_ffmpeg():
    section("4. ffmpeg（切片段、导出要用）")
    local = HERE / "tools" / "ffmpeg" / "bin" / "ffmpeg.exe"
    exe = str(local) if local.is_file() else shutil.which("ffmpeg")
    if not exe:
        bad("没找到 ffmpeg", "重跑「装依赖.cmd」，或手动把 ffmpeg 放进 tools\\ffmpeg\\bin")
        return
    try:
        out = subprocess.run([exe, "-version"], capture_output=True, text=True, timeout=20).stdout
        first = out.splitlines()[0] if out else ""
        ok(first[:70])
    except Exception as e:
        bad("ffmpeg 打不开：%s" % str(e)[:60], "重新下载 ffmpeg 覆盖 tools\\ffmpeg")


def check_models():
    section("5. 识别模型")
    mdir = HERE / "models"
    if not mdir.is_dir():
        print("      还没有 models 目录（双击「下模型.cmd」会下，正常）")
        return
    flat = [d for d in mdir.iterdir() if (d / "model.bin").is_file()]
    if flat:
        for d in flat:
            size = (d / "model.bin").stat().st_size / 1024 ** 3
            ok("模型已就绪：%s（%.1f GB）" % (d.name, size))
        return
    total = sum(f.stat().st_size for f in mdir.rglob("*") if f.is_file())
    if total > 100 * 1024 * 1024:
        print("      有旧版模型缓存 %.1f GB；双击「下模型.cmd」会整理成新版布局" % (total / 1024 ** 3))
    else:
        bad("模型还没下",
            "双击「下模型.cmd」下一遍（约 3GB，断了重跑会接着下）")


def check_port():
    section("6. 服务有没有在跑（端口 " + str(PORT) + "）")
    s = socket.socket()
    s.settimeout(2)
    try:
        s.connect(("127.0.0.1", PORT))
        ok("端口 %d 有人监听（服务起来了）" % PORT)
        listening = True
    except Exception:
        listening = False
        bad("端口 %d 没人监听：服务没启动" % PORT, "双击「启动.cmd」，那个黑窗口要一直开着")
    finally:
        s.close()
    if not listening:
        return
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/api/health" % PORT, timeout=5) as r:
            data = json.loads(r.read().decode("utf-8"))
        ok("健康检查通过：" + json.dumps(data, ensure_ascii=False))
    except Exception as e:
        bad("端口通但接口不通：%s" % str(e)[:60], "关掉黑窗口再双击「启动.cmd」重启一次")


def check_data():
    section("7. 数据和字幕库")
    db = HERE / "data" / "library.db"
    if db.is_file():
        size = db.stat().st_size
        ok("字幕库存在：%.1f MB" % (size / 1024 ** 2))
    else:
        print("      还没有字幕库（第一次转写成功后自动建，正常）")
    jobs = HERE / "data" / "jobs"
    if jobs.is_dir():
        n = len([d for d in jobs.iterdir() if d.is_dir()])
        print("      历史任务：%d 个" % n)


def main():
    print("录屏转文字 · 一键体检")
    print("目录：" + str(HERE))
    check_python()
    has_venv = check_venv()
    failed_deps = check_deps()
    if not has_venv and failed_deps:
        bad("没有 .venv，同时有依赖导入失败", "双击「装依赖.cmd」跑一遍（它会建 .venv 并把依赖装齐）")
    check_ffmpeg()
    check_models()
    check_port()
    check_data()

    print("\n" + "=" * 40)
    if not bad_list:
        print("结论：一切正常。打开 http://127.0.0.1:%d 就能用。" % PORT)
    else:
        print("结论：有 %d 个问题要处理：" % len(bad_list))
        for i, b in enumerate(bad_list, 1):
            print("  %d) %s" % (i, b))
        if tips:
            print("\n怎么修：")
            for t in tips:
                print("  - " + t)
        print("\n还是不行就把上面这份完整输出复制给AI，让它看。")
    print("=" * 40)


if __name__ == "__main__":
    main()

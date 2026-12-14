import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 测试必须隔离，即使从已设置 ASR_DATA 的启动窗口执行也不能接触成品。
_sandbox = tempfile.TemporaryDirectory(prefix="asr-test-")
os.environ.update(ASR_DATA=_sandbox.name,
                  ASR_LIB=str(Path(_sandbox.name) / "library.db"),
                  ASR_PASSWORD="", ASR_ENGINE="local", ASR_DEVICE="cpu", ASR_REPAIR="1")

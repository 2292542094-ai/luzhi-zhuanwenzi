import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 测试数据别落到 成品/data 里
os.environ.setdefault("ASR_DATA", tempfile.mkdtemp(prefix="asr-test-"))
os.environ.setdefault("ASR_PASSWORD", "")
os.environ.setdefault("ASR_ENGINE", "local")

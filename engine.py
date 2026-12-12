"""语音识别。默认本地 faster-whisper（免费，CPU 也能跑）。

换云引擎（腾讯云 ASR 等）只要再实现一个 transcribe(wav, language, on_progress)，
然后在 get_engine() 里按 ASR_ENGINE 选就行，别的地方不用动。
"""
from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

# 一次转写要试几种参数组合。实测：唱歌/带 BGM 时 VAD 会把整段判成静音（0 句）；
# 指定中文去识别英文歌，也基本只吐一两句。所以句数为 0 就换一组再试。
ATTEMPTS = (
    {"vad_filter": True},     # 正常说话：有 VAD 更准更省
    {"vad_filter": False},    # 唱歌、有背景音乐
    {"vad_filter": False, "language": None},   # 语种猜错时交给模型自己判
)


class EngineError(RuntimeError):
    pass


def _add_cuda_dlls() -> None:
    """pip 装的 nvidia-cublas/nvidia-cudnn 的 dll 不在 PATH 里，Windows 上要手动加。"""
    try:
        import importlib.util
        import sys
    except ImportError:
        return
    for pkg in ("nvidia.cublas", "nvidia.cudnn"):
        spec = importlib.util.find_spec(pkg)
        if not spec or not spec.submodule_search_locations:
            continue
        for loc in spec.submodule_search_locations:
            for sub in ("bin", "lib"):
                d = Path(loc) / sub
                if d.is_dir():
                    try:
                        os.add_dll_directory(str(d))
                    except (AttributeError, OSError):
                        pass
                    os.environ["PATH"] = str(d) + os.pathsep + os.environ.get("PATH", "")
    _ = sys


def _pick_device() -> str:
    want = (os.environ.get("ASR_DEVICE") or "auto").lower()
    if want in ("cpu", "cuda"):
        return want
    try:
        import ctranslate2
        if ctranslate2.get_cuda_device_count() > 0:
            return "cuda"
    except Exception:                     # noqa: BLE001
        pass
    return "cpu"


def _ascii_copy(path) -> tuple[str, str | None]:
    """PyAV 在 Windows 上打不开带中文的路径，先复制成纯英文路径再喂给它。

    返回 (可用的路径, 需要清理的临时目录或 None)。
    """
    p = Path(path)
    s = str(p)
    if all(ord(ch) < 128 for ch in s):
        return s, None
    d = tempfile.mkdtemp(prefix="asr-io-")
    dst = Path(d) / ("audio" + (p.suffix or ".m4a"))
    shutil.copy2(p, dst)
    return str(dst), d


class LocalWhisper:
    name = "local-whisper"

    def __init__(self, model: str | None = None, threads: int | None = None):
        self.device = _pick_device()
        default_model = "large-v3" if self.device == "cuda" else "small"
        self.model_size = model or os.environ.get("ASR_MODEL", default_model)
        # 没显卡的机器把所有核都用上，有显卡就留 2 个给系统
        default_threads = "2" if self.device == "cuda" else str(max(2, (os.cpu_count() or 4) - 1))
        self.threads = int(threads or os.environ.get("ASR_THREADS", default_threads))
        self.model_dir = os.environ.get("ASR_MODEL_DIR") or None
        self._model = None

    def _local_dir(self) -> str | None:
        """模型已经下载到本机目录就直接读，绕开 huggingface_hub。

        好处：不联网、不会因为走不同的缓存布局把 3GB 模型重复下一遍。
        目录形状：ASR_MODEL_DIR\<模型名>\model.bin
        """
        if not self.model_dir:
            return None
        d = Path(self.model_dir) / self.model_size
        return str(d) if (d / "model.bin").is_file() else None

    def _load(self):
        try:
            from faster_whisper import WhisperModel
        except ImportError as e:          # noqa: BLE001
            raise EngineError("没装 faster-whisper") from e
        if self._model is None:
            local = self._local_dir()
            target = local or self.model_size
            kwargs = dict(
                device=self.device,
                download_root=self.model_dir,
            )
            if self.device == "cuda":
                _add_cuda_dlls()
                kwargs["compute_type"] = os.environ.get("ASR_COMPUTE", "float16")
            else:
                kwargs["compute_type"] = os.environ.get("ASR_COMPUTE", "int8")
                kwargs["cpu_threads"] = self.threads
            self._model = WhisperModel(target, **kwargs)
        return self._model

    def _run(self, wav: str | Path, language: str | None, vad_filter: bool,
             on_progress=None) -> list[dict]:
        model = self._load()
        src, cleanup = _ascii_copy(wav)
        try:
            return self._run_on(model, src, language, vad_filter, on_progress)
        finally:
            if cleanup:
                shutil.rmtree(cleanup, ignore_errors=True)

    def _run_on(self, model, wav: str, language: str | None, vad_filter: bool,
                on_progress=None) -> list[dict]:
        extra = {"vad_parameters": {"min_silence_duration_ms": 500}} if vad_filter else {}
        # 注意：这里**不要**加 initial_prompt。实测短音频下 Whisper 会把提示词当内容吐出来
        # （输出「请输出简体中文，并加上标点。」这种鬼话），一句就结束。要引导语就设 ASR_PROMPT。
        prompt = (os.environ.get("ASR_PROMPT") or "").strip() or None
        segments, info = model.transcribe(
            str(wav),
            language=(language or None),
            beam_size=1,
            vad_filter=vad_filter,
            condition_on_previous_text=False,
            initial_prompt=prompt,
            **extra,
        )
        total = float(getattr(info, "duration", 0) or 0)
        out: list[dict] = []
        for s in segments:
            text = (s.text or "").strip()
            if text:
                out.append({"start": round(float(s.start), 2),
                            "end": round(float(s.end), 2),
                            "text": text})
            if on_progress and total:
                on_progress(min(1.0, float(s.end) / total))
        return out

    def transcribe(self, wav: str | Path, language: str = "zh",
                   on_progress=None) -> list[dict]:
        for opts in ATTEMPTS:
            kwargs = {"language": language, **opts}
            cues = self._run(wav, on_progress=on_progress, **kwargs)
            if cues:
                return cues
        return []


class CloudStub:
    """云引擎占位：配好了再填。"""

    name = "cloud"

    def transcribe(self, wav, language="zh", on_progress=None):
        raise EngineError("云识别还没配置，先用本地引擎")


_cached_engine = None


def get_engine():
    """引擎只建一次：模型加载很贵，尤其 GPU 上每次重开要多等十几秒。"""
    global _cached_engine
    if _cached_engine is None:
        kind = (os.environ.get("ASR_ENGINE") or "local").lower()
        if kind in ("local", "whisper", "local-whisper"):
            _cached_engine = LocalWhisper()
        else:
            _cached_engine = CloudStub()
    return _cached_engine

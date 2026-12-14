"""语音识别。默认本地 faster-whisper（免费，CPU 也能跑）。

换云引擎（腾讯云 ASR 等）只要再实现一个 transcribe(wav, language, on_progress)，
然后在 get_engine() 里按 ASR_ENGINE 选就行，别的地方不用动。
"""
from __future__ import annotations

import os
import time
import wave
import shutil
import sys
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


# 「吞字」判定：单句很长但字很少。实测唱歌/带 BGM 的段会被压成一句，
# 例如 3.28 那场出现「大皇冠」一句盖 256.7 秒。这两种阈值分别用于挑重点重跑。
SUSPECT = (10.0, 6)      # >=10 秒且 <=6 个字，算可疑
EXTREME = (30.0, 12)     # >=30 秒且 <=12 个字，一定有问题


def _nchars(text: str) -> int:
    return len("".join((text or "").split()))


def suspects(cues: list[dict], rule=SUSPECT) -> list[dict]:
    """挑出「吞字」的句子。"""
    min_dur, max_chars = rule
    return [c for c in cues
            if (c["end"] - c["start"]) >= min_dur and _nchars(c["text"]) <= max_chars]


def pending(cues: list[dict]) -> list[dict]:
    """要重听的段：先挑剔的（极长句），再普通可疑句，按区间去重。

    不能写成 `suspects(EXTREME) or suspects(SUSPECT)`：极长句里只要有一段
    重听没改善，这个 `or` 每轮都只吐极长句，后面的普通可疑句永远轮不到（漏修）。
    """
    seen: set[tuple[float, float]] = set()
    out: list[dict] = []
    for rule in (EXTREME, SUSPECT):
        for c in suspects(cues, rule):
            key = (c["start"], c["end"])
            if key not in seen:
                seen.add(key)
                out.append(c)
    return out


def needs_repair(cues: list[dict]) -> bool:
    """入口统一走这里：调用方不用自己判断 SUSPECT/EXTREME 两套规则。"""
    return bool(pending(cues))


def quality(cues: list[dict], duration: float | None = None) -> dict:
    """给一组转写结果打分：覆盖到的时长越多、吞字越少越好。"""
    if not cues:
        return {"score": 0.0, "coverage": 0.0, "bad": 0}
    span = float(duration or 0) or max(c["end"] for c in cues) or 1.0
    covered = sum(max(0.0, c["end"] - c["start"]) for c in cues)
    coverage = covered / max(span, 0.01)
    bad = len(suspects(cues))
    return {"score": round(coverage - 0.05 * bad, 4),
            "coverage": round(coverage, 3), "bad": bad}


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
        目录形状：ASR_MODEL_DIR/模型名/model.bin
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
                   on_progress=None, duration: float | None = None, retry_sparse: bool = True,
                   before_attempt=None) -> list[dict]:
        """多组参数里挑质量最好的一组，而不是「第一组有字就交差」。

        老逻辑只要句数不为 0 就返回，于是 88 秒的开头被幻觉成一句废话也能过关。
        """
        best: list[dict] = []
        best_q: dict | None = None
        self.last_attempts = []
        seen = set()
        for opts in ATTEMPTS:
            key = (opts["vad_filter"], opts.get("language", language) or None)
            if key in seen:
                continue
            seen.add(key)
            if before_attempt:
                before_attempt()
            started = time.monotonic()
            kwargs = {"language": language, **opts}
            cues = self._run(wav, on_progress=on_progress, **kwargs)
            q = quality(cues, duration)
            self.last_attempts.append(dict(seconds=round(time.monotonic()-started, 3),
                                           coverage=q["coverage"], cues=len(cues),
                                           vad=opts["vad_filter"], auto="language" in opts))
            if cues and (best_q is None or q["score"] > best_q["score"]):
                best, best_q = cues, q
            # 覆盖够了就用，别再整片重跑。几处吞字段交给 repair 单独重听；
            # 为了「bad < 3」把整片重转 2 遍，会让长录屏慢 3 倍（2026-12-13 修）。
            if cues and (not retry_sparse or q["coverage"] >= 0.55):
                break
        return best

    # ---------- 修补吞字段 ----------
    def repair(self, cues: list[dict], wav: str | Path | None = None, language: str = "zh",
               on_progress=None, rounds: int = 2, slicer=None) -> list[dict]:
        """把被压成一句的段（唱歌、BGM）单独切出来重跑，拆回多句。

        只重跑可疑的那几段，不动其余内容，所以比整片重转便宜得多。
        slicer(start, end) -> wav 路径：给了就用外部切好的小片段（长录屏别整片抽 wav）。
        """
        self.last_repair = dict(attempted=0, fixed=0, failed=0, intervals=[])
        if not cues or (os.environ.get("ASR_REPAIR") or "1").lower() in ("0", "off", "false", "no"):
            return cues
        if slicer is None and not wav:
            return cues
        src = str(wav or "")
        tried = set()
        model = self._load()
        for _ in range(max(1, rounds)):
            todo = [c for c in pending(cues) if (c["start"], c["end"]) not in tried]
            if not todo:
                break
            fixed = 0
            for i, cue in enumerate(todo):
                if on_progress:
                    on_progress(i + 1, len(todo), cue)
                key = (cue["start"], cue["end"])
                tried.add(key)
                self.last_repair["intervals"].append(key)
                self.last_repair["attempted"] += 1
                try:
                    segs = self._clip_seg(model, src, cue, language, slicer)
                except Exception as exc:              # noqa: BLE001
                    # 一段切片/重听炸了只损失这一段，别的可疑段接着修
                    self.last_repair["failed"] += 1
                    print("[修补] %.1f-%.1fs 重听失败：%r" %
                          (cue["start"], cue["end"], exc), file=sys.stderr)
                    continue
                if not segs:
                    continue
                # 字没变多说明这段本来就没什么内容，别动
                if sum(_nchars(s["text"]) for s in segs) <= _nchars(cue["text"]) * 1.5:
                    continue
                cues = _splice(cues, cue, segs)
                fixed += 1
                self.last_repair["fixed"] += 1
            if not fixed:
                break
        return cues

    def _clip_seg(self, model, wav: str, cue: dict, language: str, slicer=None) -> list[dict]:
        """重跑 cue 覆盖的那一小段；有 slicer 就先切成小文件再跑。"""
        start, end = float(cue["start"]), float(cue["end"])
        if end - start < 1.0:
            return []
        if slicer is not None:
            part = slicer(start, end)
            if not part:
                raise EngineError("切片未生成")
            try:
                return self._clip_file(model, str(part), start, end, language)
            finally:
                try:
                    Path(part).unlink()
                except OSError:
                    pass
        return self._clip(model, wav, cue, language)

    def _clip_file(self, model, path: str, offset: float, limit: float,
                   language: str) -> list[dict]:
        return self._recognize_part(model, _samples(path), offset, limit, language)

    def _clip(self, model, wav: str, cue: dict, language: str) -> list[dict]:
        start, end = float(cue["start"]), float(cue["end"])
        audio = _samples(wav, start, end)
        return self._recognize_part(model, audio, start, end, language)

    @staticmethod
    def _recognize_part(model, audio, offset, limit, language):
        # 传已切好的数组。传完整文件路径会让 faster-whisper 每次先解码整场。
        segments, _ = model.transcribe(
            audio, language=language or None, beam_size=5, vad_filter=False,
            condition_on_previous_text=False, temperature=[0., .2, .4, .6, .8, 1.])
        out = []
        for seg in segments:
            text = (seg.text or "").strip()
            a = round(max(offset, offset + float(seg.start)), 2)
            b = round(min(limit, offset + float(seg.end)), 2)
            if text and b > a:
                out.append(dict(start=a, end=b, text=text))
        return out


def _samples(path, start=0., end=None):
    """只读取 extract_wav 输出的目标帧，时间相对当前任务选区。"""
    import numpy as np
    with wave.open(str(path), "rb") as stream:
        if (stream.getframerate(), stream.getnchannels(), stream.getsampwidth()) != (16000, 1, 2):
            raise EngineError("修补需要 16kHz 单声道 16 位 WAV")
        first = max(0, round(start * 16000))
        last = stream.getnframes()
        if end is not None:
            last = min(last, round(end * 16000))
        if last <= first:
            raise EngineError("修补区间超出音频")
        stream.setpos(first)
        data = stream.readframes(last - first)
        if len(data) != 2 * (last - first):
            raise EngineError("修补音频不完整")
    return np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768.


def _splice(cues: list[dict], cue: dict, segs: list[dict]) -> list[dict]:
    """把一句换成多句，其余保持原样。"""
    out = [c for c in cues if not (c["start"] == cue["start"] and c["end"] == cue["end"])]
    out.extend(segs)
    out.sort(key=lambda c: c["start"])
    return out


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

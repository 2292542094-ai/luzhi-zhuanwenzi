"""给已经转好的任务补一遍「吞字段」——不用整片重转。

用法：
    修补.py                  修全部任务
    修补.py 3.28 4.1         只修标题里含这些字串的任务
    修补.py --dry            只统计不改

做的事：找出「单句很长但字很少」的段（唱歌/BGM 被压成一句），把那一小段切出来
用 beam_size=5 重跑，拆回多句，写回任务和字幕库，并重新导出 Word。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

os.environ.setdefault("ASR_DATA", str(HERE / "data"))
# 模型 / 缓存：先看本目录 models（仓库版），再看工作区 _models（开发版），都没有就去 HuggingFace 下
for _cand in (HERE / "models", HERE.parent.parent / "_models"):
    if _cand.is_dir():
        os.environ.setdefault("ASR_MODEL_DIR", str(_cand))
        os.environ.setdefault("HF_HOME", str(_cand / "hf"))
        break
os.environ.setdefault("ASR_MODEL", "large-v3")

import engine as engines          # noqa: E402
import library                    # noqa: E402
import media                      # noqa: E402
import store                      # noqa: E402
import docx_out                   # noqa: E402


def job_dirs() -> list[Path]:
    return sorted([p for p in store.JOBS.iterdir() if p.is_dir()])


def run(filters: list[str], dry: bool) -> None:
    eng = engines.get_engine()
    print(f"引擎 {eng.name}  数据目录 {store.DATA}")
    total_fixed = 0
    for d in job_dirs():
        job = store.load(d.name)
        if not job:
            continue
        # failed 的任务也可能有完整稿子（只是最后一步报错），照样能修
        if job.get("status") not in ("done", "failed"):
            continue
        title = job.get("title") or job.get("source") or d.name
        if filters and not any(f in title or f in d.name for f in filters):
            continue
        cues = job.get("cues") or []
        if not cues:
            continue
        bad_before = len(engines.pending(cues))
        if not bad_before:
            print(f"[跳过] {title}  没问题")
            continue
        print(f"[修补] {title}  可疑 {bad_before} 段")
        if dry:
            continue

        media_path = d / (job.get("media") or "")
        if not media_path.is_file():
            print("   媒体文件不在，跳过")
            continue

        tmp = Path(tempfile.mkdtemp(prefix="repair-"))

        def slicer(start: float, end: float) -> Path | None:
            out = tmp / "part.wav"
            try:
                media.extract_wav(media_path, out, start, end)
                return out
            except Exception as e:            # noqa: BLE001
                print("   切段失败", e)
                return None

        def prog(i: int, n: int, cue: dict) -> None:
            if i % 10 == 0 or i == n:
                print(f"   {i}/{n}  {cue['start']:.0f}s {cue['text'][:12]}", flush=True)

        try:
            new_cues = eng.repair(cues, wav=None, on_progress=prog, rounds=3,
                                  slicer=slicer if hasattr(eng, "repair") else None)
        finally:
            for p in tmp.glob("*"):
                try:
                    p.unlink()
                except OSError:
                    pass
            try:
                tmp.rmdir()
            except OSError:
                pass

        bad_after = len(engines.pending(new_cues))
        stats = eng.last_repair
        if stats["failed"]:
            print(f"   补听失败 {stats['failed']} 段，原句保留")
        if not stats["fixed"]:
            print(f"   没拆出新句，保持原样（{bad_after} 段仍可疑）")
            continue
        saved = store.update_if(d.name, lambda j: j.get("updated") == job.get("updated"),
                                cues=new_cues, repair=stats,
                                message=f"已修补吞字段（{bad_before} → {bad_after}），失败 {stats['failed']} 段")
        if not saved:
            print("   任务已变化，不覆盖新稿")
            continue
        try:
            library.add_doc(title, job.get("source") or d.name,
                            float(job.get("duration") or 0), new_cues)
        except Exception as e:                # noqa: BLE001
            print("   入库失败", e)
        # 重新导出 Word
        try:
            out = HERE / "data" / "导出"
            out.mkdir(parents=True, exist_ok=True)
            name = "".join(ch if ch not in '\\/:*?"<>|' else "_" for ch in title)[:80]
            (out / f"{name}.docx").write_bytes(docx_out.build_docx(job | {"cues": new_cues}))
            print(f"   Word 已更新：{out / (name + '.docx')}")
        except Exception as e:                # noqa: BLE001
            print("   导出失败", e)
        total_fixed += 1
        print(f"   完成：{len(cues)} 句 → {len(new_cues)} 句，可疑 {bad_before} → {bad_after}")
    print(f"\n共修补 {total_fixed} 个任务")


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    run(args, "--dry" in sys.argv or "--dry-run" in sys.argv)

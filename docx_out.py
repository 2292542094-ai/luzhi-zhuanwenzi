"""文字稿/字幕文件的生成：Word、SRT、纯文本。

被 app.py（网页导出）和 batch.py（批量导出）共用，不依赖 fastapi。
"""
from __future__ import annotations

import io


def fmt_ts(sec: float) -> str:
    sec = max(0, int(sec or 0))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def build_docx(job: dict) -> bytes:
    """job 需要 title/source/duration/cues[{start,end,text}]。"""
    from docx import Document
    from docx.shared import Pt

    doc = Document()
    doc.add_heading(job.get("title") or "文字稿", level=1)
    total_chars = sum(len(c["text"]) for c in job["cues"])
    doc.add_paragraph(
        f"来源：{job.get('source', '')}\n"
        f"时长：{fmt_ts(job.get('duration') or 0)}　"
        f"句数：{len(job['cues'])}　字数：{total_chars}"
    )
    for c in job["cues"]:
        p = doc.add_paragraph()
        p.paragraph_format.space_after = Pt(4)
        run = p.add_run(f"[{fmt_ts(c['start'])}] ")
        run.bold = True
        p.add_run(c["text"])
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def build_srt(job: dict) -> str:
    def ts(sec: float) -> str:
        ms = int(round((sec or 0) * 1000))
        h, rem = divmod(ms, 3600000)
        m, rem = divmod(rem, 60000)
        s, ms = divmod(rem, 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    lines = []
    for i, c in enumerate(job["cues"], 1):
        lines.append(f"{i}\n{ts(c['start'])} --> {ts(c['end'])}\n{c['text']}\n")
    return "\n".join(lines)


def build_txt(job: dict) -> str:
    head = f"{job.get('title', '')}\n{job.get('source', '')}\n\n"
    return head + "\n".join(f"[{fmt_ts(c['start'])}] {c['text']}" for c in job["cues"])

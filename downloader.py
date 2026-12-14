"""链接 → 本地媒体文件。

顺序：B站先取 buvid3 再交给 yt-dlp（或平台接口）→ yt-dlp 通用 → 直链。
国内云主机直连 B站会被风控（yt-dlp 报 "Fresh cookies" / HTTP 412），
所以这里用 curl_cffi 伪造真实浏览器指纹：访问 B站首页拿到 buvid3 cookie 再下。
"""
from __future__ import annotations

import json
import re
import urllib.parse
from pathlib import Path

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
IOS_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
          "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")

NETDISK = ("pan.baidu.com", "aliyundrive", "alipan.com", "quark.cn", "115.com",
           "weiyun.com", "lanzou")


class DownloadError(RuntimeError):
    pass


class Cancelled(Exception):
    pass


def detect(url: str) -> str:
    if not url or len(url) > 8192 or any(c.isspace() or ord(c) < 32 for c in url):
        return "bad"
    try:
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        if not host or parsed.scheme not in {"http", "https"} or parsed.username is not None:
            return "bad"
        _ = parsed.port
    except ValueError:
        return "bad"
    if any(host == k or host.endswith("." + k) for k in NETDISK):
        return "netdisk"
    if host == "b23.tv" or host == "bilibili.com" or host.endswith(".bilibili.com"):
        return "bilibili"
    if re.search(r"\.(mp4|m4a|mp3|mov|mkv|webm|flv)$", parsed.path.lower()):
        return "direct"
    return "unknown"


def _session(impersonate="chrome"):
    try:
        from curl_cffi import requests as creq
        return creq.Session(impersonate=impersonate)
    except Exception:                                  # noqa: BLE001
        import requests
        s = requests.Session()
        s.headers["User-Agent"] = IOS_UA if impersonate.startswith("safari") else UA
        return s


def download(url: str, outdir: str | Path,
             on_progress=None, audio_only: bool = False) -> tuple[Path, str]:
    """返回 (本地文件, 标题)。on_progress(已下载字节, 总字节|None)。

    audio_only=True 时只要能听的声音（批量转写用）：B站走 yt-dlp 的
    bestaudio，一条 62 分钟的录屏从 228MB 降到 30MB 左右，下载快 5~7 倍。
    """
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    kind = detect(url)
    if kind == "netdisk":
        import netdisk                                  # 延迟导入，避免循环

        try:
            return netdisk.fetch(url, outdir, on_progress)
        except netdisk.NetdiskError as e:
            raise DownloadError(str(e))
    if kind == "bad":
        raise DownloadError("这不是一个 http 链接")

    errors = []
    if kind == "bilibili" and not audio_only:
        try:
            return _bilibili(url, outdir, on_progress)
        except Cancelled:
            raise
        except Exception as e:                          # noqa: BLE001
            errors.append(f"B站: {e}")

    try:
        return _via_ytdlp(url, outdir, on_progress, audio_only=audio_only)
    except Cancelled:
        raise
    except Exception as e:                              # noqa: BLE001
        errors.append(f"yt-dlp: {e}")

    if kind in ("direct", "unknown"):
        try:
            dst = outdir / "src.media"
            title = urllib.parse.unquote(Path(urllib.parse.urlparse(url).path).name)
            _http_download(url, dst, on_progress)
            return dst, title
        except Cancelled:
            raise
        except Exception as e:                          # noqa: BLE001
            errors.append(f"http: {e}")

    raise DownloadError("下载失败：" + "；".join(errors)[-600:])


# ---------------------------------------------------------------- B站
BVID_RE = re.compile(r"(BV[0-9A-Za-z]{10})")


def find_bvid(url: str, session=None) -> str:
    """从链接里取 BV 号；b23.tv 短链要跟一次跳转。"""
    m = BVID_RE.search(url or "")
    if m:
        return m.group(1)
    if "b23.tv" in (url or ""):
        s = session or _session("chrome")
        r = s.get(url, allow_redirects=True, timeout=20)
        m = BVID_RE.search(str(r.url)) or BVID_RE.search(r.text or "")
        if m:
            return m.group(1)
    raise DownloadError("没认出 BV 号")


def split_p(url: str) -> int:
    """链接里的 ?p=N，没有就是第 1 P。"""
    m = re.search(r"[?&]p=(\d+)", url or "")
    return max(1, int(m.group(1))) if m else 1


def with_p(url: str, p: int) -> str:
    """把链接改成第 p P（清掉原有 p 参数）。"""
    base = re.sub(r"[?&]p=\d+", "", url or "")
    if p <= 1:
        return base
    return base + ("&" if "?" in base else "?") + f"p={p}"


def bili_pages(url: str, session=None) -> list[dict]:
    """多 P 视频的分段列表；单 P 或拿不到就返回 []。"""
    s = session
    try:
        if s is None:
            s = _session("chrome")
            s.get("https://www.bilibili.com/", timeout=20)
        bv = find_bvid(url, s)
        view = s.get(f"https://api.bilibili.com/x/web-interface/view?bvid={bv}",
                     timeout=20, headers={"Referer": "https://www.bilibili.com/"}).json()
        if view.get("code") != 0:
            return []
        pages = (view.get("data") or {}).get("pages") or []
        if len(pages) <= 1:
            return []
        title = view["data"].get("title") or bv
        out = []
        for i, pg in enumerate(pages):
            n = pg.get("page") or i + 1
            part = (pg.get("part") or "").strip()
            flat = "".join(part.split())
            flat_title = "".join(title.split())
            if not part or flat == flat_title:
                label = f"{title} P{n}"          # 分 P 名就是总标题，别重复
            elif flat.startswith(flat_title):
                label = f"{part} P{n}"           # 分 P 名是在总标题后面加了字
            else:
                label = f"{title} P{n} {part}"
            out.append({"p": n, "title": label, "cid": pg.get("cid"),
                        "duration": pg.get("duration") or 0})
        return out
    except Exception:                                   # noqa: BLE001
        return []


def _bilibili(url: str, outdir: Path, on_progress=None) -> tuple[Path, str]:
    # 国内云 IP 直接打 B站接口会 412，先用真浏览器指纹访问首页拿到 buvid3
    s = _session("chrome")
    s.get("https://www.bilibili.com/", timeout=20)
    ref = {"Referer": "https://www.bilibili.com/"}
    bv = find_bvid(url, s)
    view = s.get(f"https://api.bilibili.com/x/web-interface/view?bvid={bv}",
                 timeout=20, headers=ref).json()
    if view.get("code") != 0:
        raise DownloadError(f"B站接口: {view.get('message')}")
    data = view["data"]
    base_title = data.get("title") or bv
    pages = data.get("pages") or []
    want = split_p(url)
    title = base_title
    if len(pages) > 1:                                   # 多 P：按 ?p=N 取对应分段
        if want > len(pages):
            raise DownloadError(f"这条视频只有 {len(pages)} P，没有第 {want} P")
        pg = pages[want - 1]
        cid = pg.get("cid")
        part = (pg.get("part") or "").strip()
        flat = "".join(part.split())
        flat_base = "".join(base_title.split())
        if not part or flat == flat_base:
            title = f"{base_title} P{want}"
        elif flat.startswith(flat_base):
            title = f"{part} P{want}"
        else:
            title = f"{base_title} P{want} {part}"
    else:
        cid = data["cid"]
    pu = (f"https://api.bilibili.com/x/player/playurl?bvid={bv}&cid={cid}"
          f"&qn=64&fnval=0&platform=html5&high_quality=1")
    play = s.get(pu, timeout=25, headers=ref).json()
    if play.get("code") != 0:
        raise DownloadError(f"取播放地址失败: {play.get('message')}")
    durl = (play.get("data") or {}).get("durl") or []
    if not durl:
        raise DownloadError("这条视频没有可直接下载的地址（可能要大会员）")

    parts = []
    for i, seg in enumerate(durl):
        dst = outdir / f"src_{i}.mp4"
        _http_download(seg["url"], dst, on_progress,
                       headers={**ref, "User-Agent": UA})
        parts.append(dst)
    if len(parts) == 1:
        return parts[0], title
    return _concat(parts, outdir / "src.mp4"), title


def _concat(parts: list[Path], dst: Path) -> Path:
    """B站分段的视频要接起来，用 ffmpeg concat。"""
    import subprocess
    import media

    listing = dst.with_suffix(".txt")
    listing.write_text("".join(f"file '{p.as_posix()}'\n" for p in parts), encoding="utf-8")
    cmd = [media.FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
           "-f", "concat", "-safe", "0", "-i", str(listing),
           "-c", "copy", str(dst)]
    subprocess.run(cmd, check=True, capture_output=True, timeout=1800)
    listing.unlink(missing_ok=True)
    for p in parts:
        p.unlink(missing_ok=True)
    return dst



# ---------------------------------------------------------------- yt-dlp
def _via_ytdlp(url: str, outdir: Path, on_progress=None,
               cookiefile: str | None = None,
               audio_only: bool = False) -> tuple[Path, str]:
    import yt_dlp

    def hook(d):
        if not on_progress:
            return
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        on_progress(d.get("downloaded_bytes") or 0, total)

    opts = {
        "outtmpl": str(outdir / "src.%(ext)s"),
        "format": "ba/b" if audio_only else "bv*[height<=720]+ba/b[height<=720]/b",
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "progress_hooks": [hook],
        "retries": 3,
        "socket_timeout": 30,
        "restrictfilenames": True,
        "http_headers": {"User-Agent": UA},
    }
    if cookiefile:
        opts["cookiefile"] = cookiefile
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        if info and info.get("_type") == "playlist":
            info = (info.get("entries") or [None])[0]
        title = (info or {}).get("title") or ""
        path = Path(ydl.prepare_filename(info)) if info else None
    if not path or not path.exists():
        cands = sorted(outdir.glob("src.*"), key=lambda p: p.stat().st_size, reverse=True)
        cands = [c for c in cands if c.suffix not in (".part", ".json")]
        if not cands:
            raise DownloadError("yt-dlp 没落盘任何文件")
        path = cands[0]
    return path, title


# ---------------------------------------------------------------- 直链
def _http_download(url: str, dst: Path, on_progress=None,
                   headers: dict | None = None) -> Path:
    s = _session("chrome")
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)
    got = 0
    # 不用 with：curl_cffi 部分版本的 Response 没实现 __enter__
    r = s.get(url, stream=True, timeout=90, headers=h)
    try:
        if r.status_code >= 400:
            raise DownloadError(f"HTTP {r.status_code}")
        total = r.headers.get("Content-Length")
        total = int(total) if total and total.isdigit() else None
        with open(dst, "wb") as f:
            for chunk in r.iter_content(256 * 1024):
                if not chunk:
                    continue
                f.write(chunk)
                got += len(chunk)
                if on_progress:
                    on_progress(got, total)
    finally:
        try:
            r.close()
        except Exception:                               # noqa: BLE001
            pass
    if got == 0:
        raise DownloadError("拿到的是空文件")
    return dst

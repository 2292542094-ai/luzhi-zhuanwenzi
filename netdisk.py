"""网盘分享链接 → 本地文件（夸克 / 百度）。

网盘分享页都要登录才给下载地址：夸克得先「保存到自己网盘」再取下载链接，
百度的 sharedownload 接口要带登录 Cookie。所以这里只用一件事——用户在页面上
贴过一次的 Cookie 去换下载链接。

Cookie 存在 data/netdisk_creds.json（权限 600），不出现在日志里，前端只看得到
打码后的尾号。
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.parse
from pathlib import Path

import store

QUARK = "https://drive.quark.cn/1/clouddrive"
TIMEOUT = 30
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
# 百度 PCS 直链只认网盘客户端 UA，浏览器 UA 会被拒（403 hitcode:119）
BAIDU_DL_UA = "netdisk;P2SP;2.2.60.26"

MEDIA_EXT = {".mp4", ".mov", ".mkv", ".m4v", ".flv", ".webm", ".ts",
             ".m4a", ".mp3", ".wav", ".aac", ".flac", ".ogg", ".avi", ".wmv"}

SERVICE_NAMES = {"quark": "夸克网盘", "baidu": "百度网盘"}


class NetdiskError(RuntimeError):
    """网盘这边下不了，message 直接给用户看。"""


# ---------------------------------------------------------------- 认链接

def kind_of(url: str) -> str | None:
    try:
        u = urllib.parse.urlsplit(url).hostname or ""
    except ValueError:
        return None
    if u == "quark.cn" or u.endswith(".quark.cn"):
        return "quark"
    if u == "pan.baidu.com":
        return "baidu"
    return None


def quark_ids(url: str) -> tuple[str, str]:
    """返回 (pwd_id, 提取码)。"""
    m = re.search(r"/s/([0-9A-Za-z]+)", url or "")
    if not m:
        raise NetdiskError("认不出这个夸克分享链接")
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    passcode = (q.get("pwd") or q.get("passcode") or [""])[0]
    return m.group(1), passcode


def baidu_ids(url: str) -> tuple[str, str]:
    """返回 (shareid, 提取码)；shareid 也可能要等抓了页面才有。"""
    m = re.search(r"/s/([0-9A-Za-z\-_]+)", url or "")
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    passcode = (q.get("pwd") or [""])[0]
    return (m.group(1) if m else ""), passcode


# ---------------------------------------------------------------- 登录态

def creds_path(custom: str | Path | None = None) -> Path:
    return Path(custom) if custom else store.DATA / "netdisk_creds.json"


def load_creds(custom: str | Path | None = None) -> dict:
    p = creds_path(custom)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:                                   # noqa: BLE001
        return {}


def save_creds(values: dict, custom: str | Path | None = None) -> dict:
    p = creds_path(custom)
    p.parent.mkdir(parents=True, exist_ok=True)
    keep = load_creds(custom)
    for k, v in (values or {}).items():
        if k not in SERVICE_NAMES:
            continue
        v = str(v or "").strip()
        if v:
            keep[k] = v
        else:
            keep.pop(k, None)
    p.write_text(json.dumps(keep, ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    return keep


def mask(value: str) -> str:
    """给前端看的摘要：只报「有没有 + 多长」，一个字都不露。"""
    v = (value or "").strip()
    if not v:
        return ""
    if len(v) <= 8:
        return "已设置"
    return f"已设置（{len(v)} 字符）"


# ---------------------------------------------------------------- 会话

def _dedupe_cookie(cookie: str) -> str:
    """同一个 cookie 名只留第一次出现。

    从浏览器导出的登录态常常一个名字重复好几份（不同子域各一份），原样丢进
    Cookie 头会让服务端取到错的那一份，百度会直接判「没登录」（errno -6）。
    """
    seen: set[str] = set()
    out = []
    for part in (cookie or "").split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        name = part.split("=", 1)[0].strip()
        if not name or name in seen:
            continue
        seen.add(name)
        out.append(part)
    return "; ".join(out)


def _session(cookie: str, referer: str):
    cookie = _dedupe_cookie(cookie)
    cookies = {"Cookie": cookie} if cookie else {}
    try:
        from curl_cffi import requests as creq
        s = creq.Session(impersonate="chrome")
    except Exception:                                   # noqa: BLE001
        try:
            import requests
        except ImportError:
            raise NetdiskError("服务器缺 HTTP 库（curl_cffi / requests），网盘下不了")
        s = requests.Session()
    s.headers.update({"User-Agent": UA, "Referer": referer, **cookies})
    return s


def _plain_session(cookie: str = "", referer: str = "https://pan.baidu.com/"):
    """不伪装浏览器 TLS 指纹的会话。

    百度分享页 /s/ 对 Chrome 指纹会直接 302 到 passport 登录页（链下去就 30 次跳转报错），
    普通 libcurl 指纹才走「提取码 → file_list」这条路，所以页面和 verify 单独用这个。
    """
    try:
        from curl_cffi import requests as creq

        s = creq.Session()                              # 注意：不带 impersonate
    except Exception:                                   # noqa: BLE001
        import requests

        s = requests.Session()
    s.headers.update({"User-Agent": UA, "Referer": referer})
    if cookie:
        s.headers["Cookie"] = cookie
    return s


def _payload(r, who: str) -> dict:
    if r.status_code in (401, 403):
        raise NetdiskError(f"{who}说没登录（HTTP {r.status_code}），把登录态重新贴一次")
    try:
        data = r.json()
    except Exception:                                   # noqa: BLE001
        raise NetdiskError(f"{who}返回的不是 JSON（HTTP {r.status_code}）")
    code = data.get("code", data.get("errno", 0))
    if data.get("status") not in (None, 200) and code not in (0, None):
        raise NetdiskError(f"{who}: {data.get('message') or data.get('error') or code}")
    return data


def _stream(url: str, dst: Path, on_progress=None,
            headers: dict | None = None, cookie: str = "",
            ranged: bool = False, refresh=None) -> Path:
    """下载到 dst。ranged=True 走分块 Range（百度 PCS 要求）。

    百度 PCS 的怪癖：整段 GET 和开放式 `bytes=0-` 都回 403，
    必须给明确的结束位置（`bytes=0-8388607`）才给数据，所以按 8MB 一段拼。
    """
    s = _session(cookie, "https://pan.baidu.com/")
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)

    got = 0
    if not ranged:
        r = s.get(url, stream=True, timeout=90, headers=h, allow_redirects=True)
        try:
            if r.status_code >= 400:
                raise NetdiskError(f"下文件时 HTTP {r.status_code}")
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
            except Exception:                           # noqa: BLE001
                pass
    else:
        # 百度 PCS 一段要得太大就回 403（hitcode 119），而且限流是渐进的：
        # 先 1MB 给、再 8MB 就掐。所以从 4MB 起步，被掐一次就减半重来。
        chunk = 4 * 1024 * 1024
        min_chunk = 512 * 1024
        start, total = 0, None
        url_now = url
        blocked_rounds = 0
        with open(dst, "wb") as f:
            while True:
                end = start + chunk - 1
                hh = dict(h, Range=f"bytes={start}-{end}")
                n, blocked = 0, False
                for attempt in range(4):
                    r = s.get(url_now, stream=True, timeout=90, headers=hh,
                              allow_redirects=True)
                    try:
                        if r.status_code == 416 and start > 0:
                            if total is not None and got < total:
                                raise NetdiskError("文件提前结束")
                            n = 0
                            break                        # 已经到尾巴了
                        if r.status_code == 403:
                            # 百度掐太快：下次要小一点，再换条新签名
                            chunk = max(chunk // 2, min_chunk)
                            blocked = True
                            n = 0
                            break
                        if r.status_code >= 400:
                            raise NetdiskError(f"下文件时 HTTP {r.status_code}")
                        crange = r.headers.get("Content-Range") or ""
                        if r.status_code == 206:
                            match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", crange)
                            if not match or int(match[1]) != start or int(match[2]) > end:
                                raise NetdiskError("分块范围错误，已停止下载")
                            if total is not None and total != int(match[3]):
                                raise NetdiskError("文件长度发生变化")
                        elif start or r.status_code != 200:
                            raise NetdiskError("服务器没有返回要求的分块")
                        if "/" in crange:
                            whole = crange.rsplit("/", 1)[1].strip()
                            if whole.isdigit():
                                total = int(whole)
                        for piece in r.iter_content(256 * 1024):
                            if not piece:
                                continue
                            f.write(piece)
                            n += len(piece)
                            got += len(piece)
                            if on_progress:
                                on_progress(got, total)
                    finally:
                        try:
                            r.close()
                        except Exception:               # noqa: BLE001
                            pass
                    if r.status_code == 200:
                        if not n:
                            raise NetdiskError("网盘给的是空文件")
                        return dst
                    if n != int(match[2]) - start + 1 or n <= 0:
                        raise NetdiskError("分块数据不完整")
                    break
                if blocked and n == 0:
                    blocked_rounds += 1
                    if blocked_rounds > 6:
                        raise NetdiskError(
                            f"百度一直在限速（403），下到 {got // 1048576} MB 卡住了，"
                            "过几分钟再试一次")
                    if refresh:
                        url_now = refresh()
                    time.sleep(2 * (attempt + 1))
                    continue                             # 同一段重来
                blocked_rounds = 0
                if n == 0 or (total and got >= total):
                    break
                start += n
                time.sleep(0.4)                          # 连续要 chunk 会被百度掐

    if got == 0:
        raise NetdiskError("网盘给的是空文件")
    return dst


# ---------------------------------------------------------------- 夸克
def _qs(s, path: str, **params):
    params.setdefault("pr", "ucpro")
    params.setdefault("fr", "pc")
    return s.get(QUARK + path, params=params, timeout=TIMEOUT)


def _qp(s, path: str, body: dict, **params):
    params.setdefault("pr", "ucpro")
    params.setdefault("fr", "pc")
    return s.post(QUARK + path, params=params, json=body, timeout=TIMEOUT)


def quark_stoken(s, pwd_id: str, passcode: str) -> str:
    data = _payload(_qp(s, "/share/sharepage/token",
                        {"pwd_id": pwd_id, "passcode": passcode or ""}), "夸克")
    st = (data.get("data") or {}).get("stoken")
    if not st:
        raise NetdiskError("夸克没给 stoken（提取码不对或分享已失效）")
    return st


def quark_list(s, pwd_id: str, stoken: str, pdir_fid: str = "0") -> list[dict]:
    r = _qs(s, "/share/sharepage/detail", pwd_id=pwd_id, stoken=stoken,
            pdir_fid=pdir_fid, force="0", _page="1", _size="100",
            _fetch_total="1", _sort="file_type:asc,updated_at:desc")
    return ((_payload(r, "夸克").get("data") or {}).get("list")) or []


def quark_pick(entries: list[dict]) -> dict | None:
    """优先挑最大的视频/音频文件。

    实测夸克里 file_type=0 是文件夹、1 是文件，且文件也可能 size=0
    （网盘还没算过），所以按「有后缀 + 不是文件夹」来认最稳。
    """
    best, best_size = None, -1
    for e in entries:
        name = e.get("file_name") or ""
        if e.get("include_items"):                      # 文件夹
            continue
        size = e.get("size") or 0
        if Path(name).suffix.lower() in MEDIA_EXT and size > best_size:
            best, best_size = e, size
    return best


def _quark_find(s, pwd_id: str, stoken: str, pdir_fid: str = "0", depth: int = 0) -> dict:
    entries = quark_list(s, pwd_id, stoken, pdir_fid)
    hit = quark_pick(entries)
    if hit:
        return hit
    if depth >= 2:
        raise NetdiskError("夸克分享里没找到视频/音频文件")
    for e in entries:
        if e.get("include_items"):
            try:
                return _quark_find(s, pwd_id, stoken, e["fid"], depth + 1)
            except NetdiskError:
                continue
    raise NetdiskError("夸克分享里没找到视频/音频文件")


def _quark_save(s, pwd_id: str, stoken: str, entry: dict) -> str:
    """"转存到自己网盘"才能拿下载链接。返回转存后的新 fid。"""
    body = {"fid_list": [entry["fid"]],
            "fid_token_list": [entry.get("share_fid_token") or entry.get("fid_token") or ""],
            "to_pdir_fid": "0", "pwd_id": pwd_id, "stoken": stoken,
            "pdir_fid": "0", "scene": "link"}
    data = _payload(_qp(s, "/share/sharepage/save", body), "夸克")
    task_id = (data.get("data") or {}).get("task_id")
    if not task_id:
        raise NetdiskError("夸克没给转存任务号")
    for _ in range(20):
        time.sleep(0.6)
        got = _payload(_qs(s, "/task", task_id=task_id, retry_index="0"), "夸克")
        d = got.get("data") or {}
        fids = ((d.get("save_as") or {}).get("save_as_top_fids")) or []
        if fids:
            return fids[0]
        if d.get("task_status") == 2:
            break
    raise NetdiskError("夸克转存没成功（0 字节文件？）")


def _quark_download_url(s, fid: str) -> str:
    data = _payload(_qp(s, "/file/download", {"fids": [fid]}), "夸克")
    lst = data.get("data") or []
    if not lst or not lst[0].get("download_url"):
        raise NetdiskError("夸克没给下载链接（可能要会员）")
    return lst[0]["download_url"]


def _quark_cleanup(s, fid: str) -> None:
    try:
        _qp(s, "/file/delete", {"action_type": 2, "filelist": [fid],
                                "exclude_fids": []})
    except Exception:                                   # noqa: BLE001
        pass


def fetch_quark(url: str, outdir: Path, on_progress=None, cookie: str = "") -> tuple[Path, str]:
    if not cookie:
        raise NetdiskError("夸克要登录才能下载：先贴一次登录态（设置里）")
    pwd_id, passcode = quark_ids(url)
    s = _session(cookie, "https://pan.quark.cn/")
    stoken = quark_stoken(s, pwd_id, passcode)
    entry = _quark_find(s, pwd_id, stoken)
    fid = _quark_save(s, pwd_id, stoken, entry)
    try:
        dl = _quark_download_url(s, fid)
    finally:
        _quark_cleanup(s, fid)
    suffix = Path(entry.get("file_name") or "src.mp4").suffix or ".mp4"
    dst = outdir / f"src{suffix}"
    _stream(dl, dst, on_progress, headers={"Referer": "https://pan.quark.cn/"},
            cookie=cookie)
    return dst, entry.get("file_name") or "夸克视频"


# ---------------------------------------------------------------- 百度
def _json_array_after(text: str, key: str):
    """从页面 JS 里抠出 `"key":[...]` 这个数组。

    新版分享页把文件表直接塞在 `<script>` 里（`"file_list":[{...}]`），
    比调 /share/list 省事，也不用 sign/timestamp。括号要配平，字符串里的括号不算。
    """
    m = re.search(r'"%s"\s*:\s*\[' % re.escape(key), text)
    if not m:
        return None
    start = text.index("[", m.start())
    depth, in_str, esc = 0, False, False
    for j in range(start, len(text)):
        ch = text[j]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start:j + 1])
                except Exception:                        # noqa: BLE001
                    return None
    return None


def baidu_page_info(html: str) -> dict:
    """从百度分享页里扒出 shareid / uk / 文件表。

    页面结构这两年改过好几版：老版 `yunData.setData({...})`、新版把
    `"file_list":[...]` 直接写进 script。两路都认，认到哪条用哪条。
    """
    text = html or ""
    out: dict = {"shareid": "", "uk": "", "files": []}
    m = re.search(r"yunData\.setData\((\{.*?\})\)", text, re.S)
    if m:
        try:
            data = json.loads(m.group(1))
            out["shareid"] = str(data.get("shareid") or "")
            out["uk"] = str(data.get("uk") or "")
            if isinstance(data.get("file_list"), list):
                out["files"] = data["file_list"]
        except Exception:                               # noqa: BLE001
            pass

    def one(pat: str) -> str:
        mm = re.search(pat, text)
        return mm.group(1) if mm else ""

    if not out["shareid"]:
        out["shareid"] = one(r'"shareid"\s*:\s*"?(\d+)')
    if not out["uk"]:
        # 新版页面里 `"uk":0` 是干扰项，真实分享者 id 在 `"share_uk":"..."` 里
        out["uk"] = (one(r'share_uk"\s*:\s*"?(\d+)')
                     or one(r'"uk"\s*:\s*"?(\d+)'))
    if not out["files"]:
        got = _json_array_after(text, "file_list")
        out["files"] = got if isinstance(got, list) else []
    if not out["shareid"] or not out["uk"]:
        raise NetdiskError("百度页面没解析出 shareid/uk（链接失效、要提取码，或者要登录）")
    return out


def _baidu_verify(s, shareid: str, uk: str, pwd: str) -> None:
    r = s.post("https://pan.baidu.com/share/verify",
               params={"shareid": shareid, "uk": uk, "t": str(int(time.time() * 1000)),
                       "channel": "chunlei", "web": "1", "clienttype": "0"},
               data={"pwd": pwd, "vcode": "", "vcode_str": ""},
               timeout=TIMEOUT)
    data = _payload(r, "百度")
    if data.get("errno") not in (0, None):
        raise NetdiskError(f"百度提取码不对：{data.get('errno')}")


def _baidu_verify_surl(s, surl: str, pwd: str) -> None:
    """拿 surl 走一次提取码校验（会种下 BDCLND，之后 /s/ 页面才给 file_list）。"""
    r = s.post("https://pan.baidu.com/share/verify",
               params={"surl": surl, "t": str(int(time.time() * 1000)),
                       "channel": "chunlei", "web": "1", "app_id": "250528",
                       "clienttype": "0"},
               data={"pwd": pwd, "vcode": "", "vcode_str": ""},
               headers={"Referer": f"https://pan.baidu.com/share/init?surl={surl}"},
               timeout=TIMEOUT)
    data = _payload(r, "百度")
    if data.get("errno") not in (0, None):
        raise NetdiskError(f"百度提取码不对：errno={data.get('errno')}")


def _baidu_share_page(s, url: str, passcode: str) -> str:
    """打开分享页拿 HTML。

    百度现在 /s/xxx 先 302 到 /share/init?surl=xxx，没种 BDCLND 时再 302 回 /s/，
    跟着跟就死循环（curl 报 47）。所以这里手动分步：不跟跳转 → 开提取码页 →
    POST /share/verify → 再开一次 /s/。
    """
    r = s.get(url, timeout=TIMEOUT, allow_redirects=False)
    loc = r.headers.get("Location") or ""
    if r.status_code in (301, 302, 303, 307, 308) and loc:
        if loc.startswith("/"):
            loc = "https://pan.baidu.com" + loc
        s.get(loc, timeout=TIMEOUT)                    # 提取码页：顺手把 cookie 拿全
        m = re.search(r"[?&]surl=([0-9A-Za-z_-]+)", loc)
        if passcode and m:
            _baidu_verify_surl(s, m.group(1), passcode)
        r = s.get(url, timeout=TIMEOUT, allow_redirects=False)
    for _ in range(2):                                 # 验证后再跳最多两次
        if r.status_code == 200:
            return r.text
        loc = r.headers.get("Location") or ""
        if not loc:
            break
        if loc.startswith("/"):
            loc = "https://pan.baidu.com" + loc
        r = s.get(loc, timeout=TIMEOUT, allow_redirects=False)
    return r.text if r.status_code == 200 else ""


def baidu_pick(entries: list[dict]) -> dict | None:
    """挑体积最大的那个音视频文件；文件夹跳过（单独走转存后遍历）。"""
    best, best_size = None, -1
    for e in entries:
        if int(e.get("isdir") or 0):
            continue
        name = e.get("server_filename") or ""
        size = int(e.get("size") or 0)
        if Path(name).suffix.lower() in MEDIA_EXT and size > best_size:
            best, best_size = e, size
    return best


def _baidu_token(s) -> str:
    r = s.get("https://pan.baidu.com/api/gettemplatevariable",
              params={"clienttype": "0", "app_id": "250528", "web": "1",
                      "fields": '["bdstoken"]'},
              timeout=TIMEOUT)
    data = _payload(r, "百度")
    tok = (data.get("result") or {}).get("bdstoken") or data.get("bdstoken")
    if not tok:
        raise NetdiskError("百度登录态失效了（拿不到 bdstoken），重新贴一次登录态")
    return str(tok)


def _baidu_mkdir(s, token: str, path: str) -> None:
    s.post("https://pan.baidu.com/api/create",
           params={"a": "commit", "bdstoken": token, "channel": "chunlei",
                   "app_id": "250528", "clienttype": "0", "web": "1"},
           data={"path": path, "isdir": "1", "block_list": "[]"}, timeout=TIMEOUT)


def _baidu_transfer(s, token: str, shareid: str, uk: str,
                    fs_ids: list, path: str) -> list[dict]:
    """把分享里的东西转存到自己网盘的 path，返回 [{from, to}]。"""
    r = s.post("https://pan.baidu.com/share/transfer",
               params={"shareid": shareid, "from": uk, "bdstoken": token,
                       "sekey": "", "channel": "chunlei", "app_id": "250528",
                       "clienttype": "0", "web": "1"},
               data={"fsidlist": json.dumps([int(x) for x in fs_ids]),
                     "path": path},
               timeout=TIMEOUT)
    data = _payload(r, "百度")
    errno = data.get("errno")
    if errno == -8:                                  # 目录不存在，建一下再来
        _baidu_mkdir(s, path)
        return _baidu_transfer(s, token, shareid, uk, fs_ids, path)
    if errno != 0:
        raise NetdiskError(f"百度转存失败 errno={errno}"
                           f"{'（空间满了？）' if errno == -10 else ''}")
    return (data.get("extra") or {}).get("list") or []


def _baidu_list_own(s, token: str, dir_path: str, depth: int = 0) -> list[dict]:
    r = s.get("https://pan.baidu.com/api/list",
              params={"order": "size", "desc": "1", "showempty": "0", "web": "1",
                      "page": "1", "num": "100", "dir": dir_path,
                      "bdstoken": token, "channel": "chunlei", "app_id": "250528",
                      "clienttype": "0"},
              timeout=TIMEOUT)
    data = _payload(r, "百度")
    if data.get("errno") not in (0, None):
        raise NetdiskError(f"百度列自己网盘失败 errno={data.get('errno')}")
    out: list[dict] = []
    for e in data.get("list") or []:
        item = dict(e)
        item["path"] = (dir_path.rstrip("/") + "/" + (e.get("server_filename") or ""))
        out.append(item)
        if int(e.get("isdir") or 0) and depth < 2:
            out.extend(_baidu_list_own(s, token, item["path"], depth + 1))
    return out


def _baidu_dlink_own(s, token: str, fs_id) -> str:
    r = s.get("https://pan.baidu.com/api/filemetas",
              params={"dlink": "1", "fsids": json.dumps([int(fs_id)]), "web": "1",
                      "app_id": "250528", "bdstoken": token, "channel": "chunlei",
                      "clienttype": "0"},
              timeout=TIMEOUT)
    data = _payload(r, "百度")
    lst = data.get("info") or data.get("list") or []
    if not lst:
        raise NetdiskError(f"百度没给下载地址 errno={data.get('errno')}")
    dlink = lst[0].get("dlink") or ""
    if not dlink:
        raise NetdiskError("百度下载地址是空的（可能要会员，或者这个文件被限制）")
    return dlink


def _baidu_rm(s, token: str, paths: list[str]) -> None:
    if not paths:
        return
    try:
        s.post("https://pan.baidu.com/api/filemanager",
               params={"opera": "delete", "bdstoken": token, "channel": "chunlei",
                       "app_id": "250528", "clienttype": "0", "web": "1"},
               data={"async": "0", "filelist": json.dumps(paths), "ondup": "fail"},
               timeout=TIMEOUT)
    except Exception:                                # noqa: BLE001
        pass


def fetch_baidu(url: str, outdir: Path, on_progress=None, cookie: str = "") -> tuple[Path, str]:
    """百度分享 → 取直链下载。

    两条路，先试短的那条：
    1. 自己分享出去的（或本来就转过存的）文件，`fs_id` 还是自己网盘里的那个，
       直接 `/api/filemetas?dlink=1` 就能拿直链 —— 不用转存；
    2. 别人的分享，转存到自己网盘的临时目录、取直链、下完把临时目录删掉。
    转存遇到 errno=2（文件已存在）就当第一条路能走，很多「分享自己录屏」的情况就是这样。
    """
    if not cookie:
        raise NetdiskError("百度网盘要登录才能下载：先贴一次登录态（设置里）")
    _, passcode = baidu_ids(url)
    # 分享页必须裸着开：带上登录 Cookie 会被 302 到 passport 登录页（Cookie 不完整就会被踢），
    # 不带 Cookie 才走「提取码 → file_list」。登录态只在后面调 /api 取直链时用。
    plain = _plain_session()
    page = _baidu_share_page(plain, url, passcode)
    info = baidu_page_info(page)

    entries = info["files"]
    if not entries and passcode:
        _baidu_verify(plain, info["shareid"], info["uk"], passcode)
        page = _baidu_share_page(plain, url, "")
        info = baidu_page_info(page)
        entries = info["files"]
    if not entries:
        raise NetdiskError("百度分享里没读到文件（可能要提取码，或者页面改版了）")

    s = _session(cookie, "https://pan.baidu.com/")      # 接口和直链用带指纹的会话
    token = _baidu_token(s)
    hit = baidu_pick(entries)
    dirs = [e for e in entries if int(e.get("isdir") or 0)]
    picked_name = (hit or {}).get("server_filename") or "百度网盘视频"

    def _download(fs_id: str, name: str):
        dlink = _baidu_dlink_own(s, token, fs_id)
        suffix = Path(name).suffix or ".mp4"
        dst = outdir / f"src{suffix}"
        # 百度 PCS 直链不认浏览器 UA（403 hitcode:119），且必须带 Range 才给数据
        _stream(dlink, dst, on_progress,
                headers={"Referer": "https://pan.baidu.com/disk/main",
                         "User-Agent": BAIDU_DL_UA},
                cookie=cookie, ranged=True,
                refresh=lambda: _baidu_dlink_own(s, token, fs_id))
        return dst

    # ① 直链（自己的文件 / 已经转过存的）
    if hit:
        try:
            return _download(hit["fs_id"], picked_name), picked_name
        except NetdiskError:
            pass

    # ② 转存后取直链
    tmp_dir = f"/luzhi-asr-tmp-{int(time.time())}"
    _baidu_mkdir(s, token, tmp_dir)
    try:
        if hit:
            _baidu_transfer(s, token, info["shareid"], info["uk"],
                            [hit["fs_id"]], tmp_dir)
            mine = _baidu_list_own(s, token, tmp_dir)
            chosen = next((e for e in mine
                           if (e.get("server_filename") or "") == picked_name
                           and not int(e.get("isdir") or 0)), None)
            if not chosen:
                raise NetdiskError("百度转存后没找到这个文件（空间满了或者同名冲突）")
        elif dirs:
            _baidu_transfer(s, token, info["shareid"], info["uk"],
                            [d["fs_id"] for d in dirs], tmp_dir)
            chosen = baidu_pick(_baidu_list_own(s, token, tmp_dir))
            if not chosen:
                raise NetdiskError("百度转存后没找到视频/音频文件")
            picked_name = chosen.get("server_filename") or picked_name
        else:
            raise NetdiskError("百度分享里没找到视频/音频文件")
        return _download(chosen["fs_id"], picked_name), picked_name
    finally:
        _baidu_rm(s, token, [tmp_dir])


# ---------------------------------------------------------------- 入口
EXTRACTORS = {"quark": fetch_quark, "baidu": fetch_baidu}


def fetch(url: str, outdir: str | Path, on_progress=None,
          creds: dict | None = None) -> tuple[Path, str]:
    kind = kind_of(url)
    if not kind:
        raise NetdiskError("这个网盘还不支持（现在能做夸克、百度）")
    creds = load_creds() if creds is None else creds
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    return EXTRACTORS[kind](url, outdir, on_progress, creds.get(kind, ""))


def check(kind: str, cookie: str) -> dict:
    """给设置页的「测一下」按钮用：调一个要登录才通的接口，看登录态还在不在。"""
    if kind == "quark":
        s = _session(cookie, "https://pan.quark.cn/")
        r = _qs(s, "/member")
        try:
            data = r.json()
        except Exception:                               # noqa: BLE001
            return {"ok": False, "detail": f"HTTP {r.status_code}"}
        ok = r.status_code == 200 and data.get("code") == 0
        member = (data.get("data") or {}).get("member_type") or ""
        return {"ok": ok,
                "detail": f"登录态有效（{member}）" if ok
                          else f"HTTP {r.status_code} code={data.get('code')}"}
    if kind == "baidu":
        s = _session(cookie, "https://pan.baidu.com/")
        r = s.get("https://pan.baidu.com/api/quota", timeout=TIMEOUT)
        try:
            data = r.json()
        except Exception:                               # noqa: BLE001
            return {"ok": False, "detail": f"HTTP {r.status_code}"}
        return {"ok": data.get("errno") == 0,
                "detail": "登录态有效" if data.get("errno") == 0
                          else f"errno={data.get('errno')}"}
    return {"ok": False, "detail": "不认识的网盘"}

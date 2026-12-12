import json
import shutil
import tempfile
from pathlib import Path

import pytest

import netdisk


@pytest.fixture
def tmp():
    d = Path(tempfile.mkdtemp(prefix="nd-test-"))
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------- 认链接

def test_kind_of_recognises_quark_and_baidu():
    assert netdisk.kind_of("https://pan.quark.cn/s/85f51614a9b6") == "quark"
    assert netdisk.kind_of("https://pan.baidu.com/s/1AbCdEf?pwd=8x7j") == "baidu"
    assert netdisk.kind_of("https://www.bilibili.com/video/BV1xx") is None


def test_quark_ids_takes_passcode_from_query():
    assert netdisk.quark_ids("https://pan.quark.cn/s/abc123def?pwd=8x7j") == ("abc123def", "8x7j")
    assert netdisk.quark_ids("https://pan.quark.cn/s/abc123def") == ("abc123def", "")


def test_quark_ids_rejects_non_share_link():
    with pytest.raises(netdisk.NetdiskError):
        netdisk.quark_ids("https://pan.quark.cn/list")


def test_baidu_ids_takes_passcode_from_query():
    assert netdisk.baidu_ids("https://pan.baidu.com/s/1AbC-dE?pwd=8x7j") == ("1AbC-dE", "8x7j")


# ---------------------------------------------------------------- 登录态

def test_creds_roundtrip_and_clear(tmp):
    f = tmp / "c.json"
    netdisk.save_creds({"quark": "  __puus=abc  "}, f)
    assert netdisk.load_creds(f) == {"quark": "__puus=abc"}

    netdisk.save_creds({"baidu": "BDUSS=1"}, f)
    assert netdisk.load_creds(f) == {"quark": "__puus=abc", "baidu": "BDUSS=1"}

    netdisk.save_creds({"quark": ""}, f)          # 空字符串 = 删掉
    assert netdisk.load_creds(f) == {"baidu": "BDUSS=1"}


def test_creds_ignores_unknown_service(tmp):
    f = tmp / "c.json"
    netdisk.save_creds({"115": "x"}, f)
    assert netdisk.load_creds(f) == {}


def test_creds_file_is_not_world_readable(tmp, monkeypatch):
    f = tmp / "c.json"
    seen = []
    real_chmod = netdisk.os.chmod

    def spy(path, mode):
        seen.append(mode)
        return real_chmod(path, mode)

    monkeypatch.setattr(netdisk.os, "chmod", spy)
    netdisk.save_creds({"quark": "__puus=abcdefghij"}, f)
    assert 0o600 in seen, "存登录态时要改成只有自己能读"


def test_mask_leaks_nothing_but_length():
    """页面只显示「有没有 + 多长」，一位凭证都不露。"""
    assert netdisk.mask("") == ""
    assert netdisk.mask("short") == "已设置"
    shown = netdisk.mask("__puus=1234567890abcd")
    assert shown == "已设置（21 字符）"
    assert "abcd" not in shown and "puus" not in shown


# ---------------------------------------------------------------- 挑文件

def test_quark_pick_finds_largest_media_and_skips_folder():
    entries = [
        {"file_name": "整场录屏", "file_type": 0, "size": 0, "include_items": 3},
        {"file_name": "封面.jpg", "file_type": 0, "size": 900, "fid": "a"},
        {"file_name": "小片段.mp4", "file_type": 0, "size": 100, "fid": "b"},
        {"file_name": "整场.mp4", "file_type": 0, "size": 900000, "fid": "c"},
    ]
    assert netdisk.quark_pick(entries)["fid"] == "c"


def test_baidu_pick_skips_dirs():
    entries = [
        {"server_filename": "目录", "isdir": 1, "size": "0"},
        {"server_filename": "a.mp3", "isdir": 0, "size": "20", "fs_id": 1},
        {"server_filename": "b.mp4", "isdir": 0, "size": "80", "fs_id": 2},
    ]
    assert netdisk.baidu_pick(entries)["fs_id"] == 2


# ---------------------------------------------------------------- 百度解析

def test_baidu_page_info_from_yundata():
    html = ('<script>window.yunData = {};'
            'yunData.setData({"shareid":123456,"uk":9876543});</script>')
    assert netdisk.baidu_page_info(html) == {
        "shareid": "123456", "uk": "9876543", "files": [],
    }


def test_baidu_page_info_falls_back_to_regex():
    html = '"shareid":321,"uk":"7654321","sign":"cafe","timestamp":1700000000123'
    info = netdisk.baidu_page_info(html)
    assert info["shareid"] == "321"
    assert info["uk"] == "7654321"


def test_baidu_page_info_raises_when_nothing_found():
    with pytest.raises(netdisk.NetdiskError):
        netdisk.baidu_page_info("<html>请先登录</html>")


def test_baidu_page_info_reads_file_list_embedded_in_script():
    """新版分享页把文件表直接写进 script，不需要 sign/timestamp。"""
    html = ('<script>window.yunData={};'
            'require(["function-widget-1"],function(M){'
            'M.context.call("init",{"shareid":26621584691,"uk":3000279091,'
            '"file_list":[{"fs_id":955437666599918,"isdir":0,"size":188811135,'
            '"server_filename":"Screenrecorder-2026-11-12-12-33-14-680.mp4"}]})});'
            '</script>')
    info = netdisk.baidu_page_info(html)
    assert info["shareid"] == "26621584691"
    assert info["uk"] == "3000279091"
    assert [f["server_filename"] for f in info["files"]] == [
        "Screenrecorder-2026-11-12-12-33-14-680.mp4"]


def test_json_array_after_ignores_brackets_inside_strings():
    txt = 'xx "file_list":[{"n":"a[1].mp4","s":3}] yy "other":[9]'
    assert netdisk._json_array_after(txt, "file_list") == [{"n": "a[1].mp4", "s": 3}]


def test_json_array_after_returns_none_when_missing():
    assert netdisk._json_array_after("nothing here", "file_list") is None


# ---------------------------------------------------------------- 入口

def test_fetch_rejects_unsupported_disk(tmp):
    with pytest.raises(netdisk.NetdiskError) as e:
        netdisk.fetch("https://www.lanzou.com/abc", tmp, creds={})
    assert "还不支持" in str(e.value)


def test_fetch_quark_without_login_says_needs_login(tmp, monkeypatch):
    monkeypatch.setattr(netdisk, "quark_stoken", lambda *a, **k: "st")
    monkeypatch.setattr(netdisk, "quark_list", lambda *a, **k: [
        {"file_name": "a.mp4", "file_type": 0, "size": 10, "fid": "f1"}])
    with pytest.raises(netdisk.NetdiskError) as e:
        netdisk.fetch("https://pan.quark.cn/s/abc", tmp, creds={"quark": ""})
    assert "登录" in str(e.value)


# ---------------------------------------------------------------- 百度整条路

class _Page:
    def __init__(self, text, status_code=200, headers=None):
        self.text = text
        self.status_code = status_code
        self.headers = headers or {}


_SHARE_PAGE = ('<script>M.context.call("init",{"shareid":26621584691,'
               '"uk":3000279091,"file_list":[{"fs_id":111,"isdir":0,'
               '"size":188811135,"server_filename":"录屏.mp4"}]})</script>')


def _wire_baidu(monkeypatch, seen, dlink_results, transfer_ok=True):
    """把百度那串网络调用全换成假的，只留 fetch_baidu 自己的编排逻辑。"""
    monkeypatch.setattr(netdisk, "_plain_session",
                        lambda cookie="", referer="https://pan.baidu.com/": type("S", (), {
                            "get": lambda self, url, **kw: _Page(_SHARE_PAGE),
                            "post": lambda self, url, **kw: _Page("{}")})())
    monkeypatch.setattr(netdisk, "_session",
                        lambda cookie, origin: type("S", (), {
                            "get": lambda self, url, **kw: _Page(_SHARE_PAGE)})())
    monkeypatch.setattr(netdisk, "_baidu_token", lambda s: "TOK")
    monkeypatch.setattr(netdisk, "_baidu_mkdir",
                        lambda s, tok, path: seen.update(dir=path))
    if transfer_ok:
        monkeypatch.setattr(netdisk, "_baidu_transfer",
                            lambda s, tok, sid, uk, ids, path: (
                                seen.update(transfer=(sid, uk, ids, path))
                                or [{"from": "111", "to": "222"}]))
    monkeypatch.setattr(netdisk, "_baidu_list_own",
                        lambda s, tok, path, depth=0: [
                            {"fs_id": "222", "server_filename": "录屏.mp4",
                             "isdir": 0, "size": "188811135",
                             "path": path + "/录屏.mp4"}])
    results = list(dlink_results)

    def fake_dlink(s, tok, fs_id):
        seen.setdefault("dlink_calls", []).append(fs_id)
        r = results.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(netdisk, "_baidu_dlink_own", fake_dlink)
    monkeypatch.setattr(netdisk, "_baidu_rm",
                        lambda s, tok, paths: seen.update(rm=list(paths)))

    def fake_stream(url, dst, on_progress, headers=None, cookie="",
                    ranged=False, refresh=None):
        seen["stream"] = (url, headers, ranged)
        seen["refresh"] = refresh
        dst.write_bytes(b"mp4bytes")

    monkeypatch.setattr(netdisk, "_stream", fake_stream)


def test_fetch_baidu_own_share_downloads_directly_without_transfer(tmp, monkeypatch):
    """自己分享出去的录屏：fs_id 还是自己网盘里的，直接取直链，不转存、不删东西。"""
    seen: dict = {}
    _wire_baidu(monkeypatch, seen, ["https://d/x.mp4"])

    path, name = netdisk.fetch(
        "https://pan.baidu.com/s/1hPjWRFhbnNK88qD3d-PMbw?pwd=7b9d", tmp,
        creds={"baidu": "BDUSS=x"})

    assert name == "录屏.mp4"
    assert path.read_bytes() == b"mp4bytes"
    assert seen["dlink_calls"] == [111]
    assert "transfer" not in seen
    assert "rm" not in seen
    assert seen["stream"][1]["Referer"] == "https://pan.baidu.com/disk/main"
    assert seen["stream"][1]["User-Agent"] == netdisk.BAIDU_DL_UA
    assert seen["stream"][2] is True          # 必须带 Range，否则 PCS 403


def test_baidu_share_page_verifies_passcode_after_302_instead_of_looping(monkeypatch):
    """百度 /s/ 会 302 到 /share/init；没种 BDCLND 时跟跳转会死循环（curl 47）。
    正确做法：不跟跳转 → 开提取码页 → POST verify → 再开一次 /s/。
    """
    calls: list = []

    class S:
        def __init__(self):
            self.n = 0

        def get(self, url, **kw):
            calls.append(("get", url, kw.get("allow_redirects")))
            self.n += 1
            if self.n == 1:
                return _Page("", 302, {"Location": "/share/init?surl=hPjW&pwd=7b9d"})
            if self.n == 2:
                return _Page("<html>提取码页</html>")
            return _Page(_SHARE_PAGE)

    s = S()
    monkeypatch.setattr(netdisk, "_baidu_verify_surl",
                        lambda ss, surl, pwd: calls.append(("verify", surl, pwd)))
    html = netdisk._baidu_share_page(s, "https://pan.baidu.com/s/1hPjW?pwd=7b9d", "7b9d")

    assert "file_list" in html
    assert ("verify", "hPjW", "7b9d") in calls
    assert all(c[2] is False for c in calls
               if c[0] == "get" and "/s/1" in c[1])   # /s/ 那两次都不跟跳转


def test_baidu_share_page_returns_empty_when_it_never_gets_200(monkeypatch):
    """真跳不到 200 时别死循环，返回空串让上层报「没读到文件」。"""
    class S:
        def get(self, url, **kw):
            return _Page("", 302, {"Location": "https://pan.baidu.com/s/1hPjW"})

    assert netdisk._baidu_share_page(S(), "https://pan.baidu.com/s/1hPjW", "") == ""


def test_dedupe_cookie_keeps_first_of_duplicate_names():
    """浏览器导出的登录态里同名 cookie 可能重复（不同子域各一份），必须去重。"""
    raw = "BDUSS=a; STOKEN=t1; BAIDUID=b; STOKEN=t2; __puus=p; STOKEN=t3"
    assert netdisk._dedupe_cookie(raw) == "BDUSS=a; STOKEN=t1; BAIDUID=b; __puus=p"


def test_baidu_page_info_takes_share_uk_not_the_decoy_uk_zero():
    """新版分享页里有个 `"uk":0` 的干扰项，真的分享者 id 在 `"share_uk"`。"""
    html = ('<script>{"locals":{"share":["self","loginstate","share_uk","shareid"]},'
            '"uk":0,"share_uk":"3000279091","shareid":26621584691,'
            '"file_list":[{"fs_id":111,"isdir":0,"size":5,"server_filename":"a.mp4"}]}'
            '</script>')
    info = netdisk.baidu_page_info(html)
    assert info["uk"] == "3000279091"
    assert info["shareid"] == "26621584691"
    assert len(info["files"]) == 1


def test_fetch_baidu_others_share_transfers_then_downloads_then_cleans_up(tmp, monkeypatch):
    """别人的分享：直链被拒 → 转存到临时目录 → 取直链 → 下完删掉临时目录。"""
    seen: dict = {}
    _wire_baidu(monkeypatch, seen,
                [netdisk.NetdiskError("不是你的文件"), "https://d/y.mp4"])

    path, name = netdisk.fetch("https://pan.baidu.com/s/x", tmp,
                               creds={"baidu": "BDUSS=x"})

    assert name == "录屏.mp4"
    assert path.read_bytes() == b"mp4bytes"
    assert seen["dlink_calls"] == [111, "222"]
    assert seen["dir"].startswith("/luzhi-asr-tmp-")
    assert seen["transfer"][2:] == ([111], seen["dir"])
    assert seen["rm"] == [seen["dir"]]


def test_fetch_baidu_cleans_tmp_dir_even_when_download_fails(tmp, monkeypatch):
    seen: dict = {}
    _wire_baidu(monkeypatch, seen,
                [netdisk.NetdiskError("不是你的文件"),
                 netdisk.NetdiskError("会员才行")])

    with pytest.raises(netdisk.NetdiskError):
        netdisk.fetch("https://pan.baidu.com/s/x", tmp, creds={"baidu": "B=1"})
    assert seen["rm"] and seen["rm"][0].startswith("/luzhi-asr-tmp-")



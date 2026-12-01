# -*- coding: utf-8 -*-
"""Perchance 渠道适配器：免费无限生图反代。

协议来源（2026-12-01 逆向，源码实锤，不是文档猜测）：
- eeemoon/perchance imagegen.py：BASE_URL =
  https://image-generation.perchance.org/api；POST /generate 时全部参数
  放 query（prompt、negativePrompt、userKey、__cache_bust、seed、
  resolution、guidanceScale、channel=ai-text-to-image-generator、
  subChannel=public、requestId）；status=success 时取 imageId，
  其它（queued）隔 4 秒重发同一请求，直到超时；invalid_key / invalid_data
  立刻报错；取图 GET /downloadTemporaryImage?imageId=。
- 分辨率取该库的三档：square 512x512、portrait 512x768、landscape 768x512。
  较新的 wrapper（akashayguta/perchance-image-api）默认 768x768，
  但 512 档是源码库实测可用的，保守取 512 档。
- userKey 从 /verifyUser 响应体里拿，需要在真实浏览器里现铸 Turnstile
  token 后由页面自己的 JS 调 verifyUser；本适配器不自己铸 token。
- createTicket 不在基本生成流程里（eeemoon 的 image() 没调它），不发。
- 上游模型名未公开（第三方称 SD 系），不编造模型名；模型列表只列一个
  perchance/image，风格参数暂不支持（风格表未接入，不假装映射）。

出口现状（2026-12-01 实测，决定性）：
- AWS 直连、WARP（两个出口 IP）、沙箱出口调 generate 与 verifyUser 全回
  Cloudflare "Just a moment" 403，从未走到 API 逻辑；有 key 也一样。
- 所以本适配器全部 API 调用走网关自有代理池轮询（channels/solver.py 的
  ProxyRotator，现读 data/proxies.txt），池空时仍会走直连/WARP 试一次，
  但那两条路实测已被拦，最终报错会明说“需干净代理”。
- 全部出口都 403 时不再无限重试：每个 API 调用最多换 5 个池代理 + WARP
  一次 + 直连一次，随后 502 明说上游 Cloudflare 拦截与解决办法。

注意：该站允许生成和展示成人内容（爸爸 2026-12-01 指出），网关原样透传
提示词、不做内容过滤。maybeNsfw 标志由上游返回，网关不记录、不拦截。

userKey（凭证）：
- 环境变量 PERCHANCE_USER_KEY 优先，否则 data/perchance_userkey.txt
  （600，每次调用现读，不用重启；文件不存在 = 未配置）。
- 缺 key 时 503 明说文件路径与手工取 key 的办法；invalid_key 时 401
  直报，不静默重试、不自动删文件。
- key 值只在内存里拼参数，绝不进日志、绝不进 /api/* 的任何返回；
  credential_status 只返回 mode 与 userkey_present 两个布尔级字段。
"""
from __future__ import annotations

import base64
import json
import os
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from .solver import ProxyRotator

BASE_URL = "https://image-generation.perchance.org/api"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36")
WARP_SOCKS = os.environ.get("PERCHANCE_WARP_SOCKS", "127.0.0.1:1080")
# 每个 API 调用最多换几个池代理（每个代理 = 不同出口 IP；403 是按 IP 拦的，
# 换代理才有意义；超过 5 个再换收益极低，直接报拦截更诚实）。
MAX_POOL_ROTATIONS = 5
# generate 轮询间隔（eeemoon 库实测 4 秒）。
POLL_INTERVAL_S = 4.0

# 比例 → 上游 resolution（eeemoon 库三档，512 系）。
RESOLUTIONS = {
    "1:1": "512x512",
    "3:4": "512x768",
    "4:3": "768x512",
    "9:16": "512x768",
    "16:9": "768x512",
}


def size_for(aspect_ratio):
    """比例 → (resolution 串, width, height)，供 main.py 记历史用。"""
    ar = (aspect_ratio or "1:1").strip()
    res = RESOLUTIONS.get(ar, "512x512")
    w, h = res.split("x")
    return res, int(w), int(h)


class UpstreamError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


class ProxyTransportError(Exception):
    pass


def _key_file():
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "data", "perchance_userkey.txt")


def load_userkey():
    """env 优先，否则 data/perchance_userkey.txt（现读）；缺失返回 ""。"""
    k = os.environ.get("PERCHANCE_USER_KEY", "").strip()
    if k:
        return k
    try:
        with open(_key_file(), encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def _is_cf_block(status, body):
    """Cloudflare 拦截页特征：403/503 + Just a moment / Attention Required。"""
    if status not in (403, 503):
        return False
    text = body[:2000].decode("utf-8", "ignore") if isinstance(body, (bytes, bytearray)) else str(body)[:2000]
    return ("Just a moment" in text or "Attention Required" in text
            or "error code: 403" in text or "cf-challenge" in text.lower())


def _request(method, url, params, timeout, proxy=None):
    """一次 HTTP 调用，返回 (status, body_bytes, content_type)。
    proxy=None 走直连；http/https 代理走 urllib 原生 ProxyHandler；
    socks5 走 curl -K（凭证与 URL 写 600 临时配置，绝不上命令行）。
    传输层失败（连不上代理/上游）抛 ProxyTransportError；
    上游 HTTP 状态原样返回，由调用方分发（403-CF、200-JSON 等）。"""
    full = url + "?" + urllib.parse.urlencode(params)
    headers = {"User-Agent": UA, "Origin": "https://perchance.org",
               "Referer": "https://perchance.org/ai-text-to-image-generator",
               "Accept": "application/json"}
    if proxy:
        u = urllib.parse.urlparse(proxy)
        if u.scheme in ("socks5", "socks5h"):
            return _request_via_socks(method, full, headers, timeout, proxy)
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        req = urllib.request.Request(full, data=b"" if method == "POST" else None,
                                     headers=headers, method=method)
        try:
            with opener.open(req, timeout=min(timeout, 30)) as resp:
                return resp.status, resp.read(), resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            try:
                body = e.read()
            except Exception:
                body = b""
            return e.code, body, e.headers.get("Content-Type", "")
        except Exception as e:
            raise ProxyTransportError(f"代理请求失败: {type(e).__name__}: {str(e)[:200]}")
    req = urllib.request.Request(full, data=b"" if method == "POST" else None,
                                 headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(), resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        try:
            body = e.read()
        except Exception:
            body = b""
        return e.code, body, e.headers.get("Content-Type", "")
    except Exception as e:
        raise ProxyTransportError(f"直连请求失败: {type(e).__name__}: {str(e)[:200]}")


def _request_via_socks(method, url, headers, timeout, socks_url):
    """经指定 SOCKS5 出口调用（本机 WARP 与池子 socks5 共用）。
    凭证与 URL 一律写 600 临时配置文件走 curl -K，绝不上命令行，用完即删。
    POST 用 request="POST" + data=""（实测：无 data 时 curl 不发 Content-Length，
    部分服务端会拒；data="" 时发 Content-Length: 0）。"""
    import subprocess
    import tempfile
    cap = min(timeout, 30)
    cfg = None
    try:
        fd, cfg = tempfile.mkstemp(prefix="perchance-socks-", suffix=".cfg")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(f'url = "{url}"\n')
            f.write(f'socks5-hostname = "{socks_url}"\n')
            for k, v in headers.items():
                f.write(f'header = "{k}: {v}"\n')
            if method == "POST":
                f.write('request = "POST"\n')
                f.write('data = ""\n')
            f.write("silent = true\n")
            f.write(f"max-time = {cap}\n")
        out = subprocess.run(["curl", "-K", cfg, "-w", "\n%{http_code}"],
                             capture_output=True, timeout=cap + 5)
    except Exception as e:
        raise ProxyTransportError(f"SOCKS 调用失败: {type(e).__name__}")
    finally:
        if cfg:
            try:
                os.unlink(cfg)
            except Exception:
                pass
    body = out.stdout or b""
    try:
        *data_parts, code_line = body.rsplit(b"\n", 1)
        code = int(code_line.strip())
        data = b"\n".join(data_parts)
    except Exception:
        raise ProxyTransportError("SOCKS 返回解析失败")
    if out.returncode != 0 or code == 0:
        raise ProxyTransportError(f"SOCKS 调用失败: curl={out.returncode} HTTP={code}")
    return code, data, ""


def _egress_candidates(preferred=None):
    """本次调用的出口候选顺序：preferred（上次成功的出口）→ 池代理轮询
    （最多 5 个）→ WARP → 直连。池空时直接是 [WARP, None]。
    返回 list，元素为 proxy 字符串或 None。"""
    cands = []
    if preferred is not None and preferred not in cands:
        cands.append(preferred)
    try:
        rot = ProxyRotator()
        n = min(rot.count(), MAX_POOL_ROTATIONS)
        for _ in range(n):
            p = rot.next()
            if p and p not in cands:
                cands.append(p)
    except Exception:
        pass
    cands.append("socks5://" + WARP_SOCKS)
    cands.append(None)
    return cands


def _call_json(method, url, params, timeout, preferred=None):
    """带出口轮换的 JSON API 调用：返回 (parsed_dict, used_proxy)。
    preferred 出口先试，随后池代理/WARP/直连依次试，CF 403 与传输失败都换
    下一个出口；全部出口都拦时 502 明说需干净代理。
    非 200 非 CF 的状态原样报。"""
    last_err = None
    for proxy in _egress_candidates(preferred=preferred):
        try:
            status, body, _ctype = _request(method, url, params, timeout, proxy)
        except ProxyTransportError as e:
            last_err = str(e)
            continue
        if _is_cf_block(status, body):
            last_err = f"Cloudflare 403（出口 {proxy or '直连'} 被拦）"
            continue
        if status != 200:
            raise UpstreamError(status, f"上游服务错误 ({status}): {body[:300].decode('utf-8', 'ignore')}")
        try:
            return json.loads(body.decode("utf-8")), proxy
        except Exception:
            raise UpstreamError(502, f"上游返回非 JSON: {body[:300].decode('utf-8', 'ignore')}")
    raise UpstreamError(502, "perchance 上游 Cloudflare 拦截：全部出口（池代理、WARP、直连）均被 403。"
                        "解决办法：往网关代理池（/console 代理池页）导入干净出口代理后再试。"
                        + (f"（最后一次：{last_err}）" if last_err else ""))


def _download_image(image_id, timeout, egress):
    """取图（与生成同出口，imageId 稳定、可重试）。返回 b64 字符串。"""
    url = BASE_URL + "/downloadTemporaryImage"
    params = {"imageId": image_id}
    # 同出口先试一次（egress=None 时就是直连）；不行再走全轮换（下载是幂等的）。
    cands = [egress] + [p for p in _egress_candidates() if p != egress]
    last_err = None
    for proxy in cands:
        try:
            status, body, ctype = _request("GET", url, params, timeout, proxy)
        except ProxyTransportError as e:
            last_err = str(e)
            continue
        if _is_cf_block(status, body):
            last_err = f"Cloudflare 403（出口 {proxy or '直连'} 被拦）"
            continue
        if status != 200:
            raise UpstreamError(status, f"取图失败 ({status}): {body[:200].decode('utf-8', 'ignore')}")
        if not body or body[:1] == b"{":
            raise UpstreamError(502, f"取图返回非图片: {body[:200].decode('utf-8', 'ignore')}")
        return base64.b64encode(body).decode()
    raise UpstreamError(502, "perchance 取图被 Cloudflare 拦截：全部出口均 403，需干净出口代理。"
                        + (f"（最后一次：{last_err}）" if last_err else ""))


class PerchanceChannel:
    name = "perchance"

    def __init__(self, spec):
        self.spec = spec or {}
        self.timeout = int((spec or {}).get("timeout") or 180)

    def credential_status(self):
        return {"mode": "userkey-file", "userkey_present": bool(load_userkey())}

    def generate(self, prompt, aspect_ratio="1:1", steps=None, seed=0,
                 negative_prompt="", model=None, size=None, width=None,
                 height=None, style=None, enhance_prompt=False, images=None,
                 **kw):
        if images:
            raise UpstreamError(400, "perchance 只支持文生图，不支持图生图（上游没有图片编辑端点）。")
        # style 暂不支持：风格表未接入，不假装映射；提示词原样透传。
        key = load_userkey()
        if not key:
            raise UpstreamError(
                503, "perchance 需要 userKey，未配置：请在浏览器里打开 "
                "https://perchance.org/ai-text-to-image-generator 生成一次，"
                "从浏览器开发者工具的网络请求里找到 /verifyUser 响应中的 userKey，"
                "写入网关 data/perchance_userkey.txt（600）后重试；"
                "或等求解器拿到该页的 Turnstile sitekey 后自动获取。")
        res, _w, _h = size_for(aspect_ratio)
        # seed：网关 0 表示“未指定”，Perchance 里 -1 才是随机。
        seed_val = -1 if not seed else int(seed)
        deadline = time.time() + self.timeout
        used_proxy = None
        while True:
            params = {
                "prompt": prompt,
                "negativePrompt": negative_prompt or "",
                "userKey": key,
                "__cache_bust": random.random(),
                "seed": seed_val,
                "resolution": res,
                "guidanceScale": 7.0,
                "channel": "ai-text-to-image-generator",
                "subChannel": "public",
                "requestId": random.random(),
            }
            # 排队重发时优先用上次成功的出口（它已证明没被 CF 拦）。
            data, used_proxy = _call_json("POST", BASE_URL + "/generate", params,
                                          timeout=self.timeout, preferred=used_proxy)
            status = data.get("status")
            if status == "success":
                image_id = data.get("imageId")
                if not image_id:
                    raise UpstreamError(502, "上游 success 但未返回 imageId")
                return _download_image(image_id, timeout=self.timeout, egress=used_proxy)
            if status == "invalid_key":
                raise UpstreamError(401, "perchance userKey 已失效：请重新从浏览器取 "
                                        "userKey 写入 data/perchance_userkey.txt 后重试。")
            if status == "invalid_data":
                raise UpstreamError(400, "perchance 拒绝请求参数（invalid_data）："
                                        "请检查提示词与分辨率是否在上游允许范围内。")
            # queued / 其它：隔 4 秒重发（与 eeemoon 库一致）。
            if time.time() + POLL_INTERVAL_S > deadline:
                raise UpstreamError(504, f"perchance 生成超时（>{self.timeout} 秒）："
                                         "上游一直在排队，未出图。")
            time.sleep(POLL_INTERVAL_S)

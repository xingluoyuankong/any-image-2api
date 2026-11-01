# -*- coding: utf-8 -*-
"""Pollinations 渠道适配器：公开 API 反代，apikey 优先、无 key 匿名回落。

2026-10-30 从 AWS 实测（不是文档猜测），结论如下，适配器按结论写，不假装：
- gen 端点 https://gen.pollinations.ai/image/{prompt}：
  * 有 key 时：Authorization: Bearer <key>，模型、seed、宽高都可传。
  * 无 key 时：flux 基本可用但偶发 401，且**不能传 seed 参数**——
    传了 seed（任何值）立刻回 401 UNAUTHORIZED；z-image-turbo、sana、
    dreamshaper 等无 key 时同样 401，哪怕 /models 里 paid_only=False。
    klein 匿名时断时续（早段两次 200，后半程直连与网关连续 401），
    故暂不进模型列表，有 key 后再实测加回。
    无 key 时 gen 默认 seed=42，宽高可传。
  * gen 401 时明报错，不静默回落到匿名——回落会把 key 失效藏起来，
    还会把模型偷换成 sana。
- legacy 端点 https://image.pollinations.ai/prompt/{prompt}：
  * 无 key 匿名 200，model 参数会被上游忽略，实际出图是 sana
    （Exif manufacturer=sana），宽高基本照用，但正方形会被钳到 768x768
    （1024x1024 请求实测回 768x768；512x512、1024x576 照原样）。
  * 所以 legacy 只用来兜底 sana 这一个模型，不用来冒充 flux/klein。
- 模型列表只列实测过的 2 个：pollinations/flux
  （gen 匿名）、pollinations/sana（legacy 匿名）。klein 暂不进列表，
  但适配器仍支持它（有 key 时 actual_model 会走 gen）。有 key 后 gen 的
  16 个免费模型（/models 里 paid_only=False 的那批）要等拿 key 实测
  后再扩列表，现在不先写进列表冒充可用。
- 图生图：本渠道暂不支持 images 输入，400 明说，不假装能走。

凭证（apikey 优先）：
- 环境变量 POLLINATIONS_API_KEY 优先，否则 data/pollinations_api_key.txt
  （600，每次调用现读，不用重启；文件不存在 = 匿名模式）。
- key 值只在内存里拼头，绝不进日志、绝不进 /api/* 的任何返回；
  credential_status 只返回 mode 与 key_present 两个布尔级字段。
"""
from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

GEN_BASE = "https://gen.pollinations.ai"
LEGACY_BASE = "https://image.pollinations.ai"
WARP_SOCKS = os.environ.get("POLLINATIONS_WARP_SOCKS", "127.0.0.1:1080")

# gen 匿名实测可用的模型（无 seed）；其余 gen 模型无 key 时 401
GEN_ANON_MODELS = ("flux", "klein")
# 网关模型名 -> gen/legacy 上游模型名（网关名与上游 alias 保持一致，不另造映射）
MODEL_ALIASES = {
    "flux": "flux",
    "flux.1-schnell": "flux",
    "klein": "klein",
    "flux-klein": "klein",
    "flux.2-klein-4b": "klein",
    "sana": "sana",
    "dreamshaper": "sana",
    "dreamshaper-8-lcm": "sana",
    "z-image-turbo": "z-image-turbo",
    "z-image": "z-image-turbo",
    "zimage": "z-image-turbo",
}

SIZE_PRESETS = {
    "1:1": (1024, 1024), "16:9": (1024, 576), "9:16": (576, 1024),
    "21:9": (1024, 448), "4:3": (1024, 768), "3:2": (1024, 682),
    "2:3": (682, 1024), "4:5": (800, 1000),
}

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


class UpstreamError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


class ProxyTransportError(Exception):
    """代理本身连不上（死代理/超时）：与上游 HTTP 状态区分开，调用方轮换
    下一个代理或回落直连，不走 5xx 等待逻辑。"""


def load_pool_proxies():
    """池子现读现用：data/proxies.txt，每行一个代理 URL；只收格式对的
    （协议 + 主机 + 端口，无空白/引号），其余跳过。控制台改动立即生效，
    不用重启。凭证只在内存，绝不记日志。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, "data", "proxies.txt")
    try:
        with open(path, encoding="utf-8") as f:
            lines = [ln.strip() for ln in f if ln.strip() and not ln.strip().startswith("#")]
    except Exception:
        return []
    out = []
    for raw in lines:
        try:
            u = urllib.parse.urlparse(raw)
            if u.scheme not in ("http", "https", "socks5", "socks5h"):
                continue
            if not u.hostname or not u.port:
                continue
            if any(c in raw for c in " \t\r\n\"'"):
                continue
            out.append(raw)
        except Exception:
            continue
    return out


_POOL_LOCK = threading.Lock()
_POOL_IDX = 0


def next_pool_proxy():
    """全局轮询：每次调用返回池子里的下一个；池空返回 None。"""
    pool = load_pool_proxies()
    if not pool:
        return None
    global _POOL_IDX
    with _POOL_LOCK:
        proxy = pool[_POOL_IDX % len(pool)]
        _POOL_IDX += 1
    return proxy


def _rotate_proxy(current, tried):
    """本调用内找下一个没试过的代理：从 current 之后按池子顺序找一圈；
    没有返回 None（不再重复试同一个桶）。不碰全局轮询计数。"""
    pool = load_pool_proxies()
    if not pool:
        return None
    if current in pool:
        start = pool.index(current) + 1
        ordered = pool[start:] + pool[:start]
    else:
        ordered = pool
    for nxt in ordered:
        if nxt not in tried:
            return nxt
    return None


def load_api_key():
    """apikey 优先：环境变量 > data/pollinations_api_key.txt；都没有 = None（匿名）。"""
    env = os.environ.get("POLLINATIONS_API_KEY", "").strip()
    if env:
        return env
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, "data", "pollinations_api_key.txt")
    try:
        with open(path, encoding="utf-8") as f:
            key = f.read().strip()
        return key or None
    except Exception:
        return None


def normalize_model(model):
    """网关模型串 -> 上游模型名；未知名落到 flux（gen 匿名可用），不报错冒充。"""
    s = (model or "").strip().lower()
    if "/" in s:
        s = s.split("/", 1)[1]
    if ":" in s:
        s = s.split(":", 1)[1]
    return MODEL_ALIASES.get(s, "flux")


def actual_model(model, key_present):
    """do_generate 与适配器共用的纯函数：决定本次实际走哪个上游模型。

    有 key：按请求模型走 gen；无 key：flux/klein 走 gen，其余一律走 legacy sana。
    """
    m = normalize_model(model)
    if key_present:
        return m
    if m in GEN_ANON_MODELS:
        return m
    return "sana"


def resolve_size(size=None, aspect_ratio=None, width=None, height=None):
    """显式宽高 > size WxH > aspect_ratio 预设 > 默认 1024x1024。"""
    if width and height:
        try:
            w, h = int(width), int(height)
            if w > 0 and h > 0:
                return (w, h)
        except Exception:
            pass
    if size:
        try:
            w, h = size.split("x")
            w, h = int(w), int(h)
            if w > 0 and h > 0:
                return (w, h)
        except Exception:
            pass
    if aspect_ratio and aspect_ratio in SIZE_PRESETS:
        return SIZE_PRESETS[aspect_ratio]
    return (1024, 1024)


def _fetch_image(url, headers, timeout, proxy=None):
    """取图：proxy 为 None 走直连；http/https 代理走 urllib 原生
    ProxyHandler（凭证在 handler 里，不上命令行）；socks5 走 curl。
    上游 HTTP 状态原样抛 UpstreamError；代理本身连不上抛
    ProxyTransportError（调用方轮换/回落直连）。"""
    if proxy:
        u = urllib.parse.urlparse(proxy)
        if u.scheme in ("socks5", "socks5h"):
            return _fetch_via_socks(url, headers, timeout, proxy)
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        req = urllib.request.Request(url, headers=headers)
        try:
            with opener.open(req, timeout=min(timeout, 30)) as resp:
                data = resp.read()
                ctype = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            text = ""
            try:
                text = e.read().decode("utf-8", "ignore")[:300]
            except Exception:
                pass
            raise UpstreamError(e.code, f"上游服务错误 ({e.code}): {text}")
        except Exception as e:
            raise ProxyTransportError(f"代理请求失败: {type(e).__name__}: {str(e)[:200]}")
        if not data:
            raise UpstreamError(502, "上游返回空图")
        if ctype.startswith("application/json"):
            raise UpstreamError(502, f"上游返回非图片: {data[:300].decode('utf-8', 'ignore')}")
        return base64.b64encode(data).decode()
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
            ctype = resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        text = ""
        try:
            text = e.read().decode("utf-8", "ignore")[:300]
        except Exception:
            pass
        raise UpstreamError(e.code, f"上游服务错误 ({e.code}): {text}")
    except Exception as e:
        raise UpstreamError(502, f"上游请求失败: {type(e).__name__}: {str(e)[:300]}")
    if not data:
        raise UpstreamError(502, "上游返回空图")
    if ctype.startswith("application/json"):
        raise UpstreamError(502, f"上游返回非图片: {data[:300].decode('utf-8', 'ignore')}")
    return base64.b64encode(data).decode()


def _fetch_via_socks(url, headers, timeout, socks_url):
    """经指定 SOCKS5 出口取图（本机 WARP 与池子 socks5 共用）。
    凭证与 URL 一律写 600 临时配置文件走 curl -K，绝不上命令行
    （ps 不可见），用完即删；key 用户不走这条路（key 绝不进 curl 配置）。
    异常分两类：代理本身连不上（curl 失败/HTTP 0）抛 ProxyTransportError
    （调用方轮换/回落）；上游经代理返回的 HTTP 状态抛 UpstreamError
    （调用方按状态分发：402 换桶、401 直报、5xx 退避）。"""
    if headers.get("Authorization"):
        raise UpstreamError(502, "key 用户不走 SOCKS 出口")
    import subprocess
    import tempfile
    cap = min(timeout, 30)
    cfg = None
    try:
        fd, cfg = tempfile.mkstemp(prefix="poll-socks-", suffix=".cfg")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(f'url = "{url}"\n')
            f.write(f'socks5-hostname = "{socks_url}"\n')
            f.write(f'header = "User-Agent: {headers.get("User-Agent", UA)}"\n')
            f.write("silent = true\n")
            f.write(f"max-time = {cap}\n")
        out = subprocess.run(["curl", "-K", cfg, "-w", "\n%{http_code}"],
                             capture_output=True, timeout=cap + 5)
    except Exception as e:
        raise ProxyTransportError(f"SOCKS 取图失败: {type(e).__name__}")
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
        # curl 根本没连上代理/上游：这是代理本身的问题，调用方轮换/回落，
        # 绝不能当成上游 5xx 去等（否则死代理会白白烧掉 32 秒退避）。
        raise ProxyTransportError(f"SOCKS 取图失败: curl={out.returncode} HTTP={code}")
    if code != 200:
        raise UpstreamError(code, f"SOCKS 取图 HTTP {code}")
    if not data or data[:1] == b"{":
        raise UpstreamError(502, "SOCKS 返回非图片")
    return base64.b64encode(data).decode()


def _fetch_retry(url, headers, timeout):
    """重试策略（2026-11-01 实测定型，池子轮询版）：
    - 初始出口：池子非空时用轮询出的下一个代理，池空时直连；池子现读现用。
    - 代理本身连不上：立刻轮换下一个（每调用最多 2 次轮换），轮换用完回落
      直连；不等待、不给池子加冷却/拉黑，纯轮换。
    - 401 不重试、立刻原样报错：gen 匿名 401 已是常态拒绝（25 次重试 0 转
      成功），且换 WARP 出口实测仍 401，说明与 IP 无关。
    - 402 按顺序换桶：先轮换池子代理（不同代理 = 不同桶），再试本机 WARP
      出口（匿名专用，免等），最后按服务器 Retry after 等再试（最多 2 次、
      单次 ≤60 秒、累计 ≤60 秒；等的是直接桶的回补，等完走直连）。
    - 5xx（500/502/503/504）退避重试 5 次（隔 2/5/10/15 秒）：5xx 是真瞬时错。
    注意不静默回落 legacy：回落会把 key 失效藏起来，还会把模型偷换成 sana。"""
    delays_5xx = (2, 5, 10, 15)
    slept = 0.0
    n_402 = 0
    i_5xx = 0
    warp_tried = False
    rotations = 0
    proxy = next_pool_proxy()
    tried = {proxy} if proxy else set()
    while True:
        try:
            return _fetch_image(url, headers, timeout, proxy)
        except ProxyTransportError:
            if rotations < 2:
                nxt = _rotate_proxy(proxy, tried)
                if nxt:
                    rotations += 1
                    proxy = nxt
                    tried.add(nxt)
                    continue
            if proxy is not None:
                proxy = None
                continue
            raise UpstreamError(502, "直连请求失败")
        except UpstreamError as e:
            if e.status == 402:
                if rotations < 2:
                    nxt = _rotate_proxy(proxy, tried)
                    if nxt:
                        rotations += 1
                        proxy = nxt
                        tried.add(nxt)
                        continue
                if not warp_tried and not headers.get("Authorization"):
                    warp_tried = True
                    try:
                        return _fetch_via_socks(url, headers, timeout, "socks5://" + WARP_SOCKS)
                    except Exception:
                        pass
                if n_402 < 2:
                    m = re.search(r"retry after (\d+)s", e.message, re.I)
                    wait = int(m.group(1)) if m else 15
                    if wait > 60 or slept + wait > 60:
                        raise
                    n_402 += 1
                    slept += wait
                    proxy = None
                    time.sleep(wait)
                    continue
                raise
            if e.status in (500, 502, 503, 504) and i_5xx < len(delays_5xx):
                wait = delays_5xx[i_5xx]
                if slept + wait > 60:
                    raise
                i_5xx += 1
                slept += wait
                time.sleep(wait)
                continue
            raise


class PollinationsChannel:
    name = "pollinations"

    def __init__(self, spec):
        self.spec = spec
        self.timeout = int(spec.get("timeout") or 120)

    def credential_status(self):
        key = load_api_key()
        return {"mode": "apikey" if key else "anonymous",
                "key_present": bool(key)}

    def generate(self, prompt, aspect_ratio="1:1", steps=None, seed=0,
                 negative_prompt="", model=None, size=None, width=None, height=None,
                 style=None, enhance_prompt=False, images=None, **kw):
        if images:
            raise UpstreamError(400, "pollinations 渠道暂不支持图生图输入（images），仅文生图")
        key = load_api_key()
        actual = actual_model(model, bool(key))
        w, h = resolve_size(size=size, aspect_ratio=aspect_ratio,
                            width=width, height=height)
        final_prompt = prompt
        if style and str(style).lower() not in ("auto", "none"):
            final_prompt = prompt + ", " + str(style)
        if enhance_prompt:
            final_prompt = final_prompt + ", highly detailed, sharp focus, professional lighting, 4k"
        if key:
            # apikey 优先：gen 端点，模型/seed/宽高全传
            params = {"model": actual, "width": w, "height": h}
            try:
                params["seed"] = int(seed) if seed is not None else 42
            except Exception:
                params["seed"] = 42
            url = GEN_BASE + "/image/" + urllib.parse.quote(final_prompt) + "?" + urllib.parse.urlencode(params)
            return _fetch_retry(url, {"User-Agent": UA, "Authorization": "Bearer " + key},
                                timeout=self.timeout)
        if actual in GEN_ANON_MODELS:
            # 匿名 gen：flux/klein，不传 seed（传了就 401），宽高可传
            params = {"model": actual, "width": w, "height": h}
            url = GEN_BASE + "/image/" + urllib.parse.quote(final_prompt) + "?" + urllib.parse.urlencode(params)
            return _fetch_retry(url, {"User-Agent": UA}, timeout=self.timeout)
        # 匿名其余模型：legacy 端点，实际出图 sana，正方形会被上游钳到 768
        params = {"width": w, "height": h, "nologo": "true"}
        url = LEGACY_BASE + "/prompt/" + urllib.parse.quote(final_prompt) + "?" + urllib.parse.urlencode(params)
        return _fetch_retry(url, {"User-Agent": UA}, timeout=self.timeout)

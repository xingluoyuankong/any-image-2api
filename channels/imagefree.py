# -*- coding: utf-8 -*-
"""imagefree 渠道适配器：照搬听风站 Aggregate 的 imagefree 契约（api/providers/imagefree.py
+ api/imagefree_client.py），但改成 any-image 的 stdlib 同步调用。

真实情况（2026-10-30 从 AWS 实测，不是文档猜测；2026-10-30 10:xx 主人令查模型指纹）：
- 上游真实模型已查实：Z-Image-Turbo。站方首页与 about 页脚原文 “Powered by
  Z-Image-Turbo, an open-source AI model”，链接到 huggingface.co/Tongyi-MAI/Z-Image-Turbo；
  about 亦写 “open-source models, self-operated GPU infrastructure”。不是 GPT Image 2/2.5。
  旧 6 个“模型”只是风格预设：代码里只有 prompt 前缀注入。
  模型列表只给 imagefree/z-image-turbo 一个，风格走 style 参数（anime/realistic/
  watercolor/ink/cyberpunk/default，不给=默认原样），旧预设名与裸 imagefree 仅作兼容回落，不再进列表。
  前缀字符串原样照搬 Aggregate 的 _PRESETS，不自己编风格词。
- 文生图：POST https://imagefree.net/api/generate {prompt, aspect_ratio, turnstile_token}
  → {taskId, status:"pending"}，再 GET /api/generate/status?taskId= 轮询到 completed，
  image 是 R2 公开 URL，下载转 b64 回网关契约。
  实测：从 AWS 空 token 也能完成（两次，1:1 与 16:9 均 completed），所以文生图不强制求解器，
  直接空 token 提交，失败原文回传。不要改回“有求解器优先用 token”：2026-10-30 11:xx
  配上 key 后文生图先等求解器 120 秒，本地 156 秒才 200，公网 CF 524，直接断了文生图。
- 图生图：POST /api/ai-photo-editor/upload-url {filename, content_type} → {uploadUrl, publicUrl}，
  PUT uploadUrl 图片字节 → POST /api/ai-photo-editor {image_url, prompt, turnstile_token} → {taskId}，
  再 GET /api/ai-photo-editor/status?taskId= 轮询。实测：空 token 回 400
  "Human verification failed"，所以图生图必须有求解器 token，没配置时明报错 503，不假装能跑。
  注意：文生图与图生图不是同一模型、不是同一流程。站方 Terms 第 1 条原文：
  "The website uses z-image-turbo and FireRed-Image-Edit"——文生图是 Z-Image-Turbo，
  图生图编辑器是 FireRed-Image-Edit（FireRedTeam 的指令编辑模型，1.0/1.1），
  两条线端点、鉴权、耗时（编辑器页自述 30-60 秒）全不同，不能把图生图也记成 Turbo。
- 比例：听风站给的是 1:1/3:4/4:3/9:16/16:9；any-image 的 aspect_ratio 直接透传，
  不在适配器里再映射成宽高（上游只认比例串）。
- 并发：图生图在听风站是并发=1 的锁；这里用进程内线程锁串行图生图，文生图不锁。
"""
from __future__ import annotations

import base64
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from .solver import ProxyRotator, SolverNotConfigured, solve_turnstile

BASE_URL = "https://imagefree.net"
SITEKEY = "0x4AAAAAACE-XLGoQUckKKm_"
ASPECT_RATIOS = ("1:1", "3:4", "4:3", "9:16", "16:9")

PRESETS = {
    "default": ("默认", "不注入任何风格，原样提交", ("txt2img", "img2img"), ""),
    "anime": ("动漫", "日系动漫插画风格，高完成度线稿与上色", ("txt2img",),
              "anime style, high quality anime illustration, vibrant colors, detailed lineart, "),
    "realistic": ("写实摄影", "超写实照片质感，高细节、电影级光影", ("txt2img",),
                  "photorealistic, ultra detailed, 8k, cinematic lighting, sharp focus, "),
    "watercolor": ("水彩", "水彩画风格，柔和晕染、通透层次", ("txt2img", "img2img"),
                   "watercolor painting style, soft washes, delicate brushwork, translucent layers, "),
    "ink": ("水墨", "中国传统水墨画风，留白、写意、淡雅", ("txt2img",),
            "traditional chinese ink wash painting style, minimalist, elegant negative space, "),
    "cyberpunk": ("赛博朋克", "赛博朋克霓虹风格，未来都市、强对比色调", ("txt2img", "img2img"),
                  "cyberpunk neon style, futuristic city, neon glow, high contrast, "),
}

_EDIT_LOCK = threading.Lock()
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36")


class UpstreamError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def _headers(referer):
    return {"Content-Type": "application/json", "Origin": BASE_URL, "Referer": referer,
            "User-Agent": UA, "Accept": "*/*", "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}


def _post_json(url, payload, referer, timeout=30):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers=_headers(referer), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "ignore"))
    except urllib.error.HTTPError as e:
        text = ""
        try:
            text = e.read().decode("utf-8", "ignore")[:300]
        except Exception:
            pass
        raise UpstreamError(e.code, f"上游服务错误 ({e.code}): {text}")


def _get_json(url, referer, timeout=30):
    req = urllib.request.Request(url, headers=_headers(referer))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "ignore"))
    except urllib.error.HTTPError as e:
        text = ""
        try:
            text = e.read().decode("utf-8", "ignore")[:300]
        except Exception:
            pass
        raise UpstreamError(e.code, f"上游服务错误 ({e.code}): {text}")


class _EditorTransportError(Exception):
    pass


def _is_cf_502(status, body):
    """Cloudflare 502 拦截页特征：502 + error code: 502 / Cloudflare 字样。"""
    if status != 502:
        return False
    text = body[:2000].decode("utf-8", "ignore") if isinstance(body, (bytes, bytearray)) else str(body)[:2000]
    return "error code: 502" in text or "Cloudflare" in text


def _editor_once(method, url, payload, referer, timeout, proxy):
    """编辑器 API 单次调用，返回 (status, body_bytes)。
    proxy=None 直连；http/https 走 urllib ProxyHandler；socks5 走 curl -K。
    传输层失败抛 _EditorTransportError；上游 HTTP 状态原样返回。"""
    headers = _headers(referer)
    if proxy:
        u = urllib.parse.urlparse(proxy)
        if u.scheme in ("socks5", "socks5h"):
            return _editor_via_socks(method, url, payload, headers, timeout, proxy)
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with opener.open(req, timeout=min(timeout, 30)) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            try:
                body = e.read()
            except Exception:
                body = b""
            return e.code, body
        except Exception as e:
            raise _EditorTransportError(f"代理请求失败: {type(e).__name__}: {str(e)[:200]}")
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        try:
            body = e.read()
        except Exception:
            body = b""
        return e.code, body
    except Exception as e:
        raise _EditorTransportError(f"直连请求失败: {type(e).__name__}: {str(e)[:200]}")


def _editor_via_socks(method, url, payload, headers, timeout, socks_url):
    """经指定 SOCKS5 出口调编辑器 API（池子 socks5 共用）。
    URL 与头写 600 临时配置走 curl -K；POST 体写另一份 600 临时文件走
    data-binary @file（体里有 Turnstile token，600 + 用完即删，绝不进日志）。"""
    import subprocess
    import tempfile
    cap = min(timeout, 30)
    cfg = None
    body_file = None
    try:
        fd, cfg = tempfile.mkstemp(prefix="if-socks-", suffix=".cfg")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(f'url = "{url}"\n')
            f.write(f'socks5-hostname = "{socks_url}"\n')
            for k, v in headers.items():
                f.write(f'header = "{k}: {v}"\n')
            if method == "POST":
                bfd, body_file = tempfile.mkstemp(prefix="if-socks-body-", suffix=".json")
                with os.fdopen(bfd, "wb") as bf:
                    bf.write(json.dumps(payload).encode() if payload is not None else b"")
                f.write('request = "POST"\n')
                f.write(f'data-binary = "@{body_file}"\n')
            f.write("silent = true\n")
            f.write(f"max-time = {cap}\n")
        out = subprocess.run(["curl", "-K", cfg, "-w", "\n%{http_code}"],
                             capture_output=True, timeout=cap + 5)
    except Exception as e:
        raise _EditorTransportError(f"SOCKS 调用失败: {type(e).__name__}")
    finally:
        for p in (cfg, body_file):
            if p:
                try:
                    os.unlink(p)
                except Exception:
                    pass
    body = out.stdout or b""
    try:
        *data_parts, code_line = body.rsplit(b"\n", 1)
        code = int(code_line.strip())
        data = b"\n".join(data_parts)
    except Exception:
        raise _EditorTransportError("SOCKS 返回解析失败")
    if out.returncode != 0 or code == 0:
        raise _EditorTransportError(f"SOCKS 调用失败: curl={out.returncode} HTTP={code}")
    return code, data


def _editor_json(method, url, payload, referer, timeout=30):
    """编辑器 API 调用（upload-url / 提交 / 状态轮询）：走代理池轮换。
    2026-12-01 实测：/ai-photo-editor 路径从 AWS 直连与 WARP 全回 Cloudflare
    502（页面本身也 502），但沙箱与华为出口能正常打开，说明编辑器没死，
    是 AWS 出口被 CF 拦。池子里有干净代理时走池子；池空时仍直连试一次
    （行为与改前一致，仍会 502，明说原因）。WARP 不试：它的 502 是
    CF→源站的错，与出口 IP 无关，换出口没用。CF 502 与传输失败换下一个
    出口；其它 HTTP 状态（400 等）是 API 本身的回答，立刻报不轮换。"""
    cands = []
    try:
        rot = ProxyRotator()
        for _ in range(min(rot.count(), 5)):
            p = rot.next()
            if p and p not in cands:
                cands.append(p)
    except Exception:
        pass
    cands.append(None)
    last_err = None
    for proxy in cands:
        try:
            status, body = _editor_once(method, url, payload, referer, timeout, proxy)
        except _EditorTransportError as e:
            last_err = str(e)
            continue
        if _is_cf_502(status, body):
            last_err = f"Cloudflare 502（出口 {proxy or '直连'}）"
            continue
        if status != 200:
            raise UpstreamError(status, f"上游服务错误 ({status}): {body[:300].decode('utf-8', 'ignore')}")
        try:
            return json.loads(body.decode("utf-8", "ignore"))
        except Exception:
            raise UpstreamError(502, f"上游返回非 JSON: {body[:300].decode('utf-8', 'ignore')}")
    raise UpstreamError(502, "imagefree 编辑器路径被 Cloudflare 拦截：全部出口均 502。"
                        "解决办法：往网关代理池（/console 代理池页）导入干净出口代理后再试。"
                        + (f"（最后一次：{last_err}）" if last_err else ""))


def _download(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _poll(status_url, referer, timeout=180, interval=2.0, via_pool=False):
    deadline = time.time() + timeout
    while True:
        if time.time() > deadline:
            raise UpstreamError(504, "上游生成超时")
        if via_pool:
            data = _editor_json("GET", status_url, None, referer)
        else:
            data = _get_json(status_url, referer)
        st = data.get("status")
        if st == "completed":
            image = data.get("image")
            if not image:
                raise UpstreamError(502, f"completed 但缺 image 字段: {str(data)[:200]}")
            return image
        if st in ("error", "failed"):
            raise UpstreamError(502, f"上游生成失败: {data.get('error') or str(data)[:200]}")
        time.sleep(interval)


def _mime_from_bytes(raw):
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


def normalize_preset(model, style=None):
    """风格解析优先级：显式 style 参数 > 旧预设模型名（如 imagefree/anime，仅兼容回落）> default。
    style=auto/none/空 = default（原样提交）。"""
    s = (style or "").strip().lower()
    if s in PRESETS:
        return s
    s = (model or "").strip().lower()
    if ":" in s:
        s = s.split(":", 1)[1].strip()
    if "/" in s:
        s = s.split("/", 1)[1].strip()
    return s if s in PRESETS else "default"


class ImagefreeChannel:
    name = "imagefree"

    def __init__(self, spec):
        self.spec = spec
        self.timeout = int(spec.get("timeout") or 180)

    def credential_status(self):
        return {"mode": "anonymous+turnstile", "cookie_present": False, "cookie_names": []}

    def generate(self, prompt, aspect_ratio="1:1", steps=None, seed=0,
                 negative_prompt="", model=None, size=None, width=None, height=None,
                 style=None, enhance_prompt=False, images=None, **kw):
        preset = normalize_preset(model, style)
        _name, _desc, caps, prefix = PRESETS[preset]
        final_prompt = prefix + prompt if prefix else prompt
        ar = aspect_ratio if aspect_ratio in ASPECT_RATIOS else "1:1"
        if images:
            if "img2img" not in caps:
                raise UpstreamError(400, f"imagefree 风格 {preset} 不支持图生图（仅文生图），支持图生图的是 style=default/watercolor/cyberpunk")
            return self._img2img(final_prompt, images[0])
        # 文生图：直接空 token，不先跑求解器。2026-10-30 11:xx 实测教训：
        # 求解器 key 一配上，文生图先跑求解器会等 90-120 秒才回落空 token，
        # 本地最终 200 但耗时 156.3 秒，公网经 CF 隧道直接 524 超时，等于把原来
        # 10-15 秒能成的文生图搞断了。空 token 已多次实测能完成，没必要为它等求解器。
        # 图生图仍走求解器（见 _img2img，那里没 token 是真不行）。
        token = ""
        data = _post_json(BASE_URL + "/api/generate",
                          {"prompt": final_prompt, "aspect_ratio": ar, "turnstile_token": token},
                          BASE_URL + "/")
        tid = data.get("taskId")
        if not tid:
            raise UpstreamError(502, f"上游未返回 taskId: {str(data)[:200]}")
        image_url = _poll(BASE_URL + "/api/generate/status?taskId=" + urllib.parse.quote(tid),
                          BASE_URL + "/", timeout=self.timeout)
        raw = _download(image_url)
        return base64.b64encode(raw).decode()

    def _img2img(self, final_prompt, image_bytes):
        # 图生图串行锁（听风站同款并发=1），避免同出口多任务互相顶掉
        with _EDIT_LOCK:
            try:
                # 求解超时放 180 秒：2026-12-01 实测 solver 给 imagefree 编辑器页出 token 用了 85.7 秒，
                # 默认 90 秒太贴边，慢一次就误判求解失败。token 本身约 5 分钟有效，180 秒仍在其内。
                # 内置 Camoufox 求解优先（本机浏览器），失败回落外部 cf-solver；浏览器走池子里
                # 第一个代理（有的话），池空则直连。
                _px = None
                try:
                    _px = ProxyRotator().next()
                except Exception:
                    _px = None
                token = solve_turnstile(BASE_URL + "/ai-photo-editor", SITEKEY,
                                        timeout=180, proxy=_px)
            except SolverNotConfigured:
                raise UpstreamError(503, "imagefree 图生图需要 Turnstile token，求解器未配置（内置 Camoufox 未安装且服务器上没有 cf_solver_key 文件），文生图不受影响")
            except Exception as e:
                raise UpstreamError(502, f"Turnstile 求解失败: {str(e)[:300]}")
            ctype = "image/png"
            if image_bytes[:3] == b"\xff\xd8\xff":
                ctype = "image/jpeg"
            elif image_bytes[:4] == b"RIFF":
                ctype = "image/webp"
            # 编辑器 API 三步全走池轮换（upload-url / 提交 / 状态轮询）：
            # 2026-12-01 实测这三步从 AWS 直连与 WARP 全是 Cloudflare 502，
            # 池空时 _editor_json 会直连试一次（行为与改前一致）。
            up = _editor_json("POST", BASE_URL + "/api/ai-photo-editor/upload-url",
                              {"filename": "edit.png", "content_type": ctype},
                              BASE_URL + "/ai-photo-editor")
            upload_url, public_url = up.get("uploadUrl"), up.get("publicUrl")
            if not upload_url or not public_url:
                raise UpstreamError(502, f"上传响应缺 uploadUrl/publicUrl: {str(up)[:200]}")
            req = urllib.request.Request(upload_url, data=image_bytes,
                                         headers={"Content-Type": ctype}, method="PUT")
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    if resp.status not in (200, 201, 204):
                        raise UpstreamError(502, f"上传图片失败: HTTP {resp.status}")
            except urllib.error.HTTPError as e:
                raise UpstreamError(e.code, f"上传图片失败: HTTP {e.code}")
            sub = _editor_json("POST", BASE_URL + "/api/ai-photo-editor",
                               {"image_url": public_url, "prompt": final_prompt, "turnstile_token": token},
                               BASE_URL + "/ai-photo-editor")
            tid = sub.get("taskId")
            if not tid:
                raise UpstreamError(502, f"图生图未返回 taskId: {str(sub)[:200]}")
            image_url = _poll(BASE_URL + "/api/ai-photo-editor/status?taskId=" + urllib.parse.quote(tid),
                              BASE_URL + "/ai-photo-editor", timeout=self.timeout, via_pool=True)
            raw = _download(image_url)
            return base64.b64encode(raw).decode()

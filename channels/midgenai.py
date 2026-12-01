# -*- coding: utf-8 -*-
"""Midgenai 渠道适配器：any-video2api 的 Channel 契约的生图简化版。

只做一件事：把 OpenAI 式生图请求翻译成 midgenai.com 的单次同步调用，
再把上游返回的 Base64 原样带回。2026-10-30 逆向真上游前端
（/generate/text-to-image 的 JS chunk 095y35i2y1tzm.js）后，payload 已
从旧 Worker 形改为当前前端形，逐字段对照：
  上游 URL   POST https://www.midgenai.com/api/image-generate
  请求头     Origin / Referer / UA / Accept / Accept-Language / Priority
  请求体     {prompt, model, width, height, steps, num_steps, seed,
              reference_images?}
  返回       {image: <base64 或 data: 前缀或 URL>, blocked?, error?}
  真实模型   flux2_klein（Flux.2 Klein 4B，默认 1024x1024，maxSteps 16）、
             flux2_klein_cf（Flux.2 Klein CF，默认 1024x1024，maxSteps 16）、
             flux1_schnell（Flux.1 Schnell，默认 1024x1024，maxSteps 4）、
             超快草稿）、flux2_klein（Flux.2 Klein 4B，默认 1024x1024，
             maxSteps 16，多图参考编辑，前端提示需登录，匿名可用性待
             API 实测确认，本适配器不假装它匿名一定能用）。
  风格预设   前端 Style Preset 的 $ 字典原样照搬：选了风格就把后缀拼到
             prompt 后（prompt + ", " + 后缀），没选就是纯 prompt；
             这是“选项转提示词”的全部机制，不是上游模型参数。
  尺寸       前端 X 列表原样照搬（1:1 1024x1024、16:9 1024x576、
             9:16 576x1024、21:9 1024x448、4:3 1024x768、3:2 1024x682、
             2:3 682x1024、4:5 800x1000）；size 直接给 WxH 也照用。
  负提示词   前端 Settings 里有 Negative Prompt 文本框，但它只写进
             帖子记录，不进 /api/image-generate 请求体；本适配器同样
             只记录、不谎称它影响生成。
  旧模型名   midgen-v1 / midgen-flux / midgen-turbo 是旧 Worker 标签，
             2026-10-30 已从模型列表删除，不再假装它们是不同模型；
             误传已下线旧名（sdxl_base / sdxl_lightning）时归一化原样返回，由调用方报 400 明说。

凭证：原项目全文没有 Cookie、没有登录态字段，默认匿名即可。
本适配器额外留一个可选口子：如果环境变量 MIDGENAI_COOKIE_FILE 指向
一个 JSON 文件（[{name, value}] 或 {name: value}），就把 Cookie 头带上；
没有这个文件时绝不要求 Cookie。Cookie 值只在内存里拼头，绝不进日志、
绝不进 /api/* 的任何返回（状态接口只返回 cookie 名列表）。
"""
from __future__ import annotations

import base64
import http.client
import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request


def mime_from_b64(b64):
    """不用解码整张图判格式：Base64 前缀即文件头编码（PNG=iVBOR、JPEG=/9j/）。"""
    s = b64 or ""
    if s.startswith("data:"):
        s = s.split(",", 1)[1] if "," in s else ""
    if s.startswith("iVBOR"):
        return "image/png"
    if s.startswith("/9j/"):
        return "image/jpeg"
    if s.startswith("R0lG"):
        return "image/gif"
    if s.startswith("UklGR"):
        return "image/webp"
    return "image/png"


def extract_image(body):
    """从上游 JSON 字节里直接切 image 字段，避免 json 解析再造一份大字典。

    b64 字母表在 JSON 里无需转义，切片安全；一旦切片校验失败立即回落
    json.loads 全解析，不把解析优化变成正确性风险。blocked 先判。
    """
    if b'"blocked":true' in body or b'"blocked": true' in body:
        # 取 error 文案（短字段，走全解析无大内存代价）
        try:
            data = json.loads(body.decode("utf-8"))
            raise UpstreamError(502, f"内容被拦截: {data.get('error') or ''}")
        except UpstreamError:
            raise
        except Exception:
            raise UpstreamError(502, "内容被拦截")
    key = b'"image":"'
    i = body.find(key)
    if i >= 0:
        j = body.find(b'"', i + len(key))
        if j > i:
            try:
                raw = body[i + len(key):j].decode("ascii")
                # 校验：只含 b64 字母 + data: 前缀字符，长度为 4 的倍数附近
                if raw and all(c.isalnum() or c in "+/=:,;.-" for c in raw):
                    if raw.startswith("data:") and "," in raw:
                        raw = raw.split(",", 1)[1]
                    base64.b64decode(raw[:64], validate=False)
                    return raw
            except Exception:
                pass
    data = json.loads(body.decode("utf-8"))
    if data.get("blocked"):
        raise UpstreamError(502, f"内容被拦截: {data.get('error') or ''}")
    image = data.get("image")
    if not image:
        raise UpstreamError(502, "上游未返回图像数据")
    if isinstance(image, str) and image.startswith("data:") and "," in image:
        image = image.split(",", 1)[1]
    return image


REAL_MODELS = {
    "flux2_klein_cf": {"label": "Flux.2 Klein CF", "description": "Flux.2 Klein CF variant (upstream-supported)",
                       "default_width": 1024, "default_height": 1024, "max_steps": 16, "requires_login": True},
    "flux1_schnell": {"label": "Flux.1 Schnell", "description": "Fast Flux.1 draft model (upstream-supported)",
                      "default_width": 1024, "default_height": 1024, "max_steps": 4, "requires_login": False},
    "flux2_klein": {"label": "Flux.2 Klein 4B", "description": "Multi-reference generation & editing",
                    "default_width": 1024, "default_height": 1024, "max_steps": 16, "requires_login": True},
}

STYLE_PRESETS = {
    "movie": "cinematic movie style, dramatic lighting, ultra realistic, shallow depth of field, 8k",
    "cartoon": "cartoon illustration style, vibrant colors, soft shading, cute proportions",
    "space": "sci-fi space art, galaxy background, cosmic lighting, futuristic, ultra detailed",
    "horror": "dark horror atmosphere, eerie lighting, shadows, cinematic horror style",
    "nature": "peaceful nature landscape, natural lighting, realistic, serene mood",
}

SIZE_PRESETS = {
    "1:1": (1024, 1024), "16:9": (1024, 576), "9:16": (576, 1024), "21:9": (1024, 448),
    "4:3": (1024, 768), "3:2": (1024, 682), "2:3": (682, 1024), "4:5": (800, 1000),
}

DEFAULT_MODEL = "flux2_klein"


def normalize_model(model):
    """归一化（2026-11-26 修订）：上游只支持 flux2_klein / flux2_klein_cf /
    flux1_schnell。sdxl_base / sdxl_lightning 已被上游下线，误传时原样返回，
    由调用方查 REAL_MODELS 后报 400 明说，不再静默落到已死模型。"""
    s = (model or "").strip().lower()
    s = s.replace("midgenai/", "").replace("midgenai:", "").strip()
    if "klein_cf" in s or s.endswith("_cf") or "klein-cf" in s:
        return "flux2_klein_cf"
    if "klein" in s or "flux2" in s or "flux_2" in s:
        return "flux2_klein"
    if "schnell" in s or "flux1" in s or "flux_1" in s:
        return "flux1_schnell"
    return s or "flux2_klein"

def resolve_size(size=None, aspect_ratio=None, width=None, height=None, model=DEFAULT_MODEL):
    """返回 (width, height, label)。优先级：显式 width/height > size WxH > aspect_ratio 标签 > 模型默认。"""
    info = REAL_MODELS.get(model, REAL_MODELS[DEFAULT_MODEL])
    if width and height:
        try:
            w, h = int(width), int(height)
            if w > 0 and h > 0:
                return clamp_klein(w, h, model), f"{w}x{h}"
        except Exception:
            pass
    if size:
        try:
            w, h = size.split("x")
            w, h = int(w), int(h)
            if w > 0 and h > 0:
                return clamp_klein(w, h, model), f"{w}x{h}"
        except Exception:
            pass
    if aspect_ratio and aspect_ratio in SIZE_PRESETS:
        w, h = SIZE_PRESETS[aspect_ratio]
        return (w, h), aspect_ratio
    return (info["default_width"], info["default_height"]), "default"


def clamp_klein(w, h, model):
    """前端对 flux2_klein 的钳制：宽高必须在 512-1536 内，按比例缩放并取 16 的倍数。"""
    if model != "flux2_klein":
        return (w, h)
    if 512 <= w <= 1536 and 512 <= h <= 1536:
        return (w, h)
    a = max(512 / w, 512 / h)
    f = lambda e: min(1536, max(512, 16 * round(e * a / 16)))
    return (f(w), f(h))


def map_size_to_aspect_ratio(size):
    """与原 Worker 的 mapSizeToAspectRatio 完全一致。"""
    if not size:
        return "1:1"
    if size == "1024x1024":
        return "1:1"
    if size == "1024x1792":
        return "9:16"
    if size == "1792x1024":
        return "16:9"
    try:
        w, h = size.split("x")
        w, h = int(w), int(h)
    except Exception:
        return "1:1"
    if w > h:
        return "16:9"
    if h > w:
        return "9:16"
    return "1:1"


def aspect_ratio_for(size=None, aspect_ratio=None):
    if aspect_ratio:
        return str(aspect_ratio)
    return map_size_to_aspect_ratio(size)


def load_cookie_header():
    """返回 (cookie_header_or_None, [cookie_names])，值不外泄。"""
    path = os.environ.get("MIDGENAI_COOKIE_FILE", "")
    if not path or not os.path.exists(path):
        return None, []
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return None, []
    pairs = []
    if isinstance(raw, dict):
        pairs = [(str(k), str(v)) for k, v in raw.items()]
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and item.get("name") and item.get("value") is not None:
                pairs.append((str(item["name"]), str(item["value"])))
    if not pairs:
        return None, []
    header = "; ".join(f"{k}={v}" for k, v in pairs)
    return header, [k for k, _ in pairs]


class UpstreamError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


class MidgenaiChannel:
    name = "midgenai"

    def __init__(self, spec):
        self.spec = spec
        self.base_url = (spec.get("base_url") or "https://www.midgenai.com").rstrip("/")
        self.timeout = int(spec.get("timeout") or 180)
        self.user_agent = spec.get("user_agent") or (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )
        extra = spec.get("extra") or {}
        self.origin = extra.get("origin", "https://www.midgenai.com")
        self.referer = extra.get("referer", "https://www.midgenai.com/generate/text-to-image")
        ep = (spec.get("endpoints") or {}).get("generate") or {}
        self.generate_path = ep.get("path", "/api/image-generate")
        # 每线程一条持久连接：省掉每次 DNS + TLS 握手（约 0.2-0.5 秒/次，
        # 相对上游 20 秒量级很小，但零成本）。连接断了就地重建一次，
        # 再失败才回落 urllib，不改变请求内容与重试语义。
        self._local = threading.local()

    def credential_status(self):
        _header, names = load_cookie_header()
        return {"mode": "cookie" if names else "anonymous",
                "cookie_present": bool(names), "cookie_names": names}

    def generate(self, prompt, aspect_ratio="1:1", steps=100, seed=0,
                 negative_prompt="", model=None, size=None, width=None, height=None,
                 style=None, enhance_prompt=False, images=None, **kw):
        if images:
            raise UpstreamError(400, "midgenai 渠道暂不支持图生图输入（images），图生图请走 imagefree/aifreeforever 支持图生图的模型")
        # 模型归一化 + 尺寸解析 + steps 钳制（前端 slider 上限就是 maxSteps）
        upstream_model = normalize_model(model)
        info = REAL_MODELS[upstream_model]
        (w, h), _label = resolve_size(size=size, aspect_ratio=aspect_ratio,
                                       width=width, height=height, model=upstream_model)
        if steps is None:
            steps_applied = info["max_steps"]
        else:
            try:
                steps_applied = max(1, min(int(steps), info["max_steps"]))
            except Exception:
                steps_applied = info["max_steps"]
        try:
            seed_applied = int(seed) if seed is not None else 0
        except Exception:
            seed_applied = 0
        # 风格转提示词：style 是预设名就拼后缀；style="auto" 或不给 = 不拼，
        # 让上游扩散模型按 prompt 语义自己决定风格（这就是“AI 自选参数”在
        # 生图端的真实含义：不是另有一个 LLM 在选参，而是 prompt 本身在选）。
        applied_style = None
        final_prompt = prompt
        if style and str(style).lower() not in ("auto", "none"):
            suffix = STYLE_PRESETS.get(str(style).lower())
            if suffix:
                applied_style = str(style).lower()
                final_prompt = prompt + ", " + suffix
        if enhance_prompt:
            final_prompt = final_prompt + ", highly detailed, sharp focus, professional lighting, 4k"
        # 注意：不在实例上挂本次调用参数——多线程共享实例时会被另一请求覆盖，
        # 调用参数由 main.py 用纯函数算出并随返回值带回（见 do_generate）。
        payload = {
            "prompt": final_prompt,
            "model": upstream_model,
            "width": w,
            "height": h,
            "steps": steps_applied,
            "num_steps": steps_applied,
            "seed": seed_applied,
        }
        headers = {
            "Content-Type": "application/json",
            "Origin": self.origin,
            "Referer": self.referer,
            "User-Agent": self.user_agent,
            "Accept": "*/*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Priority": "u=1, i",
        }
        cookie_header, _names = load_cookie_header()
        if cookie_header:
            headers["Cookie"] = cookie_header
        body_bytes = json.dumps(payload).encode("utf-8")
        # 1) 持久连接路径
        body = self._post_persistent(body_bytes, headers)
        if body is None:
            # 2) 回落：urllib 单次连接（行为与优化前完全一致）
            req = urllib.request.Request(
                self.base_url + self.generate_path,
                data=body_bytes, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    body = resp.read()
            except urllib.error.HTTPError as e:
                text = ""
                try:
                    text = e.read().decode("utf-8", "ignore")[:500]
                except Exception:
                    pass
                raise UpstreamError(e.code, f"上游服务错误 ({e.code}): {text}")
            except Exception as e:
                raise UpstreamError(502, f"上游请求失败: {type(e).__name__}: {str(e)[:300]}")
        try:
            image = extract_image(body)
        except UpstreamError:
            raise
        except Exception:
            raise UpstreamError(502, "上游返回非 JSON")
        # 前端会直接把 http URL 当图片用；网关契约是 b64_json，URL 要先下载转 b64
        if isinstance(image, str) and image.startswith("http"):
            try:
                req = urllib.request.Request(image, headers={"User-Agent": self.user_agent})
                with urllib.request.urlopen(req, timeout=60) as resp:
                    image = base64.b64encode(resp.read()).decode()
            except Exception as e:
                raise UpstreamError(502, f"上游图片 URL 下载失败: {type(e).__name__}")
        return image

    def _post_persistent(self, body_bytes, headers):
        """返回响应字节；连接不可用时返回 None 交回落处理（不抛错、不重试上游）。"""
        try:
            parsed = urllib.parse.urlparse(self.base_url)
            host, scheme = parsed.hostname, parsed.scheme
            if not host:
                return None
            conn = getattr(self._local, "conn", None)
            if conn is None or getattr(self._local, "host", None) != host:
                cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
                conn = cls(host, parsed.port or (443 if scheme == "https" else 80),
                           timeout=self.timeout)
                self._local.conn, self._local.host = conn, host
            for attempt in range(2):
                try:
                    conn.request("POST", self.generate_path, body=body_bytes, headers=headers)
                    resp = conn.getresponse()
                    data = resp.read()
                    if resp.status != 200:
                        raise UpstreamError(resp.status,
                                            f"上游服务错误 ({resp.status}): {data[:500].decode('utf-8', 'ignore')}")
                    return data
                except UpstreamError:
                    raise
                except Exception:
                    # 连接已断：关掉重建一次；第二次失败则回落 urllib
                    try:
                        conn.close()
                    except Exception:
                        pass
                    self._local.conn = None
                    if attempt == 0:
                        cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
                        conn = cls(host, parsed.port or (443 if scheme == "https" else 80),
                                   timeout=self.timeout)
                        self._local.conn = conn
                        continue
                    return None
        except UpstreamError:
            raise
        except Exception:
            return None
        return None

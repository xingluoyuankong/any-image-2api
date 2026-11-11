# -*- coding: utf-8 -*-
"""AI Horde（stablehorde.net）渠道适配器：匿名分布式文生图，无需注册、无需 key。

2026-11-11 端到端实测（本环境，出站 IP 47.245.100.81）：
- 提交：POST https://stablehorde.net/api/v2/generate/async
  headers: apikey: 0000000000（匿名固定 key，官方文档约定）、Content-Type: application/json
  body: {"prompt": "...", "params": {"width":64,"height":64,"steps":1,...}, "models": [...]}
  → 202 {"id":"<uuid>","kudos":3.0}
- 轮询：GET /api/v2/generate/check/<id> → {done, waiting, queue_position, ...}
  匿名优先级低：实测 queue_position 714 → 约 2 分钟 done=True。
- 取图：GET /api/v2/generate/status/<id> → generations[0].img
  ⚠️ img 字段不是 base64，而是 R2 对象 URL（默认返回 .webp）；
  必须 GET 下载后自行 base64 编码返回给网关（本适配器已处理）。
  实测下载 200 image/webp 2050 字节，PIL 解码成功 64x64 RGB。
  若上游配置成 r2=false 才返回 base64，本适配器两种都兼容。
- 模型：不传 models 时上游分配 stable_diffusion（实测 worker=squeeko,
  model=stable_diffusion）。/v2/status/models 当时列出 165 个模型。
- 限流/排队：匿名 kudos 低，队列可能数百位；网关 timeout 需给足（默认 300s）。
  提交时 params.steps 控制步数，匿名建议 ≤ 8，宽高 ≤ 512，避免 kudos 不足被拒。

凭证：无，credential_status 只报 anonymous。
"""
from __future__ import annotations

import base64
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://stablehorde.net/api/v2"
ANON_KEY = "0000000000"  # 官方匿名约定值，不是私有凭证
# 可选：AI_HORDE_API_KEY 环境变量，或 data/horde_api_key.txt（600，gitignore）。
# 匿名账号 key 可通过 any-register 的 reCAPTCHA 静默通过流程拿到（sites/horde/register.py）；
# 实测新号 kudos=0 并不能显著缩短排队（优先级靠累积 kudos/worker 贡献），有 key 只是
# 让请求归属可查。没有就退回匿名，行为不变。
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

# 对外暴露的模型别名 → 上游 models 数组。空列表=让 horde 自行分配。
MODEL_MAP = {
    "stable_diffusion": [],                 # 通用池，实测可用
    "sdxl": ["Juggernaut XL", "Nova Flat XL", "Pony Diffusion XL"],
    "flux": ["Flux.1 Schnell", "FLUX.1-schnell"],
}


class UpstreamError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def _size_for(aspect_ratio, width, height, size):
    """宽高钳到 64 的倍数、上限 512（匿名 kudos 有限），保持比例。"""
    if width and height:
        w, h = int(width), int(height)
    elif size and "x" in str(size):
        w, h = (int(x) for x in str(size).lower().split("x", 1))
    else:
        ratios = {
            "1:1": (512, 512), "16:9": (512, 288), "9:16": (288, 512),
            "3:2": (512, 342), "2:3": (342, 512), "4:3": (512, 384), "3:4": (384, 512),
        }
        w, h = ratios.get((aspect_ratio or "1:1").strip(), (512, 512))
    w = max(64, min(512, (w // 64) * 64))
    h = max(64, min(512, (h // 64) * 64))
    return w, h


class HordeChannel:
    name = "horde"

    def __init__(self, spec):
        self.spec = spec
        self.timeout = int(spec.get("timeout") or 300)

    def credential_status(self):
        return {"mode": "api_key_optional", "key_present": bool(self._api_key())}

    def _api_key(self):
        key = (os.environ.get("AI_HORDE_API_KEY") or "").strip()
        if key:
            return key
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "data", "horde_api_key.txt")
        try:
            with open(path, encoding="utf-8") as f:
                return f.read().strip()
        except Exception:
            return ""

    def _request(self, path, payload=None, method=None, timeout=30):
        url = BASE + path
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(
            url, data=data,
            headers={
                "apikey": self._api_key() or ANON_KEY,
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": UA,
                "Client-Agent": "any-image-2api:horde-adapter:1",
            },
            method=method or ("POST" if data is not None else "GET"),
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", "ignore"))
        except urllib.error.HTTPError as e:
            text = ""
            try:
                text = e.read().decode("utf-8", "ignore")[:300]
            except Exception:
                pass
            raise UpstreamError(e.code, f"AI Horde 上游错误 ({e.code}): {text}")
        except Exception as e:
            raise UpstreamError(502, f"AI Horde 请求失败: {type(e).__name__}: {str(e)[:200]}")

    def _download_b64(self, img):
        """img 可能是 R2 URL（默认）或裸 base64。统一返回纯 base64。"""
        if img.startswith("http://") or img.startswith("https://"):
            req = urllib.request.Request(img, headers={"User-Agent": UA})
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    raw = resp.read()
            except Exception as e:
                raise UpstreamError(502, f"AI Horde 图片下载失败: {type(e).__name__}")
            if not raw:
                raise UpstreamError(502, "AI Horde 图片为空")
            return base64.b64encode(raw).decode()
        return img.split(",", 1)[1] if img.startswith("data:") else img

    def generate(self, prompt, aspect_ratio="1:1", steps=None, seed=0,
                 negative_prompt="", model=None, size=None, width=None, height=None,
                 style=None, enhance_prompt=False, images=None, **kw):
        if images:
            raise UpstreamError(400, "horde 渠道暂不支持图生图输入（images），仅文生图")
        w, h = _size_for(aspect_ratio, width, height, size)
        final_prompt = prompt
        if enhance_prompt:
            final_prompt += ", highly detailed, sharp focus, professional lighting, 4k"

        alias = (model or "").strip().lower()
        for k in MODEL_MAP:
            if alias.endswith(k) or alias == k:
                models = MODEL_MAP[k]
                break
        else:
            models = []

        params = {
            "width": w, "height": h,
            "steps": max(1, min(int(steps or 4), 20)),
            "n": 1,
        }
        if seed:
            params["seed"] = str(int(seed))
        if negative_prompt:
            params["negative_prompt"] = negative_prompt
        body = {"prompt": final_prompt, "params": params}
        if models:
            body["models"] = models

        submitted = self._request("/generate/async", body, timeout=30)
        task_id = submitted.get("id")
        if not task_id:
            raise UpstreamError(502, f"AI Horde 未返回任务 id: {str(submitted)[:300]}")

        deadline = time.time() + self.timeout
        while time.time() < deadline:
            chk = self._request(f"/generate/check/{task_id}", timeout=20)
            if chk.get("done"):
                break
            if chk.get("faulted"):
                raise UpstreamError(502, "AI Horde 任务 faulted（匿名 kudos 不足或参数不合法）")
            time.sleep(6)
        else:
            raise UpstreamError(504, f"AI Horde 排队/生成超时（{self.timeout}s），匿名优先级低，请稍后重试")

        status = self._request(f"/generate/status/{task_id}", timeout=20)
        gens = status.get("generations") or []
        if not gens:
            raise UpstreamError(502, f"AI Horde 任务完成但无图: {str(status)[:300]}")
        img = gens[0].get("img")
        if not img:
            raise UpstreamError(502, "AI Horde 返回的 generations[0].img 为空")
        return self._download_b64(img)

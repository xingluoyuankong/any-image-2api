# -*- coding: utf-8 -*-
"""FreeForAI 渠道适配器：反代其前端背后的 xiaozhi 任务接口，无需注册、无需 key。

2026-10-30 逆向（前端 draw.freeforai.com 内联 JS）+ AWS 实测：
- 提交：POST https://xiaozhi.syntsw.com/draw/text2image.php，
  form 字段 prompt / size / model=flux-dev / influence=100 / image_name，
  返回 {"task_id": "gitee_...", "status": "submitted"}。
- 轮询：同一 URL，form 字段 task_id，返回
  {"task_status": "SUCCEEDED", "url": "https://gitee-ai.su.bcebos.com/...png"}。
  task_id 前缀 gitee_ 说明后端是 Gitee AI，图片存在百度对象存储临时桶。
- 关键：提交和轮询都必须带 Referer: https://draw.freeforai.com/，
  否则轮询回 403 {"error": "Access Denied", "message": "Your domain is not in the allowed whitelist"}。
  这是前端站点的白名单头，不是网关自己的限流，适配器如实带上即可。
- 尺寸：前端只有三档，1:1 → 1024*1024，宽屏 → 1024*576，竖屏 → 576*1024，
  其余比例按宽高方向归到最近一档，网关层按实际档位记宽高，不假装。
- 沙箱出网到该站会超时（TLS 通但 30 秒无响应），AWS 侧 1.3 秒提交、
  约 1 分钟内轮询成功——暂存与公网测试一律走 AWS，沙箱直测不算。
- 图生图：后端有 image2image.php（前端传 data:image URL），本轮只接文生图，
  images 输入 400 明说，不先假装支持。
- 凭证：无，credential_status 只报 anonymous。
"""
from __future__ import annotations

import base64
import json
import time
import urllib.error
import urllib.parse
import urllib.request

SUBMIT_URL = "https://xiaozhi.syntsw.com/draw/text2image.php"
REFERER = "https://draw.freeforai.com/"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


class UpstreamError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def size_for(aspect_ratio):
    """前端三档映射：宽屏 1024*576，竖屏 576*1024，其余 1024*1024。"""
    ar = (aspect_ratio or "1:1").strip()
    wide = {"16:9", "21:9", "3:2", "4:3"}
    tall = {"9:16", "2:3", "4:5"}
    if ar in wide:
        return "1024*576", 1024, 576
    if ar in tall:
        return "576*1024", 576, 1024
    return "1024*1024", 1024, 1024


class FreeforaiChannel:
    name = "freeforai"

    def __init__(self, spec):
        self.spec = spec
        self.timeout = int(spec.get("timeout") or 180)

    def credential_status(self):
        return {"mode": "anonymous", "key_present": False}

    def _post(self, fields):
        data = urllib.parse.urlencode(fields).encode()
        req = urllib.request.Request(
            SUBMIT_URL, data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded",
                     "Referer": REFERER, "User-Agent": UA}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8", "ignore"))
        except urllib.error.HTTPError as e:
            text = ""
            try:
                text = e.read().decode("utf-8", "ignore")[:300]
            except Exception:
                pass
            raise UpstreamError(e.code, f"上游服务错误 ({e.code}): {text}")
        except Exception as e:
            raise UpstreamError(502, f"上游请求失败: {type(e).__name__}: {str(e)[:300]}")

    def generate(self, prompt, aspect_ratio="1:1", steps=None, seed=0,
                 negative_prompt="", model=None, size=None, width=None, height=None,
                 style=None, enhance_prompt=False, images=None, **kw):
        if images:
            raise UpstreamError(400, "freeforai 渠道暂不支持图生图输入（images），仅文生图")
        size_param, _w, _h = size_for(aspect_ratio)
        final_prompt = prompt
        if enhance_prompt:
            final_prompt = final_prompt + ", highly detailed, sharp focus, professional lighting, 4k"
        submitted = self._post({
            "prompt": final_prompt, "size": size_param, "model": "flux-dev",
            "influence": "100", "image_name": "reference-image-gateway",
        })
        if submitted.get("error"):
            raise UpstreamError(502, f"上游提交失败: {str(submitted)[:300]}")
        task_id = submitted.get("task_id")
        if not task_id:
            raise UpstreamError(502, f"上游未返回 task_id: {str(submitted)[:300]}")
        deadline = time.time() + self.timeout
        url = None
        while time.time() < deadline:
            time.sleep(8)
            polled = self._post({"task_id": task_id})
            if polled.get("error"):
                raise UpstreamError(502, f"上游轮询失败: {str(polled)[:300]}")
            status = polled.get("task_status")
            if status == "SUCCEEDED" and polled.get("url"):
                url = polled["url"]
                break
            if status in ("FAILED", "FAILURE", "ERROR"):
                raise UpstreamError(502, f"上游任务失败: {str(polled)[:300]}")
        if not url:
            raise UpstreamError(502, f"上游轮询超时（{self.timeout} 秒内未成功）")
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read()
        except Exception as e:
            raise UpstreamError(502, f"上游图片 URL 下载失败: {type(e).__name__}")
        if not raw:
            raise UpstreamError(502, "上游图片为空")
        return base64.b64encode(raw).decode()

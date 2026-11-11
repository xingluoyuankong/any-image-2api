# -*- coding: utf-8 -*-
"""Cloudflare Workers AI 渠道适配器：每日 10,000 Neurons 免费额度（00:00 UTC 重置）。

2026-11-11 官方定价页原文（developers.cloudflare.com/workers-ai/platform/pricing）：
  "Our free allocation allows anyone to use a total of 10,000 Neurons per day
   at no charge. ... All limits reset daily at 00:00 UTC."
生图模型（神经元单价）：
  @cf/black-forest-labs/flux-1-schnell     4.80/512tile + 9.60/step
  @cf/black-forest-labs/flux-2-dev       18.75/输入tile/step + 37.50/输出tile/step
  @cf/black-forest-labs/flux-2-klein-4b   5.37/输入tile + 26.05/输出tile
  @cf/black-forest-labs/flux-2-klein-9b 1363.64/首MP + 181.82/后续MP
  @cf/leonardo/lucid-origin             636.00/512tile + 12.00/step
  @cf/leonardo/phoenix-1.0              530.00/512tile + 10.00/step
按 10k Neurons/天算，flux-1-schnell（4 步 512² ≈ 43 neurons）≈ 230 张/天。

REST 契约（本环境 2026-11-11 实测，无凭证时返回 401 Authentication error 而非 404，
证明路径正确）：
  POST https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{model}
  Authorization: Bearer <API_TOKEN>
  Content-Type: application/json
  body: {"prompt": "...", "steps": 4, "guidance": 7.5}   # 字段随模型略有差异
  resp: {"result": {...}, "success": true, "errors": [], "messages": []}
  ⚠️ 返回体里图片字段随模型不同（可能是 base64 字符串、或 {image: "..."}），
     本适配器按多种形态兜底解析；真跑通后按实测收紧。
另有 OpenAI 兼容端点 /client/v4/accounts/{id}/ai/v1/...（GET 405 = 需 POST）。

凭证（必须，缺一即 400 明确报错，不伪造）：
  CLOUDFLARE_ACCOUNT_ID   Cloudflare account id（32 位 hex）
  CLOUDFLARE_API_TOKEN    带 "Workers AI - Read/Edit" 或 Account:AI 权限的 API Token
来源：环境变量优先，绝不写死在代码/仓库/对话。
"""
from __future__ import annotations

import base64
import json
import os
import urllib.error
import urllib.request

BASE = "https://api.cloudflare.com/client/v4/accounts"
UA = "any-image-2api/cloudflare-adapter/1"

MODEL_MAP = {
    "flux-1-schnell": "@cf/black-forest-labs/flux-1-schnell",
    "flux-2-dev": "@cf/black-forest-labs/flux-2-dev",
    "flux-2-klein-4b": "@cf/black-forest-labs/flux-2-klein-4b",
    "flux-2-klein-9b": "@cf/black-forest-labs/flux-2-klein-9b",
    "lucid-origin": "@cf/leonardo/lucid-origin",
    "phoenix-1.0": "@cf/leonardo/phoenix-1.0",
}


class UpstreamError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def _creds():
    account = (os.environ.get("CLOUDFLARE_ACCOUNT_ID") or "").strip()
    token = (os.environ.get("CLOUDFLARE_API_TOKEN") or "").strip()
    if not account or not token:
        raise UpstreamError(
            400,
            "cloudflare 渠道未配置凭证：请设置环境变量 CLOUDFLARE_ACCOUNT_ID 与 "
            "CLOUDFLARE_API_TOKEN（Workers AI 权限），不要把密钥写进仓库。",
        )
    return account, token


def _extract_b64(result):
    """从 Cloudflare result 里挖出图片：兼容 base64 / data: / {image:..} / 二进制描述。"""
    if isinstance(result, str):
        s = result
    elif isinstance(result, dict):
        for k in ("image", "b64", "b64_json", "data", "output", "result"):
            if k in result:
                return _extract_b64(result[k])
        return None
    elif isinstance(result, list) and result:
        return _extract_b64(result[0])
    else:
        return None
    if not isinstance(s, str):
        return None
    if s.startswith("data:"):
        return s.split(",", 1)[1] if "," in s else None
    # 纯 base64：用长度与字符集粗判（真图 base64 通常 > 1KB）
    if len(s) > 512:
        try:
            base64.b64decode(s, validate=True)
            return s
        except Exception:
            return None
    return None


class CloudflareChannel:
    name = "cloudflare"

    def __init__(self, spec):
        self.spec = spec
        self.timeout = int(spec.get("timeout") or 120)

    def credential_status(self):
        try:
            _creds()
            return {"mode": "api_token", "key_present": True}
        except UpstreamError:
            return {"mode": "api_token", "key_present": False}

    def generate(self, prompt, aspect_ratio="1:1", steps=None, seed=0,
                 negative_prompt="", model=None, size=None, width=None, height=None,
                 style=None, enhance_prompt=False, images=None, **kw):
        if images:
            raise UpstreamError(400, "cloudflare 渠道暂不支持图生图输入（images），仅文生图")
        account, token = _creds()
        alias = (model or "flux-1-schnell").strip().lower()
        alias = alias.split("/", 1)[1] if "/" in alias else alias
        upstream = MODEL_MAP.get(alias)
        if not upstream:
            raise UpstreamError(400, f"cloudflare 未知模型 {alias}，可选：{', '.join(MODEL_MAP)}")

        final_prompt = prompt
        if enhance_prompt:
            final_prompt += ", highly detailed, sharp focus, professional lighting, 4k"
        body = {"prompt": final_prompt, "steps": max(1, min(int(steps or 4), 8))}
        if seed:
            body["seed"] = int(seed)
        if negative_prompt:
            body["negative_prompt"] = negative_prompt

        url = f"{BASE}/{account}/ai/run/{upstream}"
        req = urllib.request.Request(
            url, data=json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json", "User-Agent": UA},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            text = ""
            try:
                text = e.read().decode("utf-8", "ignore")[:300]
            except Exception:
                pass
            raise UpstreamError(e.code, f"Cloudflare 上游错误 ({e.code}): {text}")
        except Exception as e:
            raise UpstreamError(502, f"Cloudflare 请求失败: {type(e).__name__}: {str(e)[:200]}")

        # 部分模型直接返回二进制图片（不是 JSON）
        if raw[:4] in (b"\x89PNG",) or raw[:2] == b"\xff\xd8" or raw[:4] == b"RIFF":
            return base64.b64encode(raw).decode()
        try:
            data = json.loads(raw.decode("utf-8", "ignore"))
        except Exception:
            raise UpstreamError(502, f"Cloudflare 返回非 JSON 且非图片: {raw[:120]!r}")
        if data.get("success") is False:
            errs = data.get("errors") or []
            msg = errs[0].get("message", "") if errs else str(data)[:200]
            raise UpstreamError(502, f"Cloudflare 调用失败: {msg}")
        b64 = _extract_b64(data.get("result"))
        if not b64:
            raise UpstreamError(502, f"Cloudflare 返回体里未找到图片 base64: {str(data)[:300]}")
        return b64

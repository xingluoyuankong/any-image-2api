# -*- coding: utf-8 -*-
"""Turnstile 求解 + 代理轮换的共用小模块（any-image-2api，stdlib 零依赖）。

设计原则（实测结论，不是猜测）：
- imagefree 文生图：2026-10-30 从 AWS 实测，空 turnstile_token 也能提交并轮询到 completed，
  所以文生图不强制求解器；图生图空 token 回 400 "Human verification failed"，必须有 token。
- aifreeforever 文生图/图生图：从 AWS 实测，无 token 直接回 Cloudflare 挑战 HTML，必须有 token；
  且听风站当前也报“验证码求解失败 / 求解熔断”，说明求解器本身就是瓶颈，不能假装它一定能用。
- 求解器配置不在代码里、不在聊天里：只读服务器上的文件/环境变量。
  CF_SOLVER_URL（默认 https://cf-solver.xzxyuan.ccwu.cc）
  CF_SOLVER_API_KEY_FILE（默认 data/cf_solver_key.txt，600；文件不存在 = 求解器未配置，
  适配器明报错 503，不伪造 token、不回落空 token 去撞运气——aifreeforever 空 token 只会撞挑战页）。
- 代理轮换：PROXY_LIST_FILE（默认 data/proxies.txt，一行一个代理 URL，空行/#注释跳过；
  文件不存在 = 直连，aifreeforever 直连会撞每 IP 每日限额，429 时原样带 waitTime 回去，不隐藏）。
  imagefree 不轮换（听风站就是共享连接/token 池），aifreeforever 才轮换。
"""
from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")


class SolverNotConfigured(Exception):
    pass


def _read_key_file(path):
    try:
        with open(path, encoding="utf-8") as f:
            v = f.read().strip()
        return v or None
    except Exception:
        return None


def solver_config():
    url = os.environ.get("CF_SOLVER_URL", "https://cf-solver.xzxyuan.ccwu.cc").rstrip("/")
    key_file = os.environ.get("CF_SOLVER_API_KEY_FILE", os.path.join(DATA_DIR, "cf_solver_key.txt"))
    key = os.environ.get("CF_SOLVER_API_KEY", "").strip() or _read_key_file(key_file)
    return url, key


def solve_turnstile(page_url, sitekey, timeout=90):
    """返回 token 字符串；未配置时抛 SolverNotConfigured，求解失败时抛 RuntimeError（带上游原文前 300 字）。"""
    url, key = solver_config()
    if not key:
        raise SolverNotConfigured("Turnstile 求解器未配置：服务器上没有 cf_solver_key 文件，无法求解 token")
    payload = {"type": "turnstile", "url": page_url, "sitekey": sitekey, "timeout": int(timeout)}
    req = urllib.request.Request(
        url + "/v1/solve", data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "X-API-Key": key}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=int(timeout) + 30) as resp:
            data = json.loads(resp.read().decode("utf-8", "ignore"))
    except urllib.error.HTTPError as e:
        text = ""
        try:
            text = e.read().decode("utf-8", "ignore")[:300]
        except Exception:
            pass
        raise RuntimeError(f"求解器 HTTP {e.code}: {text}")
    except Exception as e:
        raise RuntimeError(f"求解器请求失败: {type(e).__name__}: {str(e)[:300]}")
    token = data.get("token") or data.get("value") or ""
    if not data.get("ok") or not token:
        raise RuntimeError(f"求解器未返回 token: {str(data)[:300]}")
    return token


class ProxyRotator:
    """文件代理轮换：轮询取下一个；文件 mtime 变了就重读，前端增删代理不用重启服务即生效。
    文件不存在/为空 = 直连（返回 None）。"""

    def __init__(self, path=None):
        self.path = path or os.environ.get("PROXY_LIST_FILE", os.path.join(DATA_DIR, "proxies.txt"))
        self._lock = threading.Lock()
        self._idx = 0
        self._mtime = None
        self._proxies = self._load()

    def _load(self):
        try:
            self._mtime = os.path.getmtime(self.path)
        except Exception:
            self._mtime = None
        try:
            with open(self.path, encoding="utf-8") as f:
                out = []
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        out.append(line)
                return out
        except Exception:
            return []

    def _reload_if_changed(self):
        try:
            mt = os.path.getmtime(self.path)
        except Exception:
            mt = None
        if mt != self._mtime:
            self._proxies = self._load()

    def next(self):
        with self._lock:
            self._reload_if_changed()
            if not self._proxies:
                return None
            p = self._proxies[self._idx % len(self._proxies)]
            self._idx += 1
            return p

    def count(self):
        with self._lock:
            self._reload_if_changed()
            return len(self._proxies)

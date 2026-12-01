# -*- coding: utf-8 -*-
"""Turnstile 求解 + 代理轮换的共用小模块（any-image-2api，stdlib 零依赖）。

设计原则（实测结论，不是猜测）：
- imagefree 文生图：2026-10-30 从 AWS 实测，空 turnstile_token 也能提交并轮询到 completed，
  所以文生图不强制求解器；图生图空 token 回 400 "Human verification failed"，必须有 token。
- aifreeforever 文生图/图生图：从 AWS 实测，无 token 直接回 Cloudflare 挑战 HTML，必须有 token；
  且听风站当前也报“验证码求解失败 / 求解熔断”，说明求解器本身就是瓶颈，不能假装它一定能用。
- 求解器配置不在代码里、不在聊天里：只读服务器上的文件/环境变量。
  内置 Camoufox 求解器优先（2026-12-01 爸爸令内置，不再只依赖外部调用）：
  本机浏览器直接解，子进程跑，不拖垮网关；失败/未安装时回落外部 cf-solver。
  SOLVER_BACKEND=auto（默认，内置优先、外部兜底）/local（只内置）/remote（只外部）。
  CAMOUFOX_SOLVER_PYTHON 指定跑内置求解的 Python（默认网关自带 venv，否则当前解释器）。
  外部 cf-solver：CF_SOLVER_URL（默认 https://cf-solver.xzxyuan.ccwu.cc）
  CF_SOLVER_API_KEY_FILE（默认 data/cf_solver_key.txt，600；文件不存在 = 外部求解器未配置，
  适配器明报错 503，不伪造 token、不回落空 token 去撞运气——aifreeforever 空 token 只会撞挑战页）。
- 代理轮换：PROXY_LIST_FILE（默认 data/proxies.txt，一行一个代理 URL，空行/#注释跳过；
  文件不存在 = 直连，aifreeforever 直连会撞每 IP 每日限额，429 时原样带 waitTime 回去，不隐藏）。
  imagefree 不轮换（听风站就是共享连接/token 池），aifreeforever 才轮换。
"""
from __future__ import annotations

import json
import os
import sys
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


def _local_python():
    """内置求解子进程用的 Python：CAMOUFOX_SOLVER_PYTHON 优先，否则网关自带 venv，
    再否则当前解释器。返回路径或 None。"""
    p = os.environ.get("CAMOUFOX_SOLVER_PYTHON", "").strip()
    if p and os.path.isfile(p) and os.access(p, os.X_OK):
        return p
    venv_py = "/opt/any-image-2api/venv/bin/python"
    if os.path.isfile(venv_py) and os.access(venv_py, os.X_OK):
        return venv_py
    return sys.executable or None


def _solve_local(page_url, sitekey, timeout, proxy=None):
    """调内置 Camoufox 求解器（子进程）：成功返回 token；失败抛 RuntimeError，
    未安装抛 LocalSolverUnavailable（本模块内定义，避免 solver.py 顶层 import camoufox）。"""
    import subprocess

    py = _local_python()
    if not py:
        raise RuntimeError("找不到可用的 Python 解释器来跑内置求解器")
    cmd = [py, "-m", "channels.camoufox_solver", "--url", page_url,
           "--timeout", str(int(timeout))]
    if sitekey:
        cmd += ["--sitekey", sitekey]
    if proxy:
        cmd += ["--proxy", proxy]
    try:
        r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                           timeout=int(timeout) + 90)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"内置求解子进程超时（{int(timeout) + 90} 秒）")
    except Exception as e:
        raise RuntimeError(f"内置求解子进程启动失败: {type(e).__name__}: {str(e)[:200]}")
    out = (r.stdout or "").strip()
    data = None
    for line in reversed(out.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
            break
        except Exception:
            continue
    if isinstance(data, dict) and data.get("ok") and data.get("token"):
        return data["token"]
    err = ""
    if isinstance(data, dict):
        if data.get("kind") == "unavailable":
            raise LocalSolverUnavailable(str(data.get("error") or "内置求解器未安装")[:300])
        err = str(data.get("error") or "")[:300]
    if not err:
        err = (r.stderr or "").strip()[-300:] or f"子进程退出码 {r.returncode}，无输出"
    raise RuntimeError(f"内置求解失败: {err}")


class LocalSolverUnavailable(Exception):
    pass


def _solve_remote(page_url, sitekey, timeout=90):
    """外部 cf-solver（原逻辑，原样保留作兜底）。"""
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


def solve_turnstile(page_url, sitekey, timeout=90, proxy=None):
    """返回 token 字符串；未配置时抛 SolverNotConfigured，求解失败时抛 RuntimeError。

    后端选择（SOLVER_BACKEND 环境变量，默认 auto）：
    - auto：先试内置 Camoufox 求解器（本机浏览器，不调外部），失败再回落外部 cf-solver；
    - local：只用内置求解器；remote：只用外部 cf-solver（旧行为）。
    proxy：可选代理 URL，内置求解时浏览器走该出口，外部求解时由求解器侧决定。
    """
    backend = os.environ.get("SOLVER_BACKEND", "auto").strip().lower() or "auto"
    if backend in ("local", "auto"):
        # auto：内置先试，但给它一个上限（90 秒）——实测 managed 挑战要么较快完成、
        # 要么一直卡住（imagefree 编辑器页 180 秒 0 token）；卡满整个 timeout 再回落
        # 只会白白拖慢图生图。外部是已验证能成的路（同页 85.7 秒），给它完整 timeout。
        # local：只用内置时不截（调用方自己定的 timeout 就是上限）。
        local_timeout = min(int(timeout), 90) if backend == "auto" else int(timeout)
        try:
            return _solve_local(page_url, sitekey, local_timeout, proxy=proxy)
        except LocalSolverUnavailable as e:
            if backend == "local":
                raise SolverNotConfigured(str(e)) from e
            # auto：内置不可用（未安装），回落外部
            local_err = str(e)
        except Exception as e:
            if backend == "local":
                raise
            local_err = str(e)[:200]
        else:
            local_err = ""
        # auto 回落外部：外部也失败时把两边原因都带上
        try:
            return _solve_remote(page_url, sitekey, timeout)
        except SolverNotConfigured:
            raise SolverNotConfigured(
                f"Turnstile 求解器未配置：内置 Camoufox 求解失败（{local_err}），"
                "且服务器上没有 cf_solver_key 文件（外部求解器也不可用）"
            )
        except Exception as e:
            raise RuntimeError(f"内外求解器都失败：内置（{local_err}）；外部（{str(e)[:200]}）")
    return _solve_remote(page_url, sitekey, timeout)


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

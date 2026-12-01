# -*- coding: utf-8 -*-
"""内置 Camoufox 求解器（any-image-2api，项目内求解，不再只依赖外部 cf-solver）。

设计（2026-12-01 爸爸令：把 Camoufox 求解器内置到项目中，而不是外部调用）：
- 本模块是网关自带的 Turnstile 求解器：用 Camoufox（Firefox 隐身指纹浏览器）
  在本机打开目标页，等 Turnstile 控件自己出 token，直接取回。
- 运行方式：默认走子进程（`python3 -m channels.camoufox_solver --url ...`），
  浏览器卡死/崩溃不会拖垮网关主进程；`channels/solver.py` 的 solve_turnstile
  优先调本模块，失败/未安装时才回落到外部 cf-solver（SOLVER_BACKEND 环境变量可改）。
- 依赖是可选的：camoufox + playwright 只在求解时才 import，没装时报
  LocalSolverUnavailable，不影响网关其余功能。网关本体仍是 stdlib 零依赖。
- token 只通过返回值/子进程 stdout 的 JSON 回传，绝不写日志、不写文件。
- 每次求解用全新临时 profile（不共享、不上锁，并发求解互不干扰）；
  持久 profile 是后续优化（cf-solver 实测持久化有助于过验证），v1 先不做。
- 代理：支持 --proxy 传一个代理 URL（http/https/socks5），浏览器走该出口；
  不传则直连。网关侧由 solver.py 把池子里的代理轮询传进来。
- 控件渲染（2026-12-01 AWS 实测，imagefree 编辑器页）：
  站方控件被动加载时根本不渲染（无 iframe、无 sitekey、无 token），须显式渲染。
  注入路径只有一条能走：页面内 fetch() 取回 api.js 文本（200，87KB 真 JS），
  再在页面 JS 上下文里 eval()——<script src> 会被 Cloudflare 挑战（onload 触发
  但对象未定义），DOM 插入的内联脚本不执行（文档响应头里并无 CSP，原因未明）。
  显式渲染在目标页自身域名下进行，token 的 hostname 与站方一致。
  渲染后控件可能出复选框，模块会点一次；managed 挑战则等它自己出 token。
- 持久 profile（2026-12-01 AWS 实测）：
  全新临时 profile 下 managed 挑战 180 秒不出 token（控件渲染了、两个 challenge
  iframe 都在、无复选框可点，就是一直不完成）。外部 cf-solver 同页 85.7 秒成功，
  靠的就是持久 profile 里的 clearance + 持续拟人鼠标移动。本模块因此也用持久
  profile（data/camoufox-profiles/<host>，成功求解的 clearance 会留给下次），
  并在等待期间每 8 秒做一次随机鼠标移动。持久 profile 打不开（如并发锁）时
  自动回落到全新临时 profile，不阻塞求解。
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import sys
import time
import urllib.parse

SITEKEY_RE = re.compile(r"0x4AAAA[A-Za-z0-9_-]{15,}")

# 网关根目录（channels/ 的父目录），持久 profile 存在 ROOT/data/camoufox-profiles/ 下。
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_TOKEN_JS = """() => {
  const grab = (doc) => {
    const el = doc.querySelector('[name="cf-turnstile-response"]');
    if (el && el.value) return el.value;
    if (doc.defaultView && doc.defaultView.turnstile) {
      try { const t = doc.defaultView.turnstile.getResponse(); if (t) return t; } catch(e) {}
    }
    return null;
  };
  return grab(document);
}"""


class LocalSolverUnavailable(Exception):
    pass


def _parse_proxy(proxy_url):
    """代理 URL 字符串 -> Playwright proxy dict；非法返回 None。"""
    if not proxy_url:
        return None
    try:
        u = urllib.parse.urlparse(proxy_url.strip())
    except Exception:
        return None
    if not u.hostname or not u.port:
        return None
    d = {"server": f"{u.scheme}://{u.hostname}:{u.port}"}
    if u.username:
        d["username"] = urllib.parse.unquote(u.username)
    if u.password:
        d["password"] = urllib.parse.unquote(u.password)
    return d


_INJECT_JS = """() => {
  return (async () => {
    if (window.turnstile) return true;
    try {
      // 实测结论（AWS，2026-12-01）：
      //  - <script src> 拉 api.js 会被 Cloudflare 挑战（onload 触发但对象未定义）；
      //  - DOM 插入的内联脚本（手动 createElement / Playwright add_script_tag）都不执行，
      //    且文档响应头里并无 CSP——原因未明，但结果可复现；
      //  - 唯一可行的是在页面 JS 上下文里 fetch() 取回 api.js 文本（200，87KB 真 JS）
      //    再直接 eval()。evaluate 本身就是浏览器自动化在页内执行 JS，不走 DOM。
      const resp = await fetch('https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit');
      if (!resp.ok) return 'fetch:' + resp.status;
      const code = await resp.text();
      if (!code || code.indexOf('turnstile') === -1) return 'nocode';
      eval(code);
      for (let i = 0; i < 25; i++) {
        if (window.turnstile) return true;
        await new Promise(r => setTimeout(r, 200));
      }
      return 'no-turnstile-after-eval';
    } catch (e) { return 'ERR:' + String(e).slice(0, 150); }
  })();
}"""

_RENDER_JS = """(sitekey) => {
  try {
    const div = document.createElement('div');
    div.id = 'cf-solver-widget';
    div.style.cssText = 'position:fixed;left:10px;bottom:10px;z-index:99999;background:#fff;padding:8px;';
    document.body.appendChild(div);
    const wid = window.turnstile.render(div, {
      sitekey: sitekey,
      callback: (tok) => { window.__solved_token = tok; },
      'error-callback': () => { window.__solved_error = 'render error'; },
    });
    window.__widget_id = wid;
    return String(wid);
  } catch (e) { return 'ERR:' + e.message; }
}"""

_GET_TOKEN_JS = """() => {
  if (window.__solved_token) return window.__solved_token;
  if (window.turnstile && window.__widget_id !== undefined) {
    try { const t = window.turnstile.getResponse(window.__widget_id); if (t) return t; } catch(e) {}
  }
  const el = document.querySelector('[name="cf-turnstile-response"]');
  if (el && el.value) return el.value;
  return null;
}"""


def _find_token(page):
    """主 frame 与所有子 frame 里找 Turnstile token。"""
    for frame in page.frames:
        try:
            t = frame.evaluate(_TOKEN_JS)
        except Exception:
            continue
        if t:
            return t
    # 显式渲染的 widget 回调存在主 frame 的 window 上
    try:
        t = page.evaluate(_GET_TOKEN_JS)
    except Exception:
        t = None
    return t or None


def _find_sitekeys(page):
    """从渲染后 HTML 与 frame URL 里扫 sitekey 候选（只作诊断，不决定成败）。
    Turnstile iframe 的 URL 里带 k=<sitekey>，所以 URL 也要扫。"""
    out = set()
    for frame in page.frames:
        try:
            url = frame.url or ""
        except Exception:
            url = ""
        for m in SITEKEY_RE.findall(url):
            out.add(m)
        try:
            html = frame.content()
        except Exception:
            continue
        for m in SITEKEY_RE.findall(html):
            out.add(m)
    return sorted(out)


def _try_click_checkbox(page):
    """尽力点一次 Turnstile 复选框（managed 挑战通常不用点，点不到也不报错）。"""
    try:
        for frame in page.frames:
            try:
                url = frame.url or ""
            except Exception:
                continue
            if "challenges.cloudflare.com" not in url:
                continue
            # Turnstile 复选框在 iframe 里，通常是一个可点的 label/checkbox
            for sel in ("input[type='checkbox']", "label", "[role='checkbox']"):
                try:
                    loc = frame.locator(sel).first
                    if loc.is_visible(timeout=1000):
                        loc.click(timeout=2000, force=True)
                        return True
                except Exception:
                    continue
    except Exception:
        pass
    return False


def _profile_dir(page_url):
    """持久 profile 目录：data/camoufox-profiles/<host>（成功求解的 clearance 留给下次）。"""
    try:
        host = urllib.parse.urlparse(page_url).hostname or "unknown"
    except Exception:
        host = "unknown"
    host = re.sub(r"[^A-Za-z0-9_.-]", "_", host)[:64]
    return os.path.join(ROOT, "data", "camoufox-profiles", host)


def _launch_browser(Camoufox, pd, page_url):
    """优先用持久 profile 起浏览器；打不开（如并发锁）时回落到全新临时 profile。"""
    profile_dir = _profile_dir(page_url)
    try:
        os.makedirs(profile_dir, exist_ok=True)
        # canvas_noise=False：默认的 canvas 噪声会让浏览器读起来像 Tor/Mullvad 那种
        # 隐私强化版 Firefox（Camoufox 自己报的 LeakWarning），而 managed 挑战对这种
        # 指纹更警惕；关掉它，让 canvas 保持原生 Firefox 行为，更像普通浏览器。
        kw = {"headless": True, "persistent_context": True, "user_data_dir": profile_dir,
              "canvas_noise": False}
        if pd:
            kw["proxy"] = pd
        return Camoufox(**kw)
    except Exception:
        kw = {"headless": True, "canvas_noise": False}
        if pd:
            kw["proxy"] = pd
        return Camoufox(**kw)


def solve_turnstile_local(page_url, sitekey=None, timeout=90, proxy=None):
    """本机 Camoufox 求解：返回 token 字符串；失败抛 RuntimeError，未安装抛 LocalSolverUnavailable。

    sitekey 只作诊断/校验（控件是页面自己渲染的，token 从 DOM 里取，不靠 sitekey 去构造请求）。
    """
    try:
        from camoufox.sync_api import Camoufox
    except Exception as e:
        raise LocalSolverUnavailable(
            f"内置 Camoufox 求解器未安装：{type(e).__name__}（需 pip install camoufox playwright）"
        ) from e

    timeout = int(timeout)
    t0 = time.time()
    clicked = False
    last_move = 0.0
    pd = _parse_proxy(proxy)
    try:
        cm = _launch_browser(Camoufox, pd, page_url)
    except Exception as e:
        raise RuntimeError(f"Camoufox 启动失败: {type(e).__name__}: {str(e)[:300]}") from e
    # Camoufox 必须作上下文管理器用（__enter__ 才返回 Browser/Context）；
    # return 也会触发 __exit__ 关浏览器，不泄漏。
    with cm as browser:
        # __enter__ 返回 Browser（persistent 时返回 BrowserContext）；
        # Playwright 1.62+ 删了 Browser.new_page()，必须经 Context 开页。
        if hasattr(browser, "new_context"):
            page = browser.new_context().new_page()
        else:
            page = browser.new_page()
        try:
            page.goto(page_url, timeout=30000, wait_until="domcontentloaded")
        except Exception as e:
            raise RuntimeError(f"打开目标页失败: {type(e).__name__}: {str(e)[:200]}") from e
        # 轻微鼠标移动（拟人化，帮助 managed 挑战通过）
        try:
            page.mouse.move(random.randint(80, 300), random.randint(80, 300))
            page.mouse.move(random.randint(300, 600), random.randint(200, 400))
        except Exception:
            pass
        rendered = False
        while time.time() - t0 < timeout:
            tok = _find_token(page)
            if tok:
                return tok
            # 等待期间每 8 秒做一次随机鼠标移动（拟人化；外部 cf-solver 同款做法，
            # managed 挑战靠的就是持续的人类活动信号，不是一次性的两下移动）。
            if time.time() - last_move > 8:
                last_move = time.time()
                try:
                    page.mouse.move(random.randint(80, 700), random.randint(80, 500))
                except Exception:
                    pass
            # 10 秒还没 token 且没点过复选框时，尽力点一次再继续等
            if not clicked and time.time() - t0 > 10:
                clicked = _try_click_checkbox(page)
            # 15 秒后仍无 token 且调用方给了 sitekey：在真实目标页上显式渲染一个 widget。
            # （实测：imagefree 编辑器页被动加载时控件根本不渲染，window.turnstile 也不存在；
            #  但挑战 CDN 在 AWS 出口可达，显式渲染可绕过“站方控件懒加载”的问题。
            #  渲染在目标页自身域名下，token 的 hostname 与站方一致。）
            if not rendered and sitekey and time.time() - t0 > 15:
                rendered = True
                try:
                    ok = page.evaluate(_INJECT_JS)
                    if ok is True:
                        wid = page.evaluate(_RENDER_JS, sitekey)
                        if isinstance(wid, str) and wid.startswith("ERR:"):
                            raise RuntimeError(f"显式渲染失败: {wid[:200]}")
                        # 渲染出新控件后，复选框点击要重新给一次机会（之前的点击在渲染前，
                        # 那时控件根本不存在，点的是空气）。
                        clicked = False
                    else:
                        raise RuntimeError(f"turnstile.js 注入失败（{ok}）")
                except RuntimeError:
                    raise
                except Exception as e:
                    raise RuntimeError(f"显式渲染失败: {type(e).__name__}: {str(e)[:200]}")
            time.sleep(2)
        keys = _find_sitekeys(page)
        raise RuntimeError(
            f"内置求解超时（{timeout} 秒内无 Turnstile token）"
            + (f"；页面上扫到的 sitekey：{keys}" if keys else "；页面上未扫到 sitekey")
            + (f"；调用方给的 sitekey：{sitekey}" if sitekey else "")
        )


def main(argv=None):
    ap = argparse.ArgumentParser(description="内置 Camoufox Turnstile 求解器（子进程入口）")
    ap.add_argument("--url", required=True, help="目标页 URL")
    ap.add_argument("--sitekey", default=None, help="Turnstile sitekey（可选，只作诊断）")
    ap.add_argument("--timeout", type=int, default=90)
    ap.add_argument("--proxy", default=None, help="代理 URL（可选）")
    a = ap.parse_args(argv)
    try:
        tok = solve_turnstile_local(a.url, sitekey=a.sitekey, timeout=a.timeout, proxy=a.proxy)
    except LocalSolverUnavailable as e:
        print(json.dumps({"ok": False, "error": str(e), "kind": "unavailable"}, ensure_ascii=False))
        return 2
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)[:500], "kind": "failed"}, ensure_ascii=False))
        return 1
    print(json.dumps({"ok": True, "token": tok}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""perchance userKey 自动获取脚本（网关内置，供适配器在 key 失效时调用）。

用法：
  python3 -m channels.perchance_harvest [key_file] [--timeout 300]
  或直接跑：python3 channels/perchance_harvest.py [key_file]
成功时把 64 位 key 写进 key_file（600），stdout 只打 USERKEY_OK + 长度/前缀；
失败时 exit 1，stdout 打 USERKEY_NOT_FOUND（key 值绝不完整打印）。

取 key 原理（2026-12-02 实测）：
- 在真实浏览器（Camoufox）里打开生成器页，点生成，等页面自己的
  Turnstile 验证通过，截 verifyUser 响应里 status=success /
  already_verified 的那次的 userKey。
- key 认 IP：必须在网关本机（AWS）跑，取到的 key 才跟网关出口 IP 对得上。
- key 短命（<45 分钟），所以这是“用时现取”，不是“一劳永逸”。
- 求解器出的 Turnstile token 不能异地复用（verifyUser 回 invalid_token），
  所以纯协议（不用浏览器）拿不到 key，必须走浏览器。
- 先试无头（轻、快、不用 Xvfb），无头失败再试有头（xvfb-run）。
"""
import json
import os
import random
import sys

PAGE_URL = "https://perchance.org/ai-text-to-image-generator"
TOTAL_MS = 240000
# 成人内容提示自动允许（爸爸令，2026-12-02）：页面若弹出任何关于成人内容
# 的生成/展示/回传提示，一律自动允许。JS 对话框直接点接受；页面里的同意
# 按钮（Allow/Accept/Continue 等）看到就点。
ADULT_ALLOW_WORDS = ("allow", "accept", "continue", "agree", "i understand",
                     "yes", "enter", "confirm", "got it", "ok")


def _auto_allow_adult(page, embed=None):
    """给页面挂 JS 对话框自动接受，并点掉可见的成人内容同意按钮。
    返回点了几个按钮（0 = 没看到提示）。"""
    try:
        page.on("dialog", lambda d: d.accept())
    except Exception:
        pass
    clicked = 0
    for frame in [page] + ([embed] if embed is not None else []):
        try:
            n = frame.evaluate(
                """(words) => {
                    let c = 0;
                    for (const b of document.querySelectorAll('button, a, [role=button]')) {
                        const t = (b.innerText || b.textContent || '').trim().toLowerCase();
                        if (!t) continue;
                        if (words.some(w => t === w || t.startsWith(w + ' ') || t.includes(' ' + w))) {
                            try { b.click(); c++; } catch (e) {}
                        }
                    }
                    return c;
                }""", list(ADULT_ALLOW_WORDS))
            clicked += int(n or 0)
        except Exception:
            pass
    return clicked


def _harvest_once(headless, timeout_ms=TOTAL_MS):
    """跑一次浏览器取 key。返回 key 字符串，失败返回 None。"""
    from camoufox.sync_api import Camoufox

    verify_resps = []

    def on_response(resp):
        try:
            u = resp.url
        except Exception:
            return
        if "verifyUser" in u:
            verify_resps.append(resp)

    def try_read_bodies():
        for resp in list(verify_resps):
            try:
                body = resp.text()
            except Exception:
                continue
            try:
                data = json.loads(body)
            except Exception:
                continue
            if data.get("status") not in ("success", "already_verified"):
                continue
            k = data.get("userKey") or (data.get("data") or {}).get("userKey")
            if k:
                return k
        return None

    userkey = None
    with Camoufox(headless=headless) as browser:
        ctx = browser.new_context() if hasattr(browser, "new_context") else browser
        ctx.on("response", on_response)
        page = ctx.new_page() if hasattr(ctx, "new_page") else browser.new_page()
        # 成人内容提示自动允许（JS 对话框 + 页面同意按钮）。
        _auto_allow_adult(page)
        page.goto(PAGE_URL, timeout=60000, wait_until="domcontentloaded")
        page.wait_for_timeout(2000)
        _auto_allow_adult(page)
        embed = None
        for _ in range(30):
            page.wait_for_timeout(2000)
            for f in page.frames:
                u = f.url or ""
                if ".perchance.org/ai-text-to-image-generator" in u and u != PAGE_URL:
                    embed = f
                    break
            if embed is not None:
                break
        if embed is None:
            return None
        page.wait_for_timeout(3000)
        # 成人内容提示自动允许（embed 里的同意按钮也点掉）。
        _auto_allow_adult(page, embed)
        # 爸爸令：默认只生成 1 张。网站 "How many?" 默认是 4，取 key 时点生成
        # 会白白生成 4 张；先把它改成 1，只生 1 张就够触发验证拿 key。
        try:
            embed.evaluate(
                "() => { const sels = Array.from(document.querySelectorAll('select')); "
                "for (const s of sels) { "
                "  const opts = Array.from(s.options).map(o => o.text); "
                "  if (opts.includes('1') && opts.includes('4')) { "
                "    s.value = '1'; s.dispatchEvent(new Event('change', {bubbles: true})); "
                "    return s.value; } } return null; }")
        except Exception:
            pass
        # 鼠标移到生成按钮附近（给 Turnstile 行为信号），再 JS 点生成。
        try:
            btn = embed.locator("#generateButtonEl")
            box = btn.bounding_box(timeout=10000)
            if box:
                cx = box["x"] + box["width"] / 2
                cy = box["y"] + box["height"] / 2
                x, y = random.randint(100, 400), random.randint(100, 300)
                for _ in range(6):
                    nx = x + (cx - x) * random.uniform(0.2, 0.6)
                    ny = y + (cy - y) * random.uniform(0.2, 0.6)
                    page.mouse.move(nx, ny, steps=random.randint(5, 12))
                    page.wait_for_timeout(random.randint(150, 500))
                    x, y = nx, ny
                page.mouse.move(cx, cy, steps=10)
                page.wait_for_timeout(800)
        except Exception:
            pass
        try:
            embed.evaluate("() => { const b = document.getElementById('generateButtonEl'); if (b) b.click(); return !!b; }")
        except Exception:
            pass
        spent = 0
        while spent < timeout_ms:
            userkey = try_read_bodies()
            if userkey:
                break
            if spent % 30000 < 3000:
                try:
                    page.mouse.move(random.randint(200, 800), random.randint(200, 500), steps=5)
                except Exception:
                    pass
            page.wait_for_timeout(3000)
            spent += 3000
        if not userkey:
            userkey = try_read_bodies()
    return userkey


def main(argv):
    key_file = argv[1] if len(argv) > 1 else None
    if not key_file:
        here = os.path.dirname(os.path.abspath(__file__))
        key_file = os.path.join(os.path.dirname(here), "data", "perchance_userkey.txt")
    timeout_ms = TOTAL_MS
    if "--timeout" in argv:
        try:
            timeout_ms = int(argv[argv.index("--timeout") + 1]) * 1000
        except Exception:
            pass
    mode = "auto"
    if "--mode" in argv:
        try:
            mode = argv[argv.index("--mode") + 1]
        except Exception:
            pass
    # auto：先无头（轻快），失败再有头（有头须在 xvfb-run 下跑才有显示）。
    key = None
    used = None
    if mode in ("auto", "headless"):
        try:
            key = _harvest_once(headless=True, timeout_ms=timeout_ms)
            used = "headless"
        except Exception:
            key = None
    if not key and mode in ("auto", "headed"):
        try:
            key = _harvest_once(headless=False, timeout_ms=timeout_ms)
            used = "headed"
        except Exception:
            key = None
    if not key:
        print("USERKEY_NOT_FOUND", flush=True)
        return 1
    os.makedirs(os.path.dirname(key_file) or ".", exist_ok=True)
    with open(key_file, "w") as f:
        f.write(key)
    try:
        os.chmod(key_file, 0o600)
    except Exception:
        pass
    print("USERKEY_OK mode=%s len=%d prefix=%s" % (used, len(key), key[:8]), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

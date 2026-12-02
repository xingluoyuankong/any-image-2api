#!/usr/bin/env python3
"""perchance 文本服务（提示词优化）userKey 自动获取脚本。
流程：打开生图页 → 点 🧠 → 输入一句想法 → 点对话框 Generate →
截 text-generation.perchance.org/api/generate 请求 URL 里的 userKey，写进文件。
用法：
  python3 -m channels.perchance_text_harvest [key_file] [--timeout 300]
成功写 64 位 key（600），stdout 只打 USERKEY_OK + 长度/前缀；失败 exit 1。
只用无头浏览器（爸爸令）。
"""
import json
import os
import sys
import urllib.parse

BRAIN = "\U0001F9E0"
PAGE_URL = "https://perchance.org/ai-text-to-image-generator"
TOTAL_MS = 240000


def _harvest_once(timeout_ms=TOTAL_MS):
    from camoufox.sync_api import Camoufox

    seen = {}

    def on_request(req):
        try:
            u = req.url
            if "text-generation.perchance.org/api/generate" in u and req.method == "POST":
                seen["url"] = u
        except Exception:
            pass

    with Camoufox(headless=True) as browser:
        ctx = browser.new_context()
        ctx.on("request", on_request)
        page = ctx.new_page()
        page.goto(PAGE_URL, timeout=60000, wait_until="domcontentloaded")
        page.wait_for_timeout(8000)
        embed = None
        for f in page.frames:
            u = f.url or ""
            if ".perchance.org/ai-text-to-image-generator" in u and u != PAGE_URL:
                embed = f
                break
        if embed is None:
            return None
        page.wait_for_timeout(4000)
        embed.evaluate(
            "(brain) => { const bs = Array.from(document.querySelectorAll('button')); "
            "const b = bs.find(x => (x.innerText||'').includes(brain)); "
            "if(b) b.click(); return true; }", BRAIN)
        page.wait_for_timeout(3000)
        embed.evaluate(
            "() => { const tas = Array.from(document.querySelectorAll('textarea')); "
            "const t = tas[tas.length-1]; "
            "const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set; "
            "setter.call(t, 'a red apple'); "
            "t.dispatchEvent(new Event('input', {bubbles: true})); return tas.length; }")
        embed.evaluate(
            "() => { const bs = Array.from(document.querySelectorAll('button')); "
            "const b = bs.find(x => (x.innerText||'').trim() === 'Generate'); "
            "if(b) b.click(); return !!b; }")
        spent = 0
        while spent < timeout_ms:
            u = seen.get("url")
            if u:
                q = urllib.parse.parse_qs(urllib.parse.urlparse(u).query)
                k = (q.get("userKey") or [""])[0]
                if k:
                    return k
            page.wait_for_timeout(3000)
            spent += 3000
    return None


def main(argv):
    key_file = argv[1] if len(argv) > 1 else None
    if not key_file:
        here = os.path.dirname(os.path.abspath(__file__))
        key_file = os.path.join(os.path.dirname(here), "data", "perchance_text_userkey.txt")
    timeout_ms = TOTAL_MS
    if "--timeout" in argv:
        try:
            timeout_ms = int(argv[argv.index("--timeout") + 1]) * 1000
        except Exception:
            pass
    key = _harvest_once(timeout_ms=timeout_ms)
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
    print("USERKEY_OK len=%d prefix=%s" % (len(key), key[:8]), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

#!/usr/bin/env python3
"""perchance 提示词优化（🧠 按钮同款）浏览器版。
文本服务对原始 HTTP 一律 CF 403（直连/WARP 都拦），只能用真浏览器调。
流程：打开生图页 → 点 🧠 → 输入用户提示词 → 点对话框 Generate →
截 text /generate 响应体（t:"..." 词块流），拼成优化后的提示词，打到 stdout。
用法：
  python3 -m channels.perchance_text_opt "提示词" [--timeout 300]
成功 stdout 只打一行 JSON：{"optimized": "..."}；失败 exit 1。
只用无头浏览器（爸爸令）。
"""
import json
import sys

BRAIN = "\U0001F9E0"
PAGE_URL = "https://perchance.org/ai-text-to-image-generator"
# 成人内容提示自动允许（爸爸令，2026-12-02）：页面若弹出任何关于成人内容
# 的生成/展示/回传提示，一律自动允许。
ADULT_ALLOW_WORDS = ("allow", "accept", "continue", "agree", "i understand",
                     "yes", "enter", "confirm", "got it", "ok")


def _auto_allow_adult(page, embed=None):
    """给页面挂 JS 对话框自动接受，并点掉可见的成人内容同意按钮。"""
    try:
        page.on("dialog", lambda d: d.accept())
    except Exception:
        pass
    for frame in [page] + ([embed] if embed is not None else []):
        try:
            frame.evaluate(
                """(words) => {
                    for (const b of document.querySelectorAll('button, a, [role=button]')) {
                        const t = (b.innerText || b.textContent || '').trim().toLowerCase();
                        if (!t) continue;
                        if (words.some(w => t === w || t.startsWith(w + ' ') || t.includes(' ' + w))) {
                            try { b.click(); } catch (e) {}
                        }
                    }
                    return true;
                }""", list(ADULT_ALLOW_WORDS))
        except Exception:
            pass


def _parse_stream(body):
    parts = []
    text = body.decode("utf-8", "ignore") if isinstance(body, (bytes, bytearray)) else str(body)
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("t:"):
            try:
                parts.append(json.loads(line[2:]))
            except Exception:
                continue
    out = "".join(parts).strip()
    for prefix in ("Description: The image shows", "Description:"):
        if out.startswith(prefix):
            out = out[len(prefix):].strip()
            break
    return out


def _optimize_once(prompt, timeout_s=300):
    from camoufox.sync_api import Camoufox

    resp_body = {}

    def on_resp(resp):
        try:
            u = resp.url
            if "text-generation.perchance.org/api/generate" in u:
                try:
                    resp_body["body"] = resp.text()
                except Exception as e:
                    resp_body["err"] = str(e)[:200]
        except Exception:
            pass

    with Camoufox(headless=True) as browser:
        ctx = browser.new_context(viewport={"width": 1280, "height": 900})
        ctx.on("response", on_resp)
        page = ctx.new_page()
        # 成人内容提示自动允许（JS 对话框 + 页面同意按钮）。
        _auto_allow_adult(page)
        page.goto(PAGE_URL, timeout=60000, wait_until="domcontentloaded")
        page.wait_for_timeout(8000)
        _auto_allow_adult(page)
        embed = None
        for f in page.frames:
            u = f.url or ""
            if ".perchance.org/ai-text-to-image-generator" in u and u != PAGE_URL:
                embed = f
                break
        if embed is None:
            return ""
        page.wait_for_timeout(4000)
        # 成人内容提示自动允许（embed 里的同意按钮也点掉）。
        _auto_allow_adult(page, embed)
        embed.evaluate(
            "(brain) => { const bs = Array.from(document.querySelectorAll('button')); "
            "const b = bs.find(x => (x.innerText||'').includes(brain)); "
            "if(b) b.click(); return true; }", BRAIN)
        page.wait_for_timeout(3000)
        embed.evaluate(
            "(p) => { const tas = Array.from(document.querySelectorAll('textarea')); "
            "const t = tas[tas.length-1]; "
            "const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set; "
            "setter.call(t, p); "
            "t.dispatchEvent(new Event('input', {bubbles: true})); return tas.length; }",
            prompt)
        embed.evaluate(
            "() => { const bs = Array.from(document.querySelectorAll('button')); "
            "const b = bs.find(x => (x.innerText||'').trim() === 'Generate'); "
            "if(b) b.click(); return !!b; }")
        # 等响应体完整（final:true）或超时。
        spent = 0
        while spent < timeout_s * 1000:
            body = resp_body.get("body")
            if body and '"final":true' in body:
                return _parse_stream(body)
            page.wait_for_timeout(5000)
            spent += 5000
        # 超时：有 body 就尽量拼，没 body 就空。
        body = resp_body.get("body")
        if body:
            return _parse_stream(body)
        return ""


def main(argv):
    if len(argv) < 2:
        print("usage: perchance_text_opt <prompt> [--timeout N]", file=sys.stderr)
        return 2
    prompt = argv[1]
    timeout = 300
    if "--timeout" in argv:
        try:
            timeout = int(argv[argv.index("--timeout") + 1])
        except Exception:
            pass
    out = _optimize_once(prompt, timeout_s=timeout)
    if not out:
        print(json.dumps({"optimized": ""}, ensure_ascii=False), flush=True)
        return 1
    print(json.dumps({"optimized": out}, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

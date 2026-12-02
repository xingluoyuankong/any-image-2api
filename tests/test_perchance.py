"""Perchance adapter unit test (no external network; _request is faked except
case I, which uses a local echo server on 127.0.0.1).
Cases:
  A) size_for mapping (1:1/16:9/9:16/unknown).
  B) generate: queued once -> success -> download PNG -> b64 out;
     assert generate params (channel/subChannel/resolution/seed -1).
  C) invalid_key -> 401 immediately, 1 generate call.
  D) invalid_data -> 400 immediately, 1 generate call.
  E) no userKey -> 503 naming the key file, 0 HTTP calls.
  F) images input -> 400, 0 HTTP calls.
  G) CF 403 on every egress -> 502 naming Cloudflare + clean-proxy remedy;
     both candidates tried.
  H) queued past a 1s deadline -> 504, no sleep.
  I) real _request against a local server: GET/POST round-trip, CF page
     detected, unreachable SOCKS proxy -> ProxyTransportError.
Usage: python3 tests/test_perchance.py
"""
import base64
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)
import channels.perchance as mod  # noqa: E402  (package import: 相对导入 .solver 才能工作)

REAL_REQUEST = mod._request
REAL_OPTIMIZE = mod.optimize_prompt
# 默认不跑真的提示词优化（会调文本服务）；优化路径由 J 组单独测。
mod.optimize_prompt = lambda prompt, timeout=None: ""

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
CF_HTML = ("<!DOCTYPE html><html><head><title>Just a moment...</title></head>"
           "<body>Checking your browser...</body></html>").encode()

passed, failed = 0, 0


def check(name, cond, extra=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {extra}")


def make_ch(timeout=180):
    return mod.PerchanceChannel({"timeout": timeout})


def fake_request_factory(script, calls):
    """script: list of (url-must-contain, status, body-bytes) in call order."""
    def fake(method, url, params, timeout, proxy=None, json_body=None):
        calls.append({"method": method, "url": url, "params": dict(params),
                      "proxy": proxy, "json_body": json_body})
        idx = len(calls) - 1
        if idx >= len(script):
            raise AssertionError(f"unexpected extra call #{idx + 1}: {method} {url}")
        must, status, body = script[idx]
        assert must in url, f"call #{idx + 1} url {url} lacks {must!r}"
        return status, body, "application/json"
    return fake


# --- A) size_for ---
print("A) size_for")
check("1:1 -> 768x768", mod.size_for("1:1") == ("768x768", 768, 768))
check("16:9 -> 768x512", mod.size_for("16:9") == ("768x512", 768, 512))
check("9:16 -> 512x768", mod.size_for("9:16") == ("512x768", 512, 768))
check("unknown -> 512x512", mod.size_for("21:9") == ("512x512", 512, 512))

# --- B) queued -> success -> download ---
print("B) generate success path")
calls = []
mod.load_userkey = lambda slot=0: "test-key"
mod._egress_candidates = lambda preferred=None: [None]
mod._request = fake_request_factory([
    ("/generate", 200, json.dumps({"status": "queued"}).encode()),
    ("/generate", 200, json.dumps({"status": "success", "imageId": "abc123",
                                    "fileExtension": "png", "width": 512,
                                    "height": 512, "maybeNsfw": False}).encode()),
    ("/downloadTemporaryImage", 200, PNG),
], calls)
t0 = time.time()
out = make_ch().generate("a cat", aspect_ratio="1:1", seed=0)
check("returns b64 of the PNG", out == base64.b64encode(PNG).decode())
check("3 calls (queued, success, download)", len(calls) == 3, f"got {len(calls)}")
check("URL params carry userKey", calls[0]["params"].get("userKey") == "test-key")
check("URL params carry __cacheBust (camelCase)",
      "__cacheBust" in calls[0]["params"] and "__cache_bust" not in calls[0]["params"])
check("URL params carry adAccessCode", "adAccessCode" in calls[0]["params"])
check("body carries channel", (calls[0]["json_body"] or {}).get("channel") == "ai-text-to-image-generator")
check("body carries subChannel", (calls[0]["json_body"] or {}).get("subChannel") == "public")
check("body resolution 768x768", (calls[0]["json_body"] or {}).get("resolution") == "768x768")
check("body prompt", (calls[0]["json_body"] or {}).get("prompt") == "a cat")
check("seed 0 -> -1 (random)", (calls[0]["json_body"] or {}).get("seed") == -1)
check("download uses imageId", calls[2]["params"].get("imageId") == "abc123")
check("queued retry slept ~4s", 3.5 <= time.time() - t0 <= 6.0, f"{time.time() - t0:.1f}s")

# --- C) invalid_key ---
# 默认：自动取 key 失败（浏览器没起），invalid_key 直接 401。
print("C) invalid_key fail-fast")
calls = []
mod.refresh_userkey = lambda slot=0, timeout=None: ""
mod._request = fake_request_factory([
    ("/generate", 200, json.dumps({"status": "invalid_key"}).encode()),
], calls)
try:
    make_ch().generate("a cat")
    check("raises", False)
except mod.UpstreamError as e:
    check("status 401", e.status == 401, f"got {e.status}")
    check("message names userKey", "userKey" in e.message)
check("1 call only", len(calls) == 1)

# --- D) invalid_data ---
print("D) invalid_data fail-fast")
calls = []
mod._request = fake_request_factory([
    ("/generate", 200, json.dumps({"status": "invalid_data"}).encode()),
], calls)
try:
    make_ch().generate("a cat")
    check("raises", False)
except mod.UpstreamError as e:
    check("status 400", e.status == 400, f"got {e.status}")
check("1 call only", len(calls) == 1)

# --- D2) invalid_parameter fail-fast ---
print("D2) invalid_parameter fail-fast")
calls = []
mod._request = fake_request_factory([
    ("/generate", 200, json.dumps({"status": "invalid_parameter"}).encode()),
], calls)
try:
    make_ch().generate("a cat")
    check("raises", False)
except mod.UpstreamError as e:
    check("status 400", e.status == 400, f"got {e.status}")
check("1 call only", len(calls) == 1)

# --- D3) too_many_requests -> 429 when deadline is near ---
print("D3) too_many_requests past deadline")
calls = []
mod._request = fake_request_factory([
    ("/generate", 429, json.dumps({"status": "too_many_requests"}).encode()),
], calls)
try:
    make_ch(timeout=1).generate("a cat")
    check("raises", False)
except mod.UpstreamError as e:
    check("status 429", e.status == 429, f"got {e.status}")
check("1 call only", len(calls) == 1)

# --- E) no userKey (auto-refresh fails) ---
print("E) no userKey")
calls = []
mod.load_userkey = lambda slot=0: ""
mod.refresh_userkey = lambda slot=0, timeout=None: ""
mod._request = fake_request_factory([], calls)
try:
    make_ch().generate("a cat")
    check("raises", False)
except mod.UpstreamError as e:
    check("status 503", e.status == 503, f"got {e.status}")
    check("message names auto-fetch", "自动" in e.message)
check("0 HTTP calls", len(calls) == 0)
mod.load_userkey = lambda slot=0: "test-key"
mod.refresh_userkey = lambda slot=0, timeout=None: "test-key"

# --- E2) no userKey, auto-refresh succeeds -> generation proceeds ---
print("E2) no userKey, auto-refresh ok")
calls = []
mod.load_userkey = lambda slot=0: ""
mod.refresh_userkey = lambda slot=0, timeout=None: "fresh-key"
mod._egress_candidates = lambda preferred=None: [None]
mod._request = fake_request_factory([
    ("/generate", 200, json.dumps({"status": "success", "imageId": "k1",
                                    "fileExtension": "png"}).encode()),
    ("/downloadTemporaryImage", 200, PNG),
], calls)
out = make_ch().generate("a cat", aspect_ratio="1:1", seed=0)
check("returns b64", out == base64.b64encode(PNG).decode())
check("generate used the fresh key",
      calls[0]["params"].get("userKey") == "fresh-key")
mod.load_userkey = lambda slot=0: "test-key"

# --- E3) invalid_key -> auto-refresh -> retry -> success ---
print("E3) invalid_key auto-refresh retry")
calls = []
keys_seen = []
_fake = fake_request_factory([
    ("/generate", 200, json.dumps({"status": "invalid_key"}).encode()),
    ("/generate", 200, json.dumps({"status": "success", "imageId": "k2",
                                    "fileExtension": "png"}).encode()),
    ("/downloadTemporaryImage", 200, PNG),
], calls)

def spy3(method, url, params, timeout, proxy=None, json_body=None):
    if "/generate" in url:
        keys_seen.append(params.get("userKey"))
    return _fake(method, url, params, timeout, proxy, json_body)

mod._request = spy3
mod.refresh_userkey = lambda slot=0, timeout=None: "refreshed-key"
mod.load_userkey = lambda slot=0: "test-key"
out = make_ch().generate("a cat", aspect_ratio="1:1", seed=0)
check("returns b64 after refresh", out == base64.b64encode(PNG).decode())
check("second generate used refreshed key",
      len(keys_seen) == 2 and keys_seen[1] == "refreshed-key",
      f"got {keys_seen}")
mod.load_userkey = lambda slot=0: "test-key"
mod.refresh_userkey = lambda slot=0, timeout=None: "test-key"

# --- E4) invalid_key + auto-refresh fails -> 401 ---
print("E4) invalid_key, refresh fails")
calls = []
mod._request = fake_request_factory([
    ("/generate", 200, json.dumps({"status": "invalid_key"}).encode()),
], calls)
mod.refresh_userkey = lambda slot=0, timeout=None: ""
try:
    make_ch().generate("a cat")
    check("raises", False)
except mod.UpstreamError as e:
    check("status 401", e.status == 401, f"got {e.status}")
check("1 generate call", len(calls) == 1)
mod.refresh_userkey = lambda slot=0, timeout=None: "test-key"

# --- F) images input ---
print("F) images input rejected")
calls = []
mod._request = fake_request_factory([], calls)
try:
    make_ch().generate("edit this", images=["aGVsbG8="])
    check("raises", False)
except mod.UpstreamError as e:
    check("status 400", e.status == 400, f"got {e.status}")
check("0 HTTP calls", len(calls) == 0)

# --- G) CF 403 on every egress ---
print("G) CF 403 rotation")
calls = []
mod._egress_candidates = lambda preferred=None: ["socks5://127.0.0.1:9", None]
mod._request = fake_request_factory([
    ("/generate", 403, CF_HTML),
    ("/generate", 403, CF_HTML),
], calls)
try:
    make_ch().generate("a cat")
    check("raises", False)
except mod.UpstreamError as e:
    check("status 502", e.status == 502, f"got {e.status}")
    check("message names Cloudflare", "Cloudflare" in e.message)
    check("message names the remedy", "干净出口代理" in e.message)
check("both candidates tried", len(calls) == 2, f"got {len(calls)}")
check("candidates in order", [c["proxy"] for c in calls] == ["socks5://127.0.0.1:9", None])

# --- H) queued past deadline ---
print("H) queued past deadline")
calls = []
mod._egress_candidates = lambda preferred=None: [None]
mod._request = fake_request_factory([
    ("/generate", 200, json.dumps({"status": "queued"}).encode()),
], calls)
t0 = time.time()
try:
    make_ch(timeout=1).generate("a cat")
    check("raises", False)
except mod.UpstreamError as e:
    check("status 504", e.status == 504, f"got {e.status}")
check("no 4s sleep (fast fail)", time.time() - t0 < 2.0, f"{time.time() - t0:.1f}s")
check("1 call only", len(calls) == 1)

# --- I) real _request against a local server ---
print("I) real _request (local server)")


class Echo(BaseHTTPRequestHandler):
    def _h(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        if self.path.startswith("/cf"):
            out = CF_HTML
            self.send_response(403)
            self.send_header("Content-Type", "text/html")
        else:
            out = json.dumps({"method": self.command, "path": self.path,
                              "body": body.decode("utf-8", "ignore")}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    do_GET = _h
    do_POST = _h

    def log_message(self, *a):
        pass


# restore the real _request (it was faked above)
real = mod
# 绑 0.0.0.0：urllib 检查走 127.0.0.1（在 no_proxy 里，直连），
# SOCKS 检查走 127.0.0.2（不在 no_proxy 里，curl 才会真的用代理）。
srv = HTTPServer(("0.0.0.0", 0), Echo)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
try:
    status, body, ctype = REAL_REQUEST("GET", f"http://127.0.0.1:{port}/echo",
                                       {"a": "1"}, timeout=10)
    check("GET 200 + JSON", status == 200 and json.loads(body)["method"] == "GET")
    check("GET query encoded", json.loads(body)["path"] == "/echo?a=1")
    status, body, ctype = REAL_REQUEST("POST", f"http://127.0.0.1:{port}/echo",
                                       {"prompt": "x y"}, timeout=10)
    d = json.loads(body)
    check("POST 200 + method POST", status == 200 and d["method"] == "POST")
    check("POST query encoded", d["path"] == "/echo?prompt=x+y")
    status, body, ctype = REAL_REQUEST("POST", f"http://127.0.0.1:{port}/echo",
                                       {"userKey": "k"}, timeout=10,
                                       json_body={"prompt": "hi", "seed": -1})
    d = json.loads(body)
    check("POST JSON body sent", status == 200 and json.loads(d["body"]) == {"prompt": "hi", "seed": -1})
    status, body, ctype = REAL_REQUEST("GET", f"http://127.0.0.1:{port}/cf",
                                       {}, timeout=10)
    check("CF page status 403", status == 403)
    check("_is_cf_block detects it", real._is_cf_block(status, body))
    try:
        REAL_REQUEST("GET", f"http://127.0.0.2:{port}/echo", {},
                     timeout=5, proxy="socks5://127.0.0.1:9")
        check("unreachable SOCKS raises", False)
    except real.ProxyTransportError:
        check("unreachable SOCKS raises ProxyTransportError", True)
finally:
    srv.shutdown()

# --- J) prompt optimization ---
print("J) prompt optimization")
# J1: _parse_text_stream 拼词块 + 去前缀
stream = ('t:"Description: The image shows"\n\nt:" a {red|green} apple"\n\n'
          't:", on a wooden table."\n\n'
          'data:{"text":"","final":true,"stopReason":"natural"}\n')
out = mod._parse_text_stream(stream.encode())
check("stream tokens joined", out == "a {red|green} apple, on a wooden table.", f"got {out!r}")
check("empty stream -> empty", mod._parse_text_stream(b"") == "")
# J2: generate 用优化后的提示词去生图
calls = []
mod.optimize_prompt = lambda prompt, timeout=None: "OPTIMIZED PROMPT"
mod._egress_candidates = lambda preferred=None: [None]
mod._request = fake_request_factory([
    ("/generate", 200, json.dumps({"status": "success", "imageId": "k9",
                                    "fileExtension": "png"}).encode()),
    ("/downloadTemporaryImage", 200, PNG),
], calls)
out = make_ch().generate("a red apple", aspect_ratio="1:1", seed=0, enhance_prompt=True)
check("returns b64 with optimized prompt", out == base64.b64encode(PNG).decode())
check("generate used optimized prompt",
      calls[0]["json_body"].get("prompt") == "OPTIMIZED PROMPT",
      f"got {calls[0]['json_body'].get('prompt')!r}")
# J3: optimize_prompt 返回 "" 时回落用原提示词
calls = []
mod.optimize_prompt = lambda prompt, timeout=None: ""
mod._request = fake_request_factory([
    ("/generate", 200, json.dumps({"status": "success", "imageId": "k9",
                                    "fileExtension": "png"}).encode()),
    ("/downloadTemporaryImage", 200, PNG),
], calls)
out = make_ch().generate("a red apple", aspect_ratio="1:1", seed=0, enhance_prompt=True)
check("falls back to original prompt on empty opt",
      calls[0]["json_body"].get("prompt") == "a red apple")
# J4: enhance_prompt=None（网关未传）时走默认开
calls = []
mod.optimize_prompt = lambda prompt, timeout=None: "OPTIMIZED PROMPT"
mod._request = fake_request_factory([
    ("/generate", 200, json.dumps({"status": "success", "imageId": "k9",
                                    "fileExtension": "png"}).encode()),
    ("/downloadTemporaryImage", 200, PNG),
], calls)
out = make_ch().generate("a red apple", aspect_ratio="1:1", seed=0, enhance_prompt=None)
check("enhance_prompt=None defaults to optimize",
      calls[0]["json_body"].get("prompt") == "OPTIMIZED PROMPT")
mod.optimize_prompt = lambda prompt, timeout=None: ""
# J5: HTTP 不通时走浏览器兜底
import subprocess as _sp
# 恢复真实的 optimize_prompt（wrapper），mock 掉 HTTP 与浏览器子进程
_real_http = mod._optimize_prompt_http
mod._optimize_prompt_http = lambda prompt, timeout=None: ""
class _FakeRun:
    returncode = 0
    stdout = json.dumps({"optimized": "BROWSER OPTIMIZED PROMPT"}, ensure_ascii=False) + "\n"
_real_run = _sp.run
_sp.run = lambda *a, **k: _FakeRun()
try:
    out = REAL_OPTIMIZE("a red apple")
    check("browser fallback returns optimized prompt", out == "BROWSER OPTIMIZED PROMPT", f"got {out!r}")
finally:
    _sp.run = _real_run
    mod._optimize_prompt_http = _real_http
    mod.optimize_prompt = lambda prompt, timeout=None: ""

# --- K) multi-key concurrency: different prompts, different keys ---
print("K) multi-key concurrency")
# K1: slot key files
check("slot 0 file is perchance_userkey.txt",
      os.path.basename(mod._key_file(0)) == "perchance_userkey.txt")
check("slot 1 file is perchance_userkey_slot1.txt",
      os.path.basename(mod._key_file(1)) == "perchance_userkey_slot1.txt")
check("slot 2 file is perchance_userkey_slot2.txt",
      os.path.basename(mod._key_file(2)) == "perchance_userkey_slot2.txt")
# K2: two concurrent generations use DIFFERENT keys (different slots).
# Stub load_userkey per slot; _request records the userKey each call used.
# Use the real slot queue (reset it so both slots are free).
mod._SLOT_QUEUE = None
_keys_by_slot = {0: "key-slot-0", 1: "key-slot-1", 2: "key-slot-2"}
mod.load_userkey = lambda slot=0: _keys_by_slot.get(slot, "")
mod.refresh_userkey = lambda slot=0, timeout=None: _keys_by_slot.get(slot, "")
mod.optimize_prompt = lambda prompt, timeout=None: ""
mod._egress_candidates = lambda preferred=None: [None]
_used_keys = []
_used_lock = threading.Lock()

def _concurrent_fake(method, url, params, timeout, proxy=None, json_body=None):
    if "/generate" in url:
        with _used_lock:
            _used_keys.append(params.get("userKey"))
        # 模拟上游生成耗时，让两个请求真的重叠
        time.sleep(0.5)
        return 200, json.dumps({"status": "success", "imageId": "k-" + str(params.get("userKey")),
                                 "fileExtension": "png"}).encode(), "application/json"
    if "/downloadTemporaryImage" in url:
        return 200, PNG, "image/png"
    raise AssertionError(f"unexpected url {url}")

mod._request = _concurrent_fake
results = {}
errors = {}

def _run_gen(name, prompt):
    try:
        results[name] = make_ch().generate(prompt, aspect_ratio="1:1", seed=0,
                                           enhance_prompt=False)
    except Exception as e:
        errors[name] = e

t0 = time.time()
th1 = threading.Thread(target=_run_gen, args=("a", "a red apple"))
th2 = threading.Thread(target=_run_gen, args=("b", "a blue cat"))
th1.start()
th2.start()
th1.join(timeout=30)
th2.join(timeout=30)
check("both concurrent generations succeeded",
      "a" in results and "b" in results, f"errors={errors}")
check("two generations used two DIFFERENT keys",
      len(set(_used_keys)) == 2, f"used keys={_used_keys}")
check("concurrent run overlapped (faster than 2x serial)",
      time.time() - t0 < 1.8, f"{time.time() - t0:.1f}s")
# K3: slot queue hands back slots (a third generation after both finish works).
mod._SLOT_QUEUE = None
mod.load_userkey = lambda slot=0: "test-key"
mod.refresh_userkey = lambda slot=0, timeout=None: "test-key"
mod._request = fake_request_factory([
    ("/generate", 200, json.dumps({"status": "success", "imageId": "k3",
                                    "fileExtension": "png"}).encode()),
    ("/downloadTemporaryImage", 200, PNG),
], [])
out = make_ch().generate("a third prompt", aspect_ratio="1:1", seed=0,
                         enhance_prompt=False)
check("slot returned to pool, third generation works",
      out == base64.b64encode(PNG).decode())
mod.load_userkey = lambda slot=0: "test-key"
mod.optimize_prompt = lambda prompt, timeout=None: ""

# --- L) 每次调用只生成 1 张图（爸爸令，默认 1） ---
print("L) one image per call")
# L1: generate() 返回单个 b64 字符串（1 张图），不是列表。
mod._SLOT_QUEUE = None
mod._request = fake_request_factory([
    ("/generate", 200, json.dumps({"status": "success", "imageId": "l1",
                                    "fileExtension": "png"}).encode()),
    ("/downloadTemporaryImage", 200, PNG),
], [])
out = make_ch().generate("a single prompt", aspect_ratio="1:1", seed=0,
                         enhance_prompt=False)
check("generate() returns a single b64 string (one image)",
      isinstance(out, str) and out == base64.b64encode(PNG).decode())
# L2: 即使传了 n=3，适配器也只生成 1 张图（多张请多次调用；网关层 main.py
# 会对 n!=1 直接回 400，这里只验适配器本身不按 n 循环生成）。
mod._SLOT_QUEUE = None
mod._request = fake_request_factory([
    ("/generate", 200, json.dumps({"status": "success", "imageId": "l2",
                                    "fileExtension": "png"}).encode()),
    ("/downloadTemporaryImage", 200, PNG),
], [])
out = make_ch().generate("a single prompt", aspect_ratio="1:1", seed=0,
                         enhance_prompt=False, n=3)
check("generate() ignores n and still returns one image",
      isinstance(out, str) and out == base64.b64encode(PNG).decode())

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)

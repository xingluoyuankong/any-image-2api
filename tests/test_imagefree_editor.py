"""imagefree editor pool-rotation unit test (no external network).
Cases:
  A) _is_cf_502 detection (502+CF page -> True; 502+JSON -> False; 200 -> False).
  B) first egress CF 502 -> rotate to direct -> 200 JSON.
  C) all egresses CF 502 -> 502 naming the clean-proxy remedy.
  D) empty pool -> direct only, 1 call.
  E) _poll(via_pool=True) routes status checks through _editor_json.
Usage: python3 tests/test_imagefree_editor.py
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)
import channels.imagefree as mod  # noqa: E402

CF502 = b"error code: 502\n"
passed, failed = 0, 0


def check(name, cond, extra=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {extra}")


# --- A) _is_cf_502 ---
print("A) _is_cf_502")
check("502 + CF page -> True", mod._is_cf_502(502, CF502))
check("502 + JSON body -> False", not mod._is_cf_502(502, b'{"error": "x"}'))
check("200 -> False", not mod._is_cf_502(200, CF502))
check("403 -> False", not mod._is_cf_502(403, CF502))


class FakeRotator:
    def __init__(self, pool):
        self.pool = list(pool)
        self.i = 0

    def count(self):
        return len(self.pool)

    def next(self):
        p = self.pool[self.i % len(self.pool)]
        self.i += 1
        return p


def run_editor(pool, script):
    """script: list of (status, body) per _editor_once call, in order."""
    calls = []
    mod.ProxyRotator = lambda: FakeRotator(pool)

    def fake_once(method, url, payload, referer, timeout, proxy):
        calls.append(proxy)
        idx = len(calls) - 1
        if idx >= len(script):
            raise AssertionError(f"unexpected extra call #{idx + 1}")
        return script[idx]

    mod._editor_once = fake_once
    return calls


# --- B) rotate on CF 502 ---
print("B) rotate on CF 502")
calls = run_editor(["http://127.0.0.1:9"], [
    (502, CF502),
    (200, json.dumps({"uploadUrl": "https://u.example/x", "publicUrl": "https://p.example/x"}).encode()),
])
out = mod._editor_json("POST", "https://imagefree.net/api/ai-photo-editor/upload-url",
                       {"filename": "edit.png", "content_type": "image/png"},
                       "https://imagefree.net/ai-photo-editor")
check("returns parsed JSON", out.get("uploadUrl") == "https://u.example/x")
check("tried pool then direct", calls == ["http://127.0.0.1:9", None], f"got {calls}")

# --- C) all egresses CF 502 ---
print("C) all egresses CF 502")
calls = run_editor(["http://127.0.0.1:9", "http://127.0.0.1:10"], [
    (502, CF502), (502, CF502), (502, CF502),
])
try:
    mod._editor_json("POST", "https://imagefree.net/api/x", {}, "https://imagefree.net/")
    check("raises", False)
except mod.UpstreamError as e:
    check("status 502", e.status == 502, f"got {e.status}")
    check("message names Cloudflare", "Cloudflare" in e.message)
    check("message names the remedy", "干净出口代理" in e.message)
check("tried pool x2 then direct", calls == ["http://127.0.0.1:9", "http://127.0.0.1:10", None],
      f"got {calls}")

# --- D) empty pool -> direct only ---
print("D) empty pool")
calls = run_editor([], [
    (200, json.dumps({"ok": True}).encode()),
])
out = mod._editor_json("GET", "https://imagefree.net/api/x", None, "https://imagefree.net/")
check("returns parsed JSON", out == {"ok": True})
check("direct only, 1 call", calls == [None], f"got {calls}")

# --- E) _poll via_pool ---
print("E) _poll via_pool")
seen = []
orig_editor_json = mod._editor_json


def fake_editor_json(method, url, payload, referer, timeout=30):
    seen.append(url)
    return {"status": "completed", "image": "https://img.example/f.png"}


mod._editor_json = fake_editor_json
got = mod._poll("https://imagefree.net/api/ai-photo-editor/status?taskId=t1",
                "https://imagefree.net/ai-photo-editor", timeout=30, via_pool=True)
check("poll returns image url", got == "https://img.example/f.png")
check("status went through _editor_json", len(seen) == 1 and "status" in seen[0])
mod._editor_json = orig_editor_json

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)

"""Genbox deletion verification: models list, 400 on deleted, keepers, console.
Usage: python3 test_genbox_del.py <base_url> <api_key>
"""
import json
import sys
import urllib.error
import urllib.request

BASE, KEY = sys.argv[1], sys.argv[2]
fails = []


def check(name, ok, info=""):
    print(("PASS " if ok else "FAIL ") + name + (" | " + str(info) if info else ""))
    if not ok:
        fails.append(name)


def req(method, path, body=None):
    r = urllib.request.Request(BASE + path, method=method,
                               data=json.dumps(body).encode() if body is not None else None,
                               headers={"Authorization": "Bearer " + KEY, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=120) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode())
        except Exception:
            return e.code, {}


def gen(model, prompt):
    return req("POST", "/v1/images/generations",
               {"model": model, "prompt": prompt, "aspect_ratio": "1:1"})


s, d = req("GET", "/v1/models")
ids = [m["id"] for m in d.get("data", [])]
chans = []
for i in ids:
    c = i.split("/")[0]
    if c not in chans:
        chans.append(c)
check("G1 models = 4 channels, 7 models, no genbox",
      chans == ["midgenai", "pollinations", "imagefree", "freeforai"]
      and len(ids) == 7 and not any(i.startswith("genbox/") for i in ids),
      f"channels={chans} total={len(ids)}")
s, d = gen("genbox/image-generator", "a red apple on a table")
check("G2 genbox direct -> 400 unknown", s == 400, f"http={s}")
s, d = gen("midgenai/sdxl_lightning", "a red apple on a table")
check("G3 lightning keeper 200", s == 200, f"http={s} dur={d.get('duration_s')}")
s, d = gen("auto", "a red apple on a table")
check("G4 auto apple 200 (no genbox in chain)", s == 200 and "genbox" not in str(d.get("auto_tried")),
      f"http={s} ch={d.get('channel')} tried={d.get('auto_tried')}")
s, d = req("GET", "/api/channels")
names = [c["name"] for c in d.get("channels", [])]
check("G5 api channels = 4", names == ["midgenai", "pollinations", "imagefree", "freeforai"],
      f"names={names}")
with urllib.request.urlopen(BASE + "/console", timeout=30) as resp:
    console = resp.read().decode()
with urllib.request.urlopen(BASE + "/static/app.js?v=panel20", timeout=30) as resp:
    js = resp.read().decode()
check("G6 console panel20, no genbox text", "panel20" in console and "genbox" not in js,
      f"panel20={'panel20' in console} genbox_in_js={'genbox' in js}")
print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)

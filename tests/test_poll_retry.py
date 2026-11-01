"""Pollinations retry + proxy rotation unit test (no network, all fakes).
Cases (timing from real time.sleep):
       A) 503x2 -> ok in 7.0s, 3 calls, no proxy.
       B) always 503 -> raises after 5 calls, 32.0s.
       C) first ok -> 1 call, 0.0s.
       D) always 401 -> raises immediately, 1 call, 0.0s.
       E) 402x1 -> wait 2s -> ok (warp fails), 2 calls, 2.0s.
       F) always 402 -> raises after 3 calls, 4.0s (2 waits).
       G) 402 retry-after 120s -> raises immediately, 1 call, <1s (over cap).
       H) 402 -> WARP(socks) ok -> returns immediately, 1 fetch + 1 socks, <1s.
       I) 402 with Authorization -> SOCKS skipped (0 socks calls), wait 2s -> ok.
       J) pool [p1,p2], p1 402 -> rotate p2 -> ok, no wait, proxies [p1,p2].
       K) pool [p1,p2], p1 transport-dead -> rotate p2 -> ok, proxies [p1,p2].
       L) pool [p1] only, p1 402 -> same bucket NOT retried -> socks fail
          -> wait 2s -> direct ok, proxies [p1, None].
       M) pool [p1,p2,p3] all 402 -> 2 rotations max -> socks fail -> wait 2s
          -> direct ok, proxies [p1,p2,p3,None].
Usage: python3 test_poll_retry.py <path-to-pollinations.py>
"""
import importlib.util
import sys
import time

spec = importlib.util.spec_from_file_location("poll_mod", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

P1 = "http://127.0.0.1:9"
P2 = "http://127.0.0.1:10"
P3 = "http://127.0.0.1:11"


def run_case(name, behavior, pool=None, socks="fail", headers=None):
    calls = {"n": 0, "s": 0, "proxies": []}
    mod.load_pool_proxies = lambda: list(pool or [])
    mod._POOL_IDX = 0

    def fake(url, headers, timeout, proxy=None):
        calls["n"] += 1
        calls["proxies"].append(proxy)
        outcome = behavior(proxy, calls["n"])
        if outcome == "ok":
            return "FAKEB64"
        if outcome == "transport":
            raise mod.ProxyTransportError("fake dead proxy")
        if isinstance(outcome, tuple):
            code, secs = outcome
            raise mod.UpstreamError(code, f"Free limit reached. Retry after {secs}s.")
        raise mod.UpstreamError(outcome, f"fake {outcome}")

    def fake_socks(url, headers, timeout, socks_url):
        calls["s"] += 1
        if socks == "ok":
            return "SOCKB64"
        raise mod.UpstreamError(502, "fake socks fail")

    mod._fetch_image = fake
    mod._fetch_via_socks = fake_socks
    t0 = time.time()
    try:
        res = mod._fetch_retry("http://x", headers or {}, 10)
        dt = time.time() - t0
        print(f"{name}: returned {res} fetch={calls['n']} socks={calls['s']} "
              f"proxies={calls['proxies']} elapsed={dt:.1f}s")
        return res, calls, dt
    except mod.UpstreamError as e:
        dt = time.time() - t0
        print(f"{name}: raised {e.status} fetch={calls['n']} socks={calls['s']} "
              f"proxies={calls['proxies']} elapsed={dt:.1f}s")
        return None, calls, dt


fails = []
res, c, dt = run_case("A 503x2-then-ok", lambda p, n: "ok" if n >= 3 else 503)
if not (res == "FAKEB64" and c["n"] == 3 and c["proxies"] == [None] * 3 and 6.0 <= dt <= 10.0):
    fails.append("A")
res, c, dt = run_case("B always-503", lambda p, n: 503)
if not (res is None and c["n"] == 5 and 30.0 <= dt <= 36.0):
    fails.append("B")
res, c, dt = run_case("C first-ok", lambda p, n: "ok")
if not (res == "FAKEB64" and c["n"] == 1 and dt < 1.0):
    fails.append("C")
res, c, dt = run_case("D always-401", lambda p, n: 401)
if not (res is None and c["n"] == 1 and dt < 1.0):
    fails.append("D")
res, c, dt = run_case("E 402x1-then-ok", lambda p, n: "ok" if n >= 2 else (402, 2))
if not (res == "FAKEB64" and c["n"] == 2 and c["s"] == 1 and 1.5 <= dt <= 4.0):
    fails.append("E")
res, c, dt = run_case("F always-402", lambda p, n: (402, 2))
if not (res is None and c["n"] == 3 and c["s"] == 1 and 3.5 <= dt <= 6.0):
    fails.append("F")
res, c, dt = run_case("G 402-wait-120s", lambda p, n: (402, 120))
if not (res is None and c["n"] == 1 and c["s"] == 1 and dt < 1.0):
    fails.append("G")
res, c, dt = run_case("H 402-socks-ok", lambda p, n: (402, 30), socks="ok")
if not (res == "SOCKB64" and c["n"] == 1 and c["s"] == 1 and dt < 1.0):
    fails.append("H")
res, c, dt = run_case("I 402-auth-skips-socks", lambda p, n: "ok" if n >= 2 else (402, 2),
                      headers={"Authorization": "Bearer X"})
if not (res == "FAKEB64" and c["n"] == 2 and c["s"] == 0 and 1.5 <= dt <= 4.0):
    fails.append("I")
res, c, dt = run_case("J pool-rotate-on-402",
                      lambda p, n: (402, 2) if p == P1 else "ok", pool=[P1, P2])
if not (res == "FAKEB64" and c["proxies"] == [P1, P2] and c["s"] == 0 and dt < 1.0):
    fails.append("J")
res, c, dt = run_case("K pool-rotate-on-dead",
                      lambda p, n: "transport" if p == P1 else "ok", pool=[P1, P2])
if not (res == "FAKEB64" and c["proxies"] == [P1, P2] and dt < 1.0):
    fails.append("K")
res, c, dt = run_case("L single-proxy-no-retry-same",
                      lambda p, n: (402, 2) if p == P1 else "ok", pool=[P1])
if not (res == "FAKEB64" and c["proxies"] == [P1, None] and c["s"] == 1 and 1.5 <= dt <= 4.0):
    fails.append("L")
res, c, dt = run_case("M pool-all-402-then-wait-direct",
                      lambda p, n: (402, 2) if p in (P1, P2, P3) else "ok",
                      pool=[P1, P2, P3])
if not (res == "FAKEB64" and c["proxies"] == [P1, P2, P3, None] and c["s"] == 1
        and 1.5 <= dt <= 4.0):
    fails.append("M")
print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)

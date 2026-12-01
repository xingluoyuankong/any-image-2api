"""内置 Camoufox 求解器 + solver.py 后端分发单测（无浏览器、无外网，全 mock）。

Cases:
  A) _parse_proxy：http/socks5/带账号/非法 -> 正确 dict 或 None。
  B) _solve_local：子进程回 {"ok": true, "token"} -> 返回 token；参数里带 --url/--timeout/--proxy。
  C) _solve_local：子进程回 {"ok": false, "kind": "unavailable"} -> LocalSolverUnavailable。
  D) _solve_local：子进程回 {"ok": false, "error": ...} -> RuntimeError 带原文；无 JSON 输出 -> RuntimeError。
  E) solve_turnstile auto：内置成功 -> 不调外部；内置失败 -> 回落外部成功；
     内置未安装 + 外部未配置 -> SolverNotConfigured（两边原因都带上）。
  F) SOLVER_BACKEND=local：内置未安装 -> SolverNotConfigured；=remote：只调外部。
  G) camoufox_solver CLI：mock solve_turnstile_local 成功 -> stdout JSON ok+token，退出码 0；
     抛 LocalSolverUnavailable -> kind=unavailable，退出码 2。
Usage: python3 tests/test_camoufox_solver.py
"""
import io
import json
import os
import sys
from contextlib import redirect_stdout
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)
import channels.camoufox_solver as cs_mod  # noqa: E402
import channels.solver as solver_mod  # noqa: E402

passed, failed = 0, 0


def check(name, cond, extra=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {extra}")


class FakeRun:
    def __init__(self, stdout="", stderr="", returncode=0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


# A) _parse_proxy
p = cs_mod._parse_proxy("http://127.0.0.1:8080")
check("A1 http proxy", p == {"server": "http://127.0.0.1:8080"}, str(p))
p = cs_mod._parse_proxy("socks5://user:pass@1.2.3.4:1080")
check("A2 socks5+auth", p == {"server": "socks5://1.2.3.4:1080",
                               "username": "user", "password": "pass"}, str(p))
check("A3 empty -> None", cs_mod._parse_proxy("") is None)
check("A4 no port -> None", cs_mod._parse_proxy("http://example.com") is None)
check("A5 garbage -> None", cs_mod._parse_proxy("not a url") is None)

# B) _solve_local 成功
with mock.patch("subprocess.run") as mrun:
    mrun.return_value = FakeRun(stdout='{"ok": true, "token": "tok123"}\n')
    tok = solver_mod._solve_local("https://example.com/p", "0x4AAAAxxx", 90, proxy="http://127.0.0.1:8080")
    check("B1 local returns token", tok == "tok123", str(tok))
    cmd = mrun.call_args[0][0]
    check("B2 cmd has module+url+timeout+proxy",
          "-m" in cmd and "channels.camoufox_solver" in cmd
          and "--url" in cmd and "https://example.com/p" in cmd
          and "--timeout" in cmd and "90" in cmd
          and "--proxy" in cmd and "http://127.0.0.1:8080" in cmd, str(cmd))

# C) _solve_local 未安装
with mock.patch("subprocess.run") as mrun:
    mrun.return_value = FakeRun(stdout='{"ok": false, "error": "no camoufox", "kind": "unavailable"}\n', returncode=2)
    try:
        solver_mod._solve_local("https://example.com/p", None, 30)
        check("C1 unavailable raises", False)
    except solver_mod.LocalSolverUnavailable as e:
        check("C1 unavailable raises", "no camoufox" in str(e), str(e))

# D) _solve_local 失败 / 无 JSON
with mock.patch("subprocess.run") as mrun:
    mrun.return_value = FakeRun(stdout='{"ok": false, "error": "timeout blah", "kind": "failed"}\n', returncode=1)
    try:
        solver_mod._solve_local("https://example.com/p", None, 30)
        check("D1 failed raises RuntimeError", False)
    except RuntimeError as e:
        check("D1 failed raises RuntimeError", "timeout blah" in str(e), str(e))
with mock.patch("subprocess.run") as mrun:
    mrun.return_value = FakeRun(stdout="garbage\n", stderr="boom\n", returncode=1)
    try:
        solver_mod._solve_local("https://example.com/p", None, 30)
        check("D2 no-json raises RuntimeError", False)
    except RuntimeError as e:
        check("D2 no-json raises RuntimeError", "boom" in str(e) or "退出码" in str(e), str(e))

# E) solve_turnstile auto 分发
with mock.patch.object(solver_mod, "_solve_local", return_value="tok-local") as ml, \
     mock.patch.object(solver_mod, "_solve_remote") as mr:
    with mock.patch.dict(os.environ, {"SOLVER_BACKEND": "auto"}):
        tok = solver_mod.solve_turnstile("https://example.com/p", "k", 30)
    check("E1 auto local ok, remote not called", tok == "tok-local" and mr.call_count == 0, f"{tok} {mr.call_count}")
with mock.patch.object(solver_mod, "_solve_local", side_effect=RuntimeError("local boom")) as ml, \
     mock.patch.object(solver_mod, "_solve_remote", return_value="tok-remote") as mr:
    with mock.patch.dict(os.environ, {"SOLVER_BACKEND": "auto"}):
        tok = solver_mod.solve_turnstile("https://example.com/p", "k", 30)
    check("E2 auto local fail -> remote fallback", tok == "tok-remote" and mr.call_count == 1, f"{tok} {mr.call_count}")
# E4) auto 下内置尝试截到 90 秒（调用方给 180 时），外部仍拿完整 timeout
with mock.patch.object(solver_mod, "_solve_local", side_effect=RuntimeError("local boom")) as ml, \
     mock.patch.object(solver_mod, "_solve_remote", return_value="tok-remote") as mr:
    with mock.patch.dict(os.environ, {"SOLVER_BACKEND": "auto"}):
        tok = solver_mod.solve_turnstile("https://example.com/p", "k", 180)
    check("E4 auto local capped at 90, remote gets full timeout",
          tok == "tok-remote"
          and ml.call_args[0][2] == 90
          and mr.call_args[0][2] == 180,
          f"local={ml.call_args} remote={mr.call_args}")
with mock.patch.object(solver_mod, "_solve_local", side_effect=solver_mod.LocalSolverUnavailable("no camoufox")), \
     mock.patch.object(solver_mod, "_solve_remote", side_effect=solver_mod.SolverNotConfigured("no key file")):
    with mock.patch.dict(os.environ, {"SOLVER_BACKEND": "auto"}):
        try:
            solver_mod.solve_turnstile("https://example.com/p", "k", 30)
            check("E3 auto both unconfigured -> SolverNotConfigured", False)
        except solver_mod.SolverNotConfigured as e:
            check("E3 auto both unconfigured -> SolverNotConfigured",
                  "no camoufox" in str(e) and "cf_solver_key" in str(e), str(e))

# F) SOLVER_BACKEND=local / remote
with mock.patch.object(solver_mod, "_solve_local", side_effect=solver_mod.LocalSolverUnavailable("no camoufox")), \
     mock.patch.object(solver_mod, "_solve_remote") as mr:
    with mock.patch.dict(os.environ, {"SOLVER_BACKEND": "local"}):
        try:
            solver_mod.solve_turnstile("https://example.com/p", "k", 30)
            check("F1 local unavailable -> SolverNotConfigured", False)
        except solver_mod.SolverNotConfigured:
            check("F1 local unavailable -> SolverNotConfigured", mr.call_count == 0, f"remote calls {mr.call_count}")
with mock.patch.object(solver_mod, "_solve_local") as ml, \
     mock.patch.object(solver_mod, "_solve_remote", return_value="tok-remote") as mr:
    with mock.patch.dict(os.environ, {"SOLVER_BACKEND": "remote"}):
        tok = solver_mod.solve_turnstile("https://example.com/p", "k", 30)
    check("F2 remote only", tok == "tok-remote" and ml.call_count == 0, f"{tok} {ml.call_count}")

# G) camoufox_solver CLI
with mock.patch.object(cs_mod, "solve_turnstile_local", return_value="tok-cli"):
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cs_mod.main(["--url", "https://example.com/p", "--timeout", "30"])
    data = json.loads(buf.getvalue())
    check("G1 CLI ok json + rc 0", rc == 0 and data.get("ok") is True and data.get("token") == "tok-cli",
          f"rc={rc} {buf.getvalue()!r}")
with mock.patch.object(cs_mod, "solve_turnstile_local", side_effect=cs_mod.LocalSolverUnavailable("no camoufox")):
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cs_mod.main(["--url", "https://example.com/p"])
    data = json.loads(buf.getvalue())
    check("G2 CLI unavailable kind + rc 2", rc == 2 and data.get("kind") == "unavailable", f"rc={rc} {buf.getvalue()!r}")

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)

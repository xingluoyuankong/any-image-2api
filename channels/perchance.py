# -*- coding: utf-8 -*-
"""Perchance 渠道适配器：免费无限生图反代。

协议来源（2026-12-01 逆向，页面实测抓包，不是文档猜测）：
- 2026-12-01 晚 v16 抓包（华为 Camoufox，页面自己点生成）：页面 POST
  /api/generate 时，URL 只带 4 个参数（userKey、requestId（小数）、
  adAccessCode（空）、__cacheBust（小数，驼峰）），其余参数（prompt、
  negativePrompt、seed、resolution、guidanceScale、channel、
  subChannel、userKey、adAccessCode、requestId）全部放在 JSON 请求体里，
  Content-Type: application/json。eeemoon 旧库把全部参数放 query 的
  写法已失效（上游回 invalid_parameter）。
- 轮询：页面 POST /generate 后，轮询 GET /getUserQueuePosition 与
  GET /awaitExistingGenerationRequest；同时也会重发 /generate。
  /generate 的 status=success 时取 imageId（v11 实测）。
- 取图：页面用 GET /downloadTemporaryImageViaProxy?t=<token>；旧库的
  GET /downloadTemporaryImage?imageId= 仍保留作首选（若失效再跟进）。
- 分辨率：页面默认（1:1）用 768x768（v16 实测），旧库 512 档已过期；
  1:1 取 768x768，其余比例暂沿用 512 档待实测。
- userKey 从 /verifyUser 响应体里拿，需要在真实浏览器里现铸 Turnstile
  token 后由页面自己的 JS 调 verifyUser；本适配器不自己铸 token。
- userKey 认 IP：key 只在取它的那个出口 IP 上有效（2026-12-01 实测：
  华为取的 key 在 AWS 调回 invalid_key，AWS 本地取的 key 在 AWS 调
  通过）。所以 key 必须在网关本机（AWS）取，见 harvest 脚本。
- createTicket 不在基本生成流程里，不发。
- 上游模型（2026-12-02 指纹实测 + 第三方交叉验证）：插件页自称 Stable
  Diffusion，但实测文字渲染极强——"WELCOME TO THE GARDEN"、"OPEN 24
  HOURS"、"HELLO" 三组多词文本全部一字不差，SD 1.5/SDXL 根本做不到；
  第三方（mybabes.ai 2026-11-04 文）称 2025 年 5 月后后端换成 FLUX.1
  系，社区确认为 Chroma（FLUX.1 schnell 微调，8.9B 参数，Apache 2.0），
  2026 年 5-6 月开发者又做了成本原因的 "emergency downgrade"，9 月底
  还在修。结论：生图模型是 **FLUX.1 系（社区确认 Chroma）**，不是
  SDXL；但开发者从未官方点名，且做过降级，名字以“FLUX.1 系”为准，
  不写死某个 checkpoint。文本优化模型是 DeepSeek-R1-0528（页面实测
  tokenizer.json，第一方证据），那是文本服务的模型，不是生图模型。

出口现状（2026-12-01 实测，决定性）：
- AWS 直连、WARP（两个出口 IP）、沙箱出口调 generate 与 verifyUser 全回
  Cloudflare "Just a moment" 403，从未走到 API 逻辑；有 key 也一样。
  但 2026-12-01 晚实测：网关在 AWS 上用浏览器同款请求头调 /generate，
  拿到的是 API 的 JSON（invalid_key / invalid_parameter / 429），不是
  CF 拦截页——说明 /generate 的 API 调用本身能通（CF 拦的是页面/verifyUser，
  不是 /generate）。所以本适配器 /generate 走直连即可（仍保留池轮换兜底）。
- 全部出口都 403 时不再无限重试：每个 API 调用最多换 5 个池代理 + WARP
  一次 + 直连一次，随后 502 明说上游 Cloudflare 拦截与解决办法。

注意：该站允许生成和展示成人内容（爸爸 2026-12-01 指出），网关原样透传
提示词、不做内容过滤。maybeNsfw 标志由上游返回，网关不记录、不拦截。

userKey（凭证）：
- 环境变量 PERCHANCE_USER_KEY 优先（所有并发位共用），否则按 slot 读 key
  文件：slot 0 是 data/perchance_userkey.txt，slot i 是
  data/perchance_userkey_slot<i>.txt（600，每次调用现读，不用重启）。
  每个并发位用自己独立的 key，不同提示词才能同时生成（上游按 key 串行）。
- 缺 key 时 503 明说文件路径与手工取 key 的办法；invalid_key 时 401
  直报，不静默重试、不自动删文件。
- key 值只在内存里拼参数，绝不进日志、绝不进 /api/* 的任何返回；
  credential_status 只返回 mode 与 userkey_present 两个布尔级字段。
"""
from __future__ import annotations

import base64
import json
import os
import queue
import random
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from .solver import ProxyRotator

BASE_URL = "https://image-generation.perchance.org/api"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36")
WARP_SOCKS = os.environ.get("PERCHANCE_WARP_SOCKS", "127.0.0.1:1080")
# 每个 API 调用最多换几个池代理（每个代理 = 不同出口 IP；403 是按 IP 拦的，
# 换代理才有意义；超过 5 个再换收益极低，直接报拦截更诚实）。
MAX_POOL_ROTATIONS = 5
# generate 轮询间隔（eeemoon 库实测 4 秒）。
POLL_INTERVAL_S = 4.0

# 比例 → 上游 resolution（页面实测：1:1 用 768x768；其余暂用 512 档待实测）。
RESOLUTIONS = {
    "1:1": "768x768",
    "3:4": "512x768",
    "4:3": "768x512",
    "9:16": "512x768",
    "16:9": "768x512",
}


def size_for(aspect_ratio):
    """比例 → (resolution 串, width, height)，供 main.py 记历史用。"""
    ar = (aspect_ratio or "1:1").strip()
    res = RESOLUTIONS.get(ar, "512x512")
    w, h = res.split("x")
    return res, int(w), int(h)


class UpstreamError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


class ProxyTransportError(Exception):
    pass


def _key_file(slot=0):
    """slot 的 key 文件：slot 0 是老的 data/perchance_userkey.txt，
    其余 slot 是 data/perchance_userkey_slot<i>.txt。"""
    base = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "data")
    if slot == 0:
        return os.path.join(base, "perchance_userkey.txt")
    return os.path.join(base, "perchance_userkey_slot%d.txt" % slot)


def load_userkey(slot=0):
    """slot 的 key：env 优先（所有 slot 共用），否则读该 slot 的 key 文件。"""
    k = os.environ.get("PERCHANCE_USER_KEY", "").strip()
    if k:
        return k
    try:
        with open(_key_file(slot), encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


# key 自动获取：同一时刻只允许一个 harvest 在跑（多请求并发时排队等它，
# 不各自起浏览器）；每次 generate 最多触发 2 次 harvest，避免死循环。
# 注意：harvest 串行是为了省内存（Camoufox 浏览器很重），但生图本身是
# 并行的——每个并发位用自己独立的 key（见下方的 key 池），上游按 key 串行，
# 不同 key 互不阻塞，所以不同提示词可以同时生成。
_HARVEST_LOCK = threading.Lock()
HARVEST_TIMEOUT_S = int(os.environ.get("PERCHANCE_HARVEST_TIMEOUT_S", "300"))
HARVEST_MAX_PER_CALL = 2

# 并发生图（爸爸令，2026-12-02 纠正）：要的是“不同提示词同时生成不同图片”，
# 并发模型（爸爸令，钉死）：每次调用只生成 1 张图，默认 1，不可改。
# 并发不是单次调用生成多张——那又慢又没必要。并发是指多个用户同时多次
# 调用：每次调用带一个不同的提示词、占一个并发位、用一个独立的 key，
# 多个调用并行生成、互不阻塞。上游按 userKey 串行，所以每个并发位必须
# 用自己独立的 key：slot 0 用老的 data/perchance_userkey.txt，
# slot i 用 data/perchance_userkey_slot<i>.txt。
# 并发位 = PERCHANCE_MAX_CONCURRENT（默认 3），每个位一个 key 文件；
# 位不够时新请求在网关里排队等位，不去上游空转。
PERCHANCE_MAX_CONCURRENT = int(os.environ.get("PERCHANCE_MAX_CONCURRENT", "3"))
_MAX_SLOTS = max(1, PERCHANCE_MAX_CONCURRENT)
# 可用并发位的队列（放 slot 编号）；generate() 取一个位，用完还回去。
_SLOT_QUEUE = None
_SLOT_QUEUE_LOCK = threading.Lock()


def _slot_queue():
    """并发位队列（懒建，建好后 slot 数固定）。"""
    global _SLOT_QUEUE
    with _SLOT_QUEUE_LOCK:
        if _SLOT_QUEUE is None:
            q = queue.Queue()
            for i in range(_MAX_SLOTS):
                q.put(i)
            _SLOT_QUEUE = q
        return _SLOT_QUEUE


def _harvest_python():
    """跑 harvest 脚本用的 python：优先网关自己的 venv（有 camoufox），
    否则用当前解释器。"""
    venv_py = "/opt/any-image-2api/venv/bin/python"
    if os.path.isfile(venv_py) and os.access(venv_py, os.X_OK):
        return venv_py
    return sys.executable


def refresh_userkey(slot=0, timeout=None):
    """调用时自动取 key（只用无头浏览器，爸爸令），取进该 slot 的 key 文件。
    成功返回新 key（已写进 slot 的 key 文件），失败返回 ""。
    加锁：并发请求只跑一个 harvest，其余的等它完成再读文件。
    注意：如果 env 给了固定 key，所有 slot 共用它，不自动取（返回 ""）。"""
    if os.environ.get("PERCHANCE_USER_KEY", "").strip():
        return ""  # env 给了固定 key，不自动取
    timeout = int(timeout or HARVEST_TIMEOUT_S)
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "perchance_harvest.py")
    if not os.path.isfile(script):
        return ""
    py = _harvest_python()
    key_file = _key_file(slot)
    with _HARVEST_LOCK:
        # 别的请求可能刚取完，先读一次，免得重复取。
        k = load_userkey(slot)
        if k:
            return k
        try:
            r = subprocess.run(
                [py, script, key_file, "--mode", "headless",
                 "--timeout", str(timeout)],
                capture_output=True, timeout=timeout + 30)
        except Exception:
            return load_userkey(slot)
        if r.returncode == 0:
            k = load_userkey(slot)
            if k:
                return k
        return load_userkey(slot)


TEXT_BASE_URL = "https://text-generation.perchance.org/api"
# 提示词优化（🧠 按钮同款，文本模型 DeepSeek-R1-0528，实测页面抓包确认）：
# 先调文本服务把用户的一句想法扩写成带花括号随机块的完整描述，再拿它去生图。
# 文本生成慢（推理模型，实测 2–4 分钟才出完），超时/失败就回落用原提示词，
# 不阻塞生图。
TEXT_OPT_TIMEOUT_S = int(os.environ.get("PERCHANCE_TEXT_TIMEOUT_S", "240"))
_TEXT_HARVEST_LOCK = threading.Lock()


def _text_key_file():
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "data", "perchance_text_userkey.txt")


def load_text_userkey():
    """文本服务 key：env 优先，否则 data/perchance_text_userkey.txt（现读）。"""
    k = os.environ.get("PERCHANCE_TEXT_USER_KEY", "").strip()
    if k:
        return k
    try:
        with open(_text_key_file(), encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def refresh_text_userkey(timeout=None):
    """调用时自动取文本服务 key（只用无头浏览器）。成功返回新 key，失败返回 ""。"""
    if os.environ.get("PERCHANCE_TEXT_USER_KEY", "").strip():
        return ""
    timeout = int(timeout or HARVEST_TIMEOUT_S)
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "perchance_text_harvest.py")
    if not os.path.isfile(script):
        return ""
    py = _harvest_python()
    key_file = _text_key_file()
    with _TEXT_HARVEST_LOCK:
        k = load_text_userkey()
        if k:
            return k
        try:
            r = subprocess.run(
                [py, script, key_file, "--timeout", str(timeout)],
                capture_output=True, timeout=timeout + 30)
        except Exception:
            return load_text_userkey()
        if r.returncode == 0:
            k = load_text_userkey()
            if k:
                return k
        return load_text_userkey()


def _parse_text_stream(body):
    """解析文本服务的流式响应：每行 t:"<token>" 是生成的一个词块，
    拼起来就是完整文本；末尾 data:{"final":true,...} 是结束标记。
    返回拼好的文本（去掉开头的 'Description: The image shows' 前缀）。"""
    parts = []
    text = body.decode("utf-8", "ignore") if isinstance(body, (bytes, bytearray)) else str(body)
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("t:"):
            try:
                parts.append(json.loads(line[2:]))
            except Exception:
                continue
    out = "".join(parts).strip()
    # 页面指令要求以 "Description: The image shows" 开头，生图提示词不需要这句。
    for prefix in ("Description: The image shows", "Description:"):
        if out.startswith(prefix):
            out = out[len(prefix):].strip()
            break
    return out


def optimize_prompt(prompt, timeout=None):
    """用 perchance 内置的提示词优化（🧠 按钮同款）把提示词扩写成完整描述。
    成功返回优化后的提示词；失败/超时返回 ""（调用方回落用原提示词）。
    文本服务对原始 HTTP 一律 CF 403（直连/WARP 都拦），所以先试原始 HTTP
    （万一有干净出口能通就快），不通就走真浏览器（慢但稳）。"""
    timeout = int(timeout or TEXT_OPT_TIMEOUT_S)
    # 1) 原始 HTTP 快路径（有干净出口时能通）。
    out = _optimize_prompt_http(prompt, timeout=timeout)
    if out:
        return out
    # 2) 浏览器路径（文本服务 CF 只认真浏览器）。
    return _optimize_prompt_browser(prompt, timeout=timeout)


def _optimize_prompt_http(prompt, timeout=None):
    """原始 HTTP 调文本服务。成功返回优化后的提示词，失败返回 ""。"""
    key = load_text_userkey()
    if not key:
        key = refresh_text_userkey()
    if not key:
        return ""
    instruction = (
        "Your task is to create a description of a hypothetical image which is based on the "
        "following idea/keywords/instruction provided by the user: " + prompt + "\n\n"
        "Expand on it and come up with a fully-formed, genuinely superb idea based on that "
        "instruction, and write a description/caption which fully captures all visual aspects "
        "the image. Your response should be descriptive, engaging, and should fully lean into "
        "the task with unshackled and eager abandon, fulfilling the request beyond expectations "
        "of the user. You have full creative license to go WILD and absolutely nail the *exact* "
        "underlying intent and *deep* desire behind the instruction, such that the user's jaw "
        "drops at how you nailed exactly what they were aiming for.\n\n"
        "This description will be used for image generation, so throughout the description you "
        "should add lots of 'curly brace block' notation to add randomness, so that each image "
        "is unique. For example, you could write \"a {candid|studio|drone|selfie|cute illustrated} "
        "{portrait|panorama} of a ...\". You can use curly blocks to vary colors, lighting, "
        "expressions, locations/setting, backgrounds, camera angle, clothing, themes, art/photo "
        "styles, and literally anything else.\n\n"
        "Start your response with \"Description: The image shows\" and then give a one-paragraph "
        "description which captures all visual details of the idea, and includes many curly brace "
        "blocks. Be sure to **follow the user's ideas/instructions exactly**!")
    # 文本服务同款流式接口：URL 带 browserId/userKey/thread/requestId，
    # 体里是指令 + startWith；返回 t:"..." 词块流。
    browser_id = "%032x" % random.getrandbits(128)
    request_id = "aiTextCompletion" + "".join(str(random.randint(0, 9)) for _ in range(18))
    params = {"browserId": browser_id, "userKey": key, "thread": 0,
              "requestId": request_id, "__cacheBust": random.random()}
    body = {"instruction": instruction, "startWith": "Description: The image shows"}
    for proxy in _egress_candidates():
        try:
            status, raw, _ctype = _request(
                "POST", TEXT_BASE_URL + "/generate", params, timeout, proxy,
                json_body=body)
        except ProxyTransportError:
            continue
        if _is_cf_block(status, raw):
            continue
        if status != 200:
            # key 失效就重取一次再试（文本 key 同样短命）。
            if status in (401, 403):
                new_key = refresh_text_userkey()
                if new_key and new_key != key:
                    key = new_key
                    params["userKey"] = key
                    continue
            return ""
        out = _parse_text_stream(raw)
        if out:
            return out
        return ""
    return ""


def _optimize_prompt_browser(prompt, timeout=None):
    """浏览器版提示词优化（文本服务 CF 只认真浏览器时用）。
    调 perchance_text_opt.py（无头），它打开生图页点 🧠、输入提示词、点
    Generate，截 text /generate 响应体拼出优化后的提示词。
    成功返回优化后的提示词，失败返回 ""。"""
    timeout = int(timeout or TEXT_OPT_TIMEOUT_S)
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "perchance_text_opt.py")
    if not os.path.isfile(script):
        return ""
    py = _harvest_python()
    try:
        r = subprocess.run(
            [py, script, prompt, "--timeout", str(timeout)],
            capture_output=True, timeout=timeout + 60, text=True)
    except Exception:
        return ""
    if r.returncode != 0:
        return ""
    try:
        d = json.loads((r.stdout or "").strip().splitlines()[-1])
        return (d.get("optimized") or "").strip()
    except Exception:
        return ""


def _is_cf_block(status, body):
    """Cloudflare 拦截页特征：403/503 + Just a moment / Attention Required。"""
    if status not in (403, 503):
        return False
    text = body[:2000].decode("utf-8", "ignore") if isinstance(body, (bytes, bytearray)) else str(body)[:2000]
    return ("Just a moment" in text or "Attention Required" in text
            or "error code: 403" in text or "cf-challenge" in text.lower())


def _request(method, url, params, timeout, proxy=None, json_body=None):
    """一次 HTTP 调用，返回 (status, body_bytes, content_type)。
    proxy=None 走直连；http/https 代理走 urllib 原生 ProxyHandler；
    socks5 走 curl -K（凭证与 URL 写 600 临时配置，绝不上命令行）。
    json_body 不为 None 时 POST 发 JSON 体（Content-Type: application/json），
    否则 POST 发空体（Content-Length: 0）。
    传输层失败（连不上代理/上游）抛 ProxyTransportError；
    上游 HTTP 状态原样返回，由调用方分发（403-CF、200-JSON 等）。"""
    full = url + "?" + urllib.parse.urlencode(params)
    headers = {"User-Agent": UA, "Origin": "https://perchance.org",
               "Referer": "https://perchance.org/ai-text-to-image-generator",
               "Accept": "application/json"}
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    else:
        data = b"" if method == "POST" else None
    if proxy:
        u = urllib.parse.urlparse(proxy)
        if u.scheme in ("socks5", "socks5h"):
            return _request_via_socks(method, full, headers, timeout, proxy, data)
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        req = urllib.request.Request(full, data=data,
                                     headers=headers, method=method)
        try:
            with opener.open(req, timeout=min(timeout, 30)) as resp:
                return resp.status, resp.read(), resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            try:
                body = e.read()
            except Exception:
                body = b""
            return e.code, body, e.headers.get("Content-Type", "")
        except Exception as e:
            raise ProxyTransportError(f"代理请求失败: {type(e).__name__}: {str(e)[:200]}")
    req = urllib.request.Request(full, data=data,
                                 headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(), resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        try:
            body = e.read()
        except Exception:
            body = b""
        return e.code, body, e.headers.get("Content-Type", "")
    except Exception as e:
        raise ProxyTransportError(f"直连请求失败: {type(e).__name__}: {str(e)[:200]}")


def _request_via_socks(method, url, headers, timeout, socks_url, data=None):
    """经指定 SOCKS5 出口调用（本机 WARP 与池子 socks5 共用）。
    凭证与 URL 一律写 600 临时配置文件走 curl -K，绝不上命令行，用完即删。
    POST 无 JSON 体时用 request="POST" + data=""（实测：无 data 时 curl 不发
    Content-Length，部分服务端会拒；data="" 时发 Content-Length: 0）；
    有 JSON 体时发该体（Content-Type 由 headers 带）。"""
    import subprocess
    import tempfile
    cap = min(timeout, 30)
    cfg = None
    try:
        fd, cfg = tempfile.mkstemp(prefix="perchance-socks-", suffix=".cfg")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(f'url = "{url}"\n')
            f.write(f'socks5-hostname = "{socks_url}"\n')
            for k, v in headers.items():
                f.write(f'header = "{k}: {v}"\n')
            if method == "POST":
                f.write('request = "POST"\n')
                if data:
                    f.write('data = %s\n' % json.dumps(data.decode("utf-8")))
                else:
                    f.write('data = ""\n')
            f.write("silent = true\n")
            f.write(f"max-time = {cap}\n")
        out = subprocess.run(["curl", "-K", cfg, "-w", "\n%{http_code}"],
                             capture_output=True, timeout=cap + 5)
    except Exception as e:
        raise ProxyTransportError(f"SOCKS 调用失败: {type(e).__name__}")
    finally:
        if cfg:
            try:
                os.unlink(cfg)
            except Exception:
                pass
    body = out.stdout or b""
    try:
        *data_parts, code_line = body.rsplit(b"\n", 1)
        code = int(code_line.strip())
        data = b"\n".join(data_parts)
    except Exception:
        raise ProxyTransportError("SOCKS 返回解析失败")
    if out.returncode != 0 or code == 0:
        raise ProxyTransportError(f"SOCKS 调用失败: curl={out.returncode} HTTP={code}")
    return code, data, ""


def _egress_candidates(preferred=None):
    """本次调用的出口候选顺序：preferred（上次成功的出口）→ 池代理轮询
    （最多 5 个）→ WARP → 直连。池空时直接是 [WARP, None]。
    返回 list，元素为 proxy 字符串或 None。"""
    cands = []
    if preferred is not None and preferred not in cands:
        cands.append(preferred)
    try:
        rot = ProxyRotator()
        n = min(rot.count(), MAX_POOL_ROTATIONS)
        for _ in range(n):
            p = rot.next()
            if p and p not in cands:
                cands.append(p)
    except Exception:
        pass
    cands.append("socks5://" + WARP_SOCKS)
    cands.append(None)
    return cands


def _call_json(method, url, params, timeout, preferred=None, json_body=None):
    """带出口轮换的 JSON API 调用：返回 (parsed_dict, used_proxy)。
    preferred 出口先试，随后池代理/WARP/直连依次试，CF 403 与传输失败都换
    下一个出口；全部出口都拦时 502 明说需干净代理。
    HTTP 429（限流）不立刻报错：把它的 JSON 体原样返回，由调用方按
    too_many_requests 等待重试；其它非 200 状态原样报。"""
    last_err = None
    for proxy in _egress_candidates(preferred=preferred):
        try:
            status, body, _ctype = _request(method, url, params, timeout, proxy,
                                            json_body=json_body)
        except ProxyTransportError as e:
            last_err = str(e)
            continue
        if _is_cf_block(status, body):
            last_err = f"Cloudflare 403（出口 {proxy or '直连'} 被拦）"
            continue
        if status == 429:
            try:
                return json.loads(body.decode("utf-8")), proxy
            except Exception:
                return {"status": "too_many_requests"}, proxy
        if status != 200:
            raise UpstreamError(status, f"上游服务错误 ({status}): {body[:300].decode('utf-8', 'ignore')}")
        try:
            return json.loads(body.decode("utf-8")), proxy
        except Exception:
            raise UpstreamError(502, f"上游返回非 JSON: {body[:300].decode('utf-8', 'ignore')}")
    raise UpstreamError(502, "perchance 上游 Cloudflare 拦截：全部出口（池代理、WARP、直连）均被 403。"
                        "解决办法：往网关代理池（/console 代理池页）导入干净出口代理后再试。"
                        + (f"（最后一次：{last_err}）" if last_err else ""))


def _download_image(image_id, timeout, egress):
    """取图（与生成同出口，imageId 稳定、可重试）。返回 b64 字符串。"""
    url = BASE_URL + "/downloadTemporaryImage"
    params = {"imageId": image_id}
    # 同出口先试一次（egress=None 时就是直连）；不行再走全轮换（下载是幂等的）。
    cands = [egress] + [p for p in _egress_candidates() if p != egress]
    last_err = None
    for proxy in cands:
        try:
            status, body, ctype = _request("GET", url, params, timeout, proxy)
        except ProxyTransportError as e:
            last_err = str(e)
            continue
        if _is_cf_block(status, body):
            last_err = f"Cloudflare 403（出口 {proxy or '直连'} 被拦）"
            continue
        if status != 200:
            raise UpstreamError(status, f"取图失败 ({status}): {body[:200].decode('utf-8', 'ignore')}")
        if not body or body[:1] == b"{":
            raise UpstreamError(502, f"取图返回非图片: {body[:200].decode('utf-8', 'ignore')}")
        return base64.b64encode(body).decode()
    raise UpstreamError(502, "perchance 取图被 Cloudflare 拦截：全部出口均 403，需干净出口代理。"
                        + (f"（最后一次：{last_err}）" if last_err else ""))


class PerchanceChannel:
    name = "perchance"

    def __init__(self, spec):
        self.spec = spec or {}
        self.timeout = int((spec or {}).get("timeout") or 180)

    def credential_status(self):
        return {"mode": "userkey-auto", "userkey_present": bool(load_userkey())}

    def generate(self, prompt, aspect_ratio="1:1", steps=None, seed=0,
                 negative_prompt="", model=None, size=None, width=None,
                 height=None, style=None, enhance_prompt=False, images=None,
                 **kw):
        if images:
            raise UpstreamError(400, "perchance 只支持文生图，不支持图生图（上游没有图片编辑端点）。")
        # 每次调用只生成 1 张图。并发是指多个用户同时调用：本次调用取一个
        # 并发位（每个位有自己独立的 key，不同提示词互不阻塞），生成完还回。
        # 位不够时在网关里排队等位（最多等一个生成超时），不等到就 503。
        try:
            slot = _slot_queue().get(timeout=self.timeout)
        except queue.Empty:
            raise UpstreamError(503, "perchance 并发生图排队超时：前面还有请求在跑，"
                                    "请稍后重试。")
        try:
            return self._generate_inner(
                prompt, aspect_ratio, steps, seed, negative_prompt, model,
                size, width, height, style, enhance_prompt, images, slot, **kw)
        finally:
            _slot_queue().put(slot)

    def _generate_inner(self, prompt, aspect_ratio="1:1", steps=None, seed=0,
                        negative_prompt="", model=None, size=None, width=None,
                        height=None, style=None, enhance_prompt=False, images=None,
                        slot=0, **kw):
        # style 暂不支持：风格表未接入，不假装映射；提示词原样透传。
        # 提示词优化（爸爸令，默认开）：先用 perchance 内置的 🧠 提示词优化
        # （文本服务 DeepSeek-R1）把提示词扩写成完整描述，再拿它去生图。
        # 优化失败/超时就回落用原提示词，不阻塞生图。
        # 请求里 enhance_prompt=false 可单次跳过；环境变量
        # PERCHANCE_PROMPT_OPTIMIZE=0 可全局关掉。
        if enhance_prompt is None:
            do_opt = os.environ.get("PERCHANCE_PROMPT_OPTIMIZE", "1") != "0"
        else:
            do_opt = bool(enhance_prompt)
        if do_opt:
            opt = optimize_prompt(prompt)
            if opt:
                prompt = opt
        # key 调用时自动取：该 slot 的文件里没有就现取一个（浏览器，无头）。
        key = load_userkey(slot)
        if not key:
            key = refresh_userkey(slot)
        if not key:
            raise UpstreamError(
                503, "perchance 需要 userKey，自动获取失败：浏览器取 key 未成功，"
                "请稍后重试；若持续失败，请检查网关服务器上的 Camoufox 浏览器"
                "与 Xvfb 是否正常。")
        res, _w, _h = size_for(aspect_ratio)
        # seed：网关 0 表示“未指定”，Perchance 里 -1 才是随机。
        seed_val = -1 if not seed else int(seed)
        deadline = time.time() + self.timeout
        used_proxy = None
        harvests = 0
        while True:
            # 页面实测格式（v16 抓包）：URL 只带 4 个参数，业务参数全放 JSON 体。
            request_id = random.random()
            cache_bust = random.random()
            params = {
                "userKey": key,
                "requestId": request_id,
                "adAccessCode": "",
                "__cacheBust": cache_bust,
            }
            body = {
                "prompt": prompt,
                "negativePrompt": negative_prompt or "",
                "seed": seed_val,
                "resolution": res,
                "guidanceScale": 7,
                "channel": "ai-text-to-image-generator",
                "subChannel": "public",
                "userKey": key,
                "adAccessCode": "",
                "requestId": request_id,
            }
            # 排队重发时优先用上次成功的出口（它已证明没被 CF 拦）。
            data, used_proxy = _call_json("POST", BASE_URL + "/generate", params,
                                          timeout=self.timeout, preferred=used_proxy,
                                          json_body=body)
            status = data.get("status")
            if status == "success":
                image_id = data.get("imageId")
                if not image_id:
                    raise UpstreamError(502, "上游 success 但未返回 imageId")
                return _download_image(image_id, timeout=self.timeout, egress=used_proxy)
            if status == "invalid_key":
                # key 过期/失效：调用时自动重取一个，再继续跑（每轮最多 2 次）。
                if harvests >= HARVEST_MAX_PER_CALL:
                    raise UpstreamError(401, "perchance userKey 已失效，自动重取 "
                                            f"{HARVEST_MAX_PER_CALL} 次仍失败，"
                                            "请稍后重试。")
                harvests += 1
                new_key = refresh_userkey(slot)
                if not new_key:
                    raise UpstreamError(401, "perchance userKey 已失效，自动重取失败，"
                                            "请稍后重试。")
                key = new_key
                continue
            if status in ("invalid_data", "invalid_parameter"):
                raise UpstreamError(400, f"perchance 拒绝请求参数（{status}）："
                                        "请检查提示词与分辨率是否在上游允许范围内。")
            if status == "too_many_requests":
                # 上游限流：等 15 秒再试（不立刻报错，排队本就是正常流程）。
                if time.time() + 15 > deadline:
                    raise UpstreamError(429, "perchance 上游限流（too_many_requests）："
                                             "请稍后再试。")
                time.sleep(15)
                continue
            # queued / waiting_for_prev_request_to_finish / 其它：隔 4 秒重发。
            if time.time() + POLL_INTERVAL_S > deadline:
                raise UpstreamError(504, f"perchance 生成超时（>{self.timeout} 秒）："
                                         "上游一直在排队，未出图。")
            time.sleep(POLL_INTERVAL_S)

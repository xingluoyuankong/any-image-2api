# -*- coding: utf-8 -*-
"""any-image-2api：借鉴 any-video2api 的多渠道生图反代网关（精简版）。

借鉴点（对照 any-video2api）：
  * 渠道描述符 + 适配器分离：config/channels/*.json + channels/*.py，
    新增渠道只加这两个文件，main.py 不用改（对应其 ADD_CHANNEL.md）。
  * 对外 OpenAI 兼容层：GET /v1/models、POST /v1/images/generations、
    POST /v1/chat/completions（对应其 src/api/openai_routes.py），
    channel 字段 / 模型名前缀 midgenai: 均可定渠道，缺省 midgenai。
  * 控制台：深色仪表盘壳层 + hash 路由 + 本地存 API Key 的原生 JS
    （对应其 static/index.html + style.css + app.js 的壳层语言）。
  * 两套凭据分工：控制台与程序调用共用同一把 API Key（简化点）——
    any-video 是控制台账号密码会话 + /v1 API Key 两套；这里第一版
    只有一把主 Key，首次启动随机生成写 data/api_key.txt（600），
    与其“首次启动生成、立即保存”的做法一致。

有意不照搬的点（生图是同步单次调用，不是视频异步任务）：
  * 不用 FastAPI/SQLite/任务队列 Worker：stdlib http.server 零依赖，
    一个进程即跑，同步生成直接回 b64_json；历史只记 data/jobs.jsonl。
  * 不照搬账号池/代理池/签到/保活：midgenai 原项目本身就是匿名
    单渠道，账号池在这里没有上游对象可管；渠道页只展示凭证状态。
  * 不部署到 Cloudflare Worker：按主人要求部署到服务器本地 systemd。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
DATA_DIR = os.path.join(ROOT, "data")
os.makedirs(DATA_DIR, exist_ok=True)
JOBS_FILE = os.path.join(DATA_DIR, "jobs.jsonl")
KEY_FILE = os.path.join(DATA_DIR, "api_key.txt")
PANEL_AUTH_FILE = os.path.join(DATA_DIR, "panel_auth.json")
PROXY_FILE = os.path.join(DATA_DIR, "proxies.txt")


def load_proxies():
    """代理池文件：一行一个代理 URL；返回原始行列表（不解析、不外泄到日志）。"""
    try:
        with open(PROXY_FILE, encoding="utf-8") as f:
            return [ln.strip() for ln in f if ln.strip() and not ln.strip().startswith("#")]
    except Exception:
        return []


def masked_proxies():
    """前端用：只露 scheme/host/port 与是否有凭证，绝不露代理用户名密码。"""
    out = []
    for i, raw in enumerate(load_proxies()):
        try:
            u = urlparse(raw)
            out.append({"index": i, "scheme": u.scheme or "", "host": u.hostname or "",
                        "port": u.port, "has_auth": bool(u.username)})
        except Exception:
            out.append({"index": i, "scheme": "", "host": "", "port": None, "has_auth": False})
    return out


_PROXY_LOCK = threading.Lock()


def valid_proxy(raw):
    """池子条目校验：协议 + 主机 + 端口缺一不可，且不能含空白/引号
    （含空白/引号的条目既连不上，curl 配置里还会断句）。"""
    try:
        u = urlparse(raw)
        if u.scheme not in ("http", "https", "socks5", "socks5h"):
            return False
        if not u.hostname or not u.port:
            return False
        if any(c in raw for c in " \t\r\n\"'"):
            return False
        return True
    except Exception:
        return False


def _mask_proxy_line(raw):
    """跳过行的回显：只露 scheme/host/port（凭证打码），解析失败的行也先
    把://...@ 打码再截断，绝不把原始行（含可能凭证）原样返回。"""
    try:
        u = urlparse(raw)
        if u.hostname:
            auth = "（带凭证）" if u.username else ""
            return f"{u.scheme}://{u.hostname}:{u.port or ''}{auth}"
    except Exception:
        pass
    return re.sub(r"://[^@\s]+@", "://***@", raw)[:80]


def solver_configured():
    """求解器是否配置：只回 bool，不回密钥值。"""
    try:
        from channels.solver import solver_config
        _url, key = solver_config()
        return bool(key)
    except Exception:
        return False


def load_panel_auth():
    """面板账号：data/panel_auth.json，{username, password_hash=sha256(password)}。
    文件不存在 = 面板账号未配置，登录接口回 503，不自动生成、不放行空账号。
    密码只存哈希，不存明文；登录成功才由服务端把 API Key 交给已登录的前端，
    前端存 localStorage 并填入密钥框，用户自己在浏览器里复制，不走聊天。"""
    try:
        with open(PANEL_AUTH_FILE, encoding="utf-8") as f:
            d = json.load(f)
        if d.get("username") and d.get("password_hash"):
            return d
    except Exception:
        pass
    return None


def panel_login_ok(username, password):
    auth = load_panel_auth()
    if not auth:
        return False
    if username != auth["username"]:
        return False
    h = hashlib.sha256((password or "").encode("utf-8")).hexdigest()
    return secrets.compare_digest(h, auth["password_hash"])


def load_key():
    env = os.environ.get("ANY_IMAGE_API_KEY", "").strip()
    if env:
        return env
    if os.path.exists(KEY_FILE):
        with open(KEY_FILE, encoding="utf-8") as f:
            key = f.read().strip()
        if key:
            return key
    key = "a2i_" + secrets.token_urlsafe(24)
    with open(KEY_FILE, "w", encoding="utf-8") as f:
        f.write(key + "\n")
    os.chmod(KEY_FILE, 0o600)
    print(f"[any-image-2api] 已生成初始 API Key: {key}（已写 {KEY_FILE}，600）", flush=True)
    return key


API_KEY = load_key()


def load_channels():
    channels = {}
    ch_dir = os.path.join(ROOT, "config", "channels")
    for name in sorted(os.listdir(ch_dir)) if os.path.isdir(ch_dir) else []:
        if not name.endswith(".json"):
            continue
        ch_name = name[:-5]
        try:
            with open(os.path.join(ch_dir, name), encoding="utf-8") as f:
                spec = json.load(f)
        except Exception as e:
            print(f"[any-image-2api] 渠道描述符 {name} 读取失败: {e}", flush=True)
            continue
        # 可选：spec 里声明 requires_env 时，缺任一环境变量就跳过该渠道。
        # 用途：需要私有凭证的渠道（如 Cloudflare Workers AI）在没配凭证时不进
        # /v1/models，避免列出必然 400 的模型；配好凭证重启即自动生效。
        required = spec.get("requires_env") or []
        missing = [k for k in required if not (os.environ.get(k) or "").strip()]
        if missing:
            print(f"[any-image-2api] 渠道 {ch_name} 未启用（缺环境变量: {', '.join(missing)}）", flush=True)
            continue
        adapter_ref = spec.get("adapter") or f"channels.{ch_name}:{ch_name.title()}Channel"
        try:
            mod_name, cls_name = adapter_ref.split(":", 1)
            mod = __import__(mod_name, fromlist=[cls_name])
            cls = getattr(mod, cls_name)
            channels[ch_name] = {"spec": spec, "channel": cls(spec)}
        except Exception as e:
            print(f"[any-image-2api] 渠道 {ch_name} 适配器加载失败: {e}", flush=True)
    return channels


CHANNELS = load_channels()
DEFAULT_CHANNEL = "midgenai" if "midgenai" in CHANNELS else (next(iter(CHANNELS), ""))

# 渠道展示顺序（模型列表、渠道页、工作台下拉共用）：可用且快的在前。
CHANNEL_ORDER = ["midgenai", "pollinations", "imagefree", "freeforai", "horde", "cloudflare"]


def ordered_channels():
    ordered = [n for n in CHANNEL_ORDER if n in CHANNELS]
    ordered += sorted(n for n in CHANNELS if n not in CHANNEL_ORDER)
    return ordered


# 渠道状态（静态评估，2026-10-30 实测结论，不是实时探活——不烧上游配额，
# 也不假装健康检查）：
#   available  可用 / limited  可用但有限制（限流/排队/偶发失败）
#   partial    部分可用（文生图可用，图生图受限）/ unavailable  已确认不可用
CHANNEL_STATUS = {
    "midgenai": ("available", "文生图可用；上游 2026-11-26 起只支持 flux2_klein / flux2_klein_cf / flux1_schnell，sdxl_base 与 sdxl_lightning 已删（上游 400 Unsupported model）；不给 model 时默认 flux2_klein"),
    "pollinations": ("limited", "flux 匿名 2026-10-31 晚起大多 401（重试 25 次 0 转成功，属常态拒绝）、偶尔通，换 WARP 出口仍 401、与 IP 无关；sana 走 legacy 正常；匿名另有 45 秒/IP 限流，402 先试本机 WARP 出口（免等）、不通再按 Retry after 自动等；无 key 时不能传 seed，klein 暂未列出"),
    "imagefree": ("partial", "文生图可用；图生图：求解器出 token 已通（85.7 秒，2026-12-01 实测），但 /ai-photo-editor 路径从 AWS 出口被 Cloudflare 502，编辑器调用已改走代理池轮换（池空时仍直连，仍 502），需干净代理才能真跑通"),
    "freeforai": ("available", "文生图可用，约 20 秒"),
    "horde": ("limited", "AI Horde 匿名分布式：无需注册/无需 key，但匿名 kudos 低、队列可达数百位，实测排队约 2 分钟出图；status 返回 R2 WebP URL 由适配器下载。timeout 300s"),
    "cloudflare": ("available", "Workers AI 每日 10,000 Neurons 免费额度（00:00 UTC 重置），flux-1-schnell 4步512²≈43 neurons≈230 张/天；需 CLOUDFLARE_ACCOUNT_ID + CLOUDFLARE_API_TOKEN，未配凭证时该渠道不加载"),
    "perchance": ("limited", "Cloudflare 403：AWS 直连/WARP/沙箱出口全被拦（2026-12-01 实测），须池子里有干净代理才能生成；userKey 缺失时 503 明说；池空时调用会快速 502 报错，不会空等"),
}


def channel_status(name):
    return CHANNEL_STATUS.get(name, ("available", ""))


class UpstreamError(Exception):
    """网关层通用上游错误（供快速失败等网关逻辑自用，适配器各有自己的同名类）。"""
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


# auto 兜底候选：按速度排，每渠道一个最稳模型，不含不可用渠道。
# 只有 model 显式传 "auto" 时才走这条，不动任何已有调用的默认行为。
# 速度实测：pollinations/flux 约 0.7 秒、lightning 约 5-9 秒，其余 13 秒以上，
# 所以最快的放第一——auto 典型耗时从 7 秒降到 1 秒内，失败时立刻落到下一个。
AUTO_CANDIDATES = [
    ("pollinations", "pollinations/flux"),
    ("midgenai", "midgenai/flux2_klein"),
    ("imagefree", "imagefree/z-image-turbo"),
    ("freeforai", "freeforai/flux-dev"),
]
AUTO_BUDGET_S = 85  # 公网 CF 隧道约 100 秒上限，留 15 秒余量


def recent_stats():
    """近期真实流量统计：只读 data/jobs.jsonl 尾部 500 条现算，不探活、
    不烧上游配额。返回 {渠道: {attempts, success, last_status, last_at}}。"""
    stats = {}
    if not os.path.exists(JOBS_FILE):
        return stats
    try:
        with open(JOBS_FILE, encoding="utf-8") as f:
            lines = f.readlines()[-500:]
    except Exception:
        return stats
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            j = json.loads(line)
        except Exception:
            continue
        ch = j.get("channel")
        if not ch or ch == "auto":
            continue
        s = stats.setdefault(ch, {"attempts": 0, "success": 0, "last_status": "", "last_at": 0})
        s["attempts"] += 1
        if j.get("status") == "success":
            s["success"] += 1
        if int(j.get("created") or 0) >= s["last_at"]:
            s["last_at"] = int(j.get("created") or 0)
            s["last_status"] = j.get("status") or ""
    return stats


def channel_from(model, explicit):
    # 显式 channel 参数：原样返回，未加载的由调用方 400（以前是静默落回默认渠道，
    # 删渠道后这会漏网：调已删 horde 会悄悄出成 midgenai，必须明着报错）。
    if explicit and explicit.strip():
        exp = explicit.strip()
        if exp.lower() in CHANNELS:
            return exp.lower()
        return exp
    # imagefree 单一模型：裸名 imagefree 也走 imagefree 渠道，不落回默认 midgenai
    if model and model.strip().lower() in ("imagefree", "imagefree:imagefree"):
        return "imagefree"
    # perchance 单一模型：裸名 perchance 同理
    if model and model.strip().lower() in ("perchance", "perchance:perchance"):
        return "perchance"
    if model and ":" in model:
        head = model.split(":", 1)[0].strip()
        if head.lower() in CHANNELS:
            return head.lower()
        return head
    # 听风站风格：imagefree/default、midgenai/flux2_klein（斜杠前缀）
    if model and "/" in model:
        head = model.split("/", 1)[0].strip()
        if head.lower() in CHANNELS:
            return head.lower()
        return head
    return DEFAULT_CHANNEL


_JOB_LOCK = threading.Lock()


def append_job(rec):
    # 并发：多线程同时追加写同一文件会交错坏行，读时虽会跳过坏行但丢记录；
    # 一把锁串行化追加，写操作本身极短，不影响生成耗时。
    try:
        with _JOB_LOCK:
            with open(JOBS_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


# 图片保留期（主人 2026-11-01 定：1 天）：media 文件 + 对应历史记录到期自动清理。
# 机制：网关内 daemon 线程每小时扫一次，启动时先扫一次；不另加 cron，重启自动恢复。
# 规则（只删到期的，不碰新鲜的）：删 mtime 超保留期的 media 文件；jobs.jsonl 只删
# “已超保留期且图已不在”的记录（新鲜失败记录保留、图还在的记录不动）；async_map
# 只清超期条目（进行中任务天然新鲜，不受影响）。保留期走环境变量，默认 86400 秒。
def _env_int(name, default):
    try:
        return int(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default


MEDIA_TTL_S = _env_int("ANY_IMAGE_MEDIA_TTL_S", 86400)
MEDIA_CLEANUP_INTERVAL_S = _env_int("ANY_IMAGE_MEDIA_CLEANUP_INTERVAL_S", 3600)
_MEDIA_EXTS = (".png", ".jpg", ".webp", ".gif")


def _media_path_for(job_id, media_dir):
    for ext in _MEDIA_EXTS:
        p = os.path.join(media_dir, job_id + ext)
        if os.path.exists(p):
            return p
    return None


def _cleanup_expired_media(data_dir=None, ttl_s=None, now=None):
    """删过期图片 + 对应历史，返回 (删图数, 清历史数, 清 async 数)。"""
    data_dir = data_dir or DATA_DIR
    ttl_s = MEDIA_TTL_S if ttl_s is None else ttl_s
    now = time.time() if now is None else now
    cutoff = now - ttl_s
    media_dir = os.path.join(data_dir, "media")
    deleted_imgs = 0
    try:
        for fn in os.listdir(media_dir):
            p = os.path.join(media_dir, fn)
            try:
                if os.path.isfile(p) and os.path.getmtime(p) < cutoff:
                    os.unlink(p)
                    deleted_imgs += 1
            except OSError:
                pass
    except OSError:
        pass
    pruned_jobs = 0
    jobs_file = os.path.join(data_dir, "jobs.jsonl")
    try:
        with _JOB_LOCK:
            try:
                with open(jobs_file, encoding="utf-8") as f:
                    lines = f.readlines()
            except OSError:
                lines = []
            kept = []
            for ln in lines:
                try:
                    rec = json.loads(ln)
                except Exception:
                    kept.append(ln)
                    continue
                jid = rec.get("id")
                created = rec.get("created", 0) or 0
                if jid and created < cutoff and _media_path_for(jid, media_dir) is None:
                    pruned_jobs += 1
                    continue
                kept.append(ln)
            if pruned_jobs:
                tmp = jobs_file + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    f.writelines(kept)
                os.replace(tmp, jobs_file)
    except OSError:
        pass
    pruned_async = 0
    async_file = os.path.join(data_dir, "async_map.json")
    try:
        with _ASYNC_LOCK:
            try:
                with open(async_file, encoding="utf-8") as f:
                    m = json.load(f)
                if not isinstance(m, dict):
                    m = {}
            except Exception:
                m = {}
            for aid in list(m.keys()):
                ent = m.get(aid) or {}
                if (ent.get("created", 0) or 0) < cutoff and ent.get("status") != "processing":
                    del m[aid]
                    pruned_async += 1
            if pruned_async:
                tmp = async_file + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(m, f, ensure_ascii=False)
                os.replace(tmp, async_file)
    except OSError:
        pass
    return deleted_imgs, pruned_jobs, pruned_async


def _media_cleanup_loop():
    while True:
        try:
            d, j, a = _cleanup_expired_media()
            print(f"[any-image-2api] media-cleanup: 删图 {d} 张，清历史 {j} 条，清 async {a} 条", flush=True)
        except Exception as e:
            print(f"[any-image-2api] media-cleanup error: {e}", flush=True)
        time.sleep(MEDIA_CLEANUP_INTERVAL_S)


# async 任务映射：aid -> {status, channel, model, prompt, created, ...}，
# 完成时补 job_id/duration_s/aspect_ratio/mime/宽高，或失败 error。
# 落盘在 data/async_map.json 而不是只放内存：网关重启后轮询仍能找到已完成
# 任务的 job_id，再由 media 文件取图；只保留最近 200 条。
ASYNC_MAP_FILE = os.path.join(DATA_DIR, "async_map.json")
_ASYNC_LOCK = threading.Lock()
_ASYNC_MAX = 200
_ASYNC_CONC = 32  # 处理中的 async 上限，与同步生成门 32 路同口径


def _async_map_load():
    try:
        with open(ASYNC_MAP_FILE, encoding="utf-8") as f:
            m = json.load(f)
        return m if isinstance(m, dict) else {}
    except Exception:
        return {}


def _async_map_get(aid):
    try:
        with _ASYNC_LOCK:
            return dict(_async_map_load().get(aid) or {})
    except Exception:
        return {}


def _async_map_update(aid, **fields):
    # 读写改全程持锁，调用方不用再操心并发；IO 失败静默，不让映射写坏拖垮生成线程。
    try:
        with _ASYNC_LOCK:
            m = _async_map_load()
            ent = dict(m.get(aid) or {})
            ent.update(fields)
            m[aid] = ent
            if len(m) > _ASYNC_MAX:
                for k in sorted(m, key=lambda k: m[k].get("created", 0))[:len(m) - _ASYNC_MAX]:
                    m.pop(k, None)
            tmp = ASYNC_MAP_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(m, f, ensure_ascii=False)
            os.replace(tmp, ASYNC_MAP_FILE)
    except Exception:
        pass


def _async_run(aid, ch_name, model, prompt, body):
    # 异步 worker：与同步直调同一条 do_generate 路径（成功已由 do_generate 记历史
    # 并落盘 media），失败补一条失败历史；finally 兜底，任何未预期路径导致状态
    # 仍 processing 都标记失败，避免轮询永远卡住。
    try:
        job_id, b64, dt, ar, mime, _last = do_generate(ch_name, model, prompt, body)
        _async_map_update(aid, status="done", job_id=job_id, duration_s=dt,
                          aspect_ratio=ar, mime=mime,
                          upstream_model=_last.get("upstream_model"),
                          width=_last.get("width"), height=_last.get("height"),
                          applied_style=_last.get("applied_style"),
                          steps_applied=_last.get("steps"))
    except Exception as e:
        try:
            append_job({"id": "img-" + uuid.uuid4().hex[:16], "channel": ch_name,
                        "model": model or "", "prompt": prompt,
                        "status": "failed", "error": str(e)[:300], "created": int(time.time())})
        except Exception:
            pass
        _async_map_update(aid, status="failed", error=str(e)[:500])
    finally:
        try:
            ent = _async_map_get(aid)
            if ent and ent.get("status") == "processing":
                _async_map_update(aid, status="failed", error="内部错误：异步任务未正常结束")
        except Exception:
            pass


def read_job_by_id(jid):
    if os.path.exists(JOBS_FILE):
        try:
            with open(JOBS_FILE, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        j = json.loads(line)
                    except Exception:
                        continue
                    if j.get("id") == jid:
                        return j
        except Exception:
            pass
    return None


def read_jobs(limit=100):
    jobs = []
    if os.path.exists(JOBS_FILE):
        try:
            with open(JOBS_FILE, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            jobs.append(json.loads(line))
                        except Exception:
                            pass
        except Exception:
            pass
    return jobs[-limit:][::-1]


def models_list(channel_filter=None):
    out = []
    names = [channel_filter] if channel_filter in CHANNELS else ordered_channels()
    for name in names:
        spec = CHANNELS[name]["spec"]
        for alias, mid in (spec.get("models") or {}).items():
            # mid 是 dict 时带描述（真实模型 / 风格预设 / 旧标签三类分清），str 时是旧格式兼容
            desc = mid.get("description", "") if isinstance(mid, dict) else ""
            kind = mid.get("kind", "model") if isinstance(mid, dict) else "model"
            upstream = mid.get("upstream_id", alias) if isinstance(mid, dict) else mid
            # 同一渠道同一模型只列一次，统一 channel/model 形式。
            # 旧冒号形（midgenai:flux2_klein、imagefree:z-image-turbo）与裸名（flux2_klein、
            # imagefree）调用时仍由 channel_from + 各适配器 normalize 兼容，不再进列表，
            # 列表里不再出现同一个 upstream_id 两次。
            if "/" in alias:
                cid = alias
            elif alias == name:
                cid = alias
            else:
                cid = f"{name}/{alias}"
            status, status_note = channel_status(name)
            out.append({"id": cid, "object": "model",
                        "channel": name, "owned_by": name, "upstream_id": upstream,
                        "kind": kind, "description": desc,
                        "status": status, "status_note": status_note})
    # 去重保序（按 upstream_id 去重，防止配置里同模型写了两条 alias）
    seen, dedup = set(), []
    for m in out:
        key = (m["channel"], m["upstream_id"])
        if key not in seen:
            seen.add(key)
            dedup.append(m)
    return dedup


def parse_ar(body):
    # 优先级：显式 aspect_ratio > size 映射（与原 Worker 一致）
    from channels.midgenai import aspect_ratio_for
    return aspect_ratio_for(size=body.get("size"), aspect_ratio=body.get("aspect_ratio"))


def parse_model_style(model, body):
    """模型串里拆出风格：midgenai:style-movie、裸 movie、model=auto 等。
    显式 body.style 优先于模型串里的风格；都不给就是 auto（不拼风格后缀）。"""
    style = body.get("style")
    m = (model or "").strip()
    # 渠道前缀剥掉
    if ":" in m:
        m = m.split(":", 1)[1].strip()
    if not style:
        if m.startswith("style-"):
            style = m[len("style-"):]
        elif m.lower() in ("movie", "cartoon", "space", "horror", "nature"):
            style = m.lower()
        elif m.lower() == "auto":
            style = "auto"
    return style


def _decode_images(body):
    """图生图输入：body.images=[b64/dataURI...]、body.image=单个、body.reference_images 同理；
    返回 [bytes,...] 或 None。解码失败的条目直接跳过，不假装它能用。"""
    raw_list = []
    if isinstance(body.get("images"), list):
        raw_list = body.get("images")
    elif body.get("image"):
        raw_list = [body.get("image")]
    elif isinstance(body.get("reference_images"), list):
        raw_list = body.get("reference_images")
    out = []
    for item in raw_list:
        try:
            s = str(item)
            if s.startswith("data:") and "," in s:
                s = s.split(",", 1)[1]
            out.append(base64.b64decode(s))
        except Exception:
            continue
    return out or None


def do_generate(channel_name, model, prompt, body):
    """并发门：所有生成（直调与 auto 的每次尝试）都先拿位子，32 路满且
    等 30 秒拿不到就 503 明说，不让突发把上游与线程一起拖垮。
    注意 auto 的尝试是顺序的，同一 auto 调用同一时刻最多占 1 个位子。"""
    if not GENERATION_SEM.acquire(timeout=GENERATION_WAIT_S):
        raise UpstreamError(503, f"网关并发已满（32 路生成同时进行），请稍后重试。")
    _imagefree_held = False
    try:
        if channel_name == "imagefree":
            if not IMAGEFREE_SEM.acquire(timeout=IMAGEFREE_WAIT_S):
                raise UpstreamError(503, "imagefree 免费任务排队已满（单路串行，单张约 110 秒），请稍后重试。")
            _imagefree_held = True
        return _do_generate_inner(channel_name, model, prompt, body)
    finally:
        if _imagefree_held:
            IMAGEFREE_SEM.release()
        GENERATION_SEM.release()


def _do_generate_inner(channel_name, model, prompt, body):
    from channels.midgenai import aspect_ratio_for, REAL_MODELS, normalize_model
    ch = CHANNELS[channel_name]["channel"]
    # 稳定性：已确认不可用的渠道不再白白占 90 秒超时 + 求解器并发槽位，
    # 直接 503 明说，调用方立刻换可用渠道。显式 allow_unavailable=true 可强制实测一次。
    status, status_note = channel_status(channel_name)
    if status == "unavailable" and not body.get("allow_unavailable"):
        raise UpstreamError(503, f"渠道 {channel_name} 当前不可用：{status_note}。请换可用渠道（/v1/models 里 status 不是 unavailable 的），或传 allow_unavailable=true 强制实测一次。")
    # imagefree 直接用比例串（上游只认 1:1/16:9/3:4 等），不走 midgenai 的宽高映射
    if channel_name == "imagefree":
        ar = body.get("aspect_ratio") or "1:1"
    else:
        ar = aspect_ratio_for(size=body.get("size"), aspect_ratio=body.get("aspect_ratio"))
    steps = body.get("steps")
    if steps is None:
        steps = body.get("extra", {}).get("steps") if isinstance(body.get("extra"), dict) else None
    # steps=None 时由适配器按模型 maxSteps 定（不再假装默认 100）
    if steps is not None:
        try:
            steps = int(steps)
        except Exception:
            steps = None
    seed = body.get("seed", 0)
    try:
        seed = int(seed)
    except Exception:
        seed = 0
    style = parse_model_style(model, body)
    images = _decode_images(body)
    if channel_name == "imagefree":
        # 文生图与图生图不是同一模型：文生图 Z-Image-Turbo，图生图 FireRed-Image-Edit
        #（站方 Terms 第 1 条原文 "uses z-image-turbo and FireRed-Image-Edit"），
        # 历史记录里不能把图生图也记成 Turbo。风格只记在 applied_style 里，不再是模型名
        from channels.imagefree import normalize_preset
        _preset = normalize_preset(model, style)
        upstream_model = "firered-image-edit" if images else "z-image-turbo"
        width, height, steps_applied, applied_style = None, None, steps, _preset
    elif channel_name == "freeforai":
        # 前端只有三档尺寸，宽高按实际档位记，不假装
        from channels.freeforai import size_for as _ff_size
        _sp, width, height = _ff_size(ar)
        upstream_model = "flux-dev"
        width, height, steps_applied, applied_style = width, height, steps, None
    elif channel_name == "pollinations":
        # 与适配器共用纯函数 actual_model：有 key 按请求模型走 gen，无 key 时
        # flux/klein 走 gen、其余走 legacy sana，历史记录里记实际出图模型，不冒充
        from channels.pollinations import actual_model as _poll_actual, load_api_key as _poll_key, resolve_size as _poll_size
        upstream_model = _poll_actual(model, bool(_poll_key()))
        (width, height) = _poll_size(size=body.get("size"), aspect_ratio=ar,
                                     width=body.get("width"), height=body.get("height"))
        width, height, steps_applied, applied_style = width, height, steps, None
    elif channel_name == "horde":
        # AI Horde 匿名分布式：宽高由适配器按 aspect_ratio/size 钳到 64 倍数（<=512），
        # 这里只如实记录调用方请求的模型别名与步数，不套 midgenai 的 REAL_MODELS。
        from channels.horde import _size_for as _horde_size
        width, height = _horde_size(ar, body.get("width"), body.get("height"), body.get("size"))
        alias = (model or "stable_diffusion").strip().lower()
        upstream_model = alias.split("/", 1)[1] if "/" in alias else alias
        steps_applied, applied_style = steps, None
    elif channel_name == "cloudflare":
        # Workers AI：模型别名由适配器 MODEL_MAP 映射成 @cf/... 全名，宽高如实记录请求值
        #（上游按 tile/step 计费，不套 midgenai 的 REAL_MODELS 尺寸表）。
        from channels.cloudflare import MODEL_MAP as _cf_models
        alias = (model or "flux-1-schnell").strip().lower()
        alias = alias.split("/", 1)[1] if "/" in alias else alias
        upstream_model = _cf_models.get(alias, alias)
        width = body.get("width") or 512
        height = body.get("height") or 512
        steps_applied, applied_style = steps, None
    elif channel_name == "perchance":
        # 单一模型 perchance/image；宽高按上游 resolution 三档记
        from channels.perchance import size_for as _pc_size
        _sp, width, height = _pc_size(ar)
        upstream_model = "perchance-image"
        width, height, steps_applied, applied_style = width, height, steps, None
    else:
        # 并发安全：调用参数在这里用纯函数算出来，不读适配器上的共享 last_call
        #（上一版用 last_call 在并行时会被另一线程覆盖，lightning 会被记成 base）
        from channels.midgenai import REAL_MODELS, resolve_size, STYLE_PRESETS
        # 默认模型（2026-11-26 修订）：上游已下线 sdxl_base / sdxl_lightning
        #（400 Unsupported model），不给 model 时默认 flux2_klein；显式传已下线
        # 模型时 normalize 原样返回，下面的 REAL_MODELS 成员检查会报 400 明说。
        upstream_model = "flux2_klein" if not (model or "").strip() else normalize_model(model)
        if upstream_model not in REAL_MODELS:
            raise UpstreamError(400, f"模型 {model} 已被上游下线（上游 400 Unsupported model），可用模型：flux2_klein、flux2_klein_cf、flux1_schnell")
        model = upstream_model
        _info = REAL_MODELS[upstream_model]
        (width, height), _lbl = resolve_size(size=body.get("size"), aspect_ratio=ar,
                                              width=body.get("width"), height=body.get("height"),
                                              model=upstream_model)
        steps_applied = _info["max_steps"] if steps is None else max(1, min(int(steps), _info["max_steps"]))
        applied_style = style.lower() if style and style.lower() in STYLE_PRESETS else None
    t0 = time.time()
    image_b64 = ch.generate(prompt, aspect_ratio=ar, steps=steps, seed=seed,
                            negative_prompt=body.get("negative_prompt", ""),
                            model=model, size=body.get("size"),
                            width=body.get("width"), height=body.get("height"),
                            style=style, enhance_prompt=body.get("enhance_prompt"),
                            images=images)
    dt = round(time.time() - t0, 2)
    last = {"upstream_model": upstream_model, "width": width, "height": height,
            "steps": steps_applied, "applied_style": applied_style}
    job_id = "img-" + uuid.uuid4().hex[:16]
    from channels.midgenai import mime_from_b64
    mime = mime_from_b64(image_b64)
    ext = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}.get(mime, ".png")
    media_dir = os.path.join(DATA_DIR, "media")
    os.makedirs(media_dir, exist_ok=True)
    # 单次解码落盘后立即 del raw：1.3MB 大块走 mmap，释放即还给系统；
    # 实测分块解码反而更差——48KB 小块进 pymalloc arena，跑完不还系统，
    #  plateau 反而涨。不要为了“分块”而分块。
    t_file = time.time()
    try:
        raw_img = base64.b64decode(image_b64)
        with open(os.path.join(media_dir, job_id + ext), "wb") as f:
            f.write(raw_img)
        del raw_img
    except Exception:
        pass
    file_s = round(time.time() - t_file, 3)
    print(f"[any-image-2api] {job_id} upstream={dt}s file={file_s}s mime={mime}", flush=True)
    rec = {"id": job_id, "channel": channel_name, "model": model or "",
           "upstream_model": upstream_model, "width": width, "height": height,
           "applied_style": last.get("applied_style"), "steps_applied": last.get("steps"),
           "prompt": prompt, "aspect_ratio": ar, "steps": steps,
           "negative_prompt_recorded": body.get("negative_prompt", ""),
           "status": "success", "duration_s": dt, "b64_bytes": len(image_b64),
           "mime": mime, "created": int(time.time())}
    append_job(rec)
    return job_id, image_b64, dt, ar, mime, last


def _run_auto(prompt, body):
    """auto 兜底链（同步 generations 与 fallback 共用）：按 AUTO_CANDIDATES 顺序
    依次尝试，首个成功即回；每次尝试跑守护线程、按剩余预算 join，单次排队再长
    也不拖垮整次调用；超预算放弃的线程可能随后在后台完成并记一条成功历史，
    属已知噪声。返回 (res_tuple, ch_name, tried, err)，res_tuple 为 None 即全败。
    注意：这里不用 for...else——旧版在“剩余预算不足 break”时跳过 else，
    导致调用方拿不到 job_id 而崩成 500；现在用显式 ok 标志收尾，全败必有交代。"""
    tried = []
    deadline = time.time() + AUTO_BUDGET_S
    err = None
    for cand_ch, cand_model in AUTO_CANDIDATES:
        if cand_ch not in CHANNELS:
            continue
        remaining = deadline - time.time()
        if remaining <= 5:
            err = UpstreamError(502, "auto 预算耗尽")
            break
        tried.append(cand_model)
        holder = {}

        def _run(c=cand_ch, m=cand_model, h=holder):
            try:
                h["res"] = do_generate(c, m, prompt, body)
            except Exception as e:
                h["err"] = e

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        t.join(remaining)
        if t.is_alive():
            err = UpstreamError(502, f"auto 尝试 {cand_model} 超过剩余预算未回")
            continue
        if "res" in holder:
            return holder["res"], cand_ch, tried, None
        err = holder.get("err")
    return None, None, tried, err


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    # -- helpers --
    def _send(self, code, obj, ctype="application/json"):
        body = obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-API-Key")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_stream(self, prefix, middle, suffix):
        # 分段写响应：prefix + 大 b64 + suffix，不先拼成一份 2MB 字符串
        total = len(prefix) + len(middle) + len(suffix)
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(total))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-API-Key")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()
        self.wfile.write(prefix)
        self.wfile.write(middle)
        self.wfile.write(suffix)

    def _err(self, code, msg):
        self._send(code, {"error": {"message": msg, "type": "api_error", "code": "error"}})

    def _auth_ok(self):
        provided = self.headers.get("X-API-Key") or ""
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            provided = provided or auth[7:].strip()
        return provided and secrets.compare_digest(provided.strip(), API_KEY)

    def _read_json(self):
        ln = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(ln) if ln else b""
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def _static(self, rel, ctype):
        path = os.path.join(ROOT, "static", rel)
        if not os.path.exists(path):
            self._err(404, "not found")
            return
        with open(path, "rb") as f:
            data = f.read()
        # 控制台全部静态文件禁缓存：之前只有 HTML 禁缓存，JS 带 max-age=14400，
        # 用户浏览器里旧 JS + 新 HTML，登录/设置按钮根本没绑事件，点不动。
        # 这次起 HTML/JS/CSS 一律禁缓存，改了前端立即生效，不再靠用户清缓存。
        self.send_response(200)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self):
        self._send(204, b"")

    def do_GET(self):
        p = urlparse(self.path)
        path = p.path
        q = parse_qs(p.query)
        if path == "/":
            self._send(200, {"service": "any-image-2api", "channels": ordered_channels(),
                             "docs": "/console", "console": "/console",
                             "models": "/v1/models"})
            return
        if path == "/health":
            self._send(200, {"status": "ok", "channels": ordered_channels()})
            return
        if path == "/console":
            self._static("index.html", "text/html")
            return
        if path == "/login":
            # 独立登录页：登录表单只在这里，控制台不再放登录表单
            self._static("login.html", "text/html")
            return
        if path.startswith("/static/"):
            rel = path[len("/static/"):]
            ctype = "text/css" if rel.endswith(".css") else "application/javascript" if rel.endswith(".js") else "text/plain"
            self._static(rel, ctype)
            return
        if path == "/api/panel/status":
            self._send(200, {"configured": bool(load_panel_auth())})
            return
        # 以下全部要 Key（any-video 的 /v1/* 与 /api/* 鉴权做法）
        if not self._auth_ok():
            self._err(401, "invalid or missing api key")
            return
        if path == "/v1/models":
            ch = q.get("channel", [None])[0]
            data = models_list(ch)
            recent = recent_stats()
            for m in data:
                m["recent"] = recent.get(m["channel"], {"attempts": 0, "success": 0, "last_status": "", "last_at": 0})
            self._send(200, {"object": "list", "data": data,
                             "channel_order": ordered_channels(),
                             "defaults": {"model": "midgenai/flux2_klein", "size": "1024x1024",
                                          "steps": "服务端按模型上限钳制，不给 steps 就按上限",
                                          "seed": 0, "style": "auto（不拼风格后缀，由上游按 prompt 语义决定）",
                                          "auto": "model 传 \"auto\" 时按可用顺序依次兜底，首个成功即回，总预算 85 秒，不含不可用渠道",
                                          "async": "慢模型走 POST /v1/images/generations/async 提交（202 + poll 地址），轮询 GET /v1/images/generations/async/<id> 直到 done 取图，不受隧道 100 秒限制；auto 本身 85 秒内回，不用 async",
                                          "fallback": "直调时 body 加 fallback=true：该模型失败后自动按 auto 顺序换渠道，首个成功即回，响应里标 fallback=true；不传则行为不变，失败原样报错",
                                          "note": "列表按渠道展示顺序排列；已删渠道（aifreeforever、horde）不在列表里，调它们会 400 未知渠道；"
                                                  "每条的 status 是实测的静态评估，不是实时探活；"
                                                  "recent 是近 500 条真实历史现算的成功数，不探活、不烧配额；"
                                                  "不可用渠道直接 503（不再等 90 秒），传 allow_unavailable=true 可强制实测一次；"
                                                  "negative_prompt 仅记录，上游当前前端请求体不含它，不影响生成"}})
            return
        if path == "/api/proxies":
            self._send(200, {"proxies": masked_proxies(), "count": len(load_proxies()),
                             "solver_configured": solver_configured(),
                             "in_use_by": ["pollinations", "perchance", "imagefree"],
                             "note": "pollinations 与 perchance 生成、imagefree 图生图的编辑器调用按轮询使用池子（池空时直连；代理坏了自动轮换/回落直连）；其余渠道直连。"})
            return
        if path == "/api/channels":
            out = []
            recent = recent_stats()
            for name in ordered_channels():
                entry = CHANNELS[name]
                spec = entry["spec"]
                cred = entry["channel"].credential_status() if hasattr(entry["channel"], "credential_status") else {}
                status, status_note = channel_status(name)
                out.append({"name": name, "display_name": spec.get("display_name", ""),
                            "kind": spec.get("kind", ""), "base_url": spec.get("base_url", ""),
                            "supports": spec.get("supports", {}), "models": spec.get("models", {}),
                            "credential": cred, "status": status, "status_note": status_note,
                            "recent": recent.get(name, {"attempts": 0, "success": 0, "last_status": "", "last_at": 0}),
                            "extra_note": (spec.get("extra") or {}).get("note", "")})
            self._send(200, {"channels": out})
            return
        if path == "/api/jobs":
            limit = int(q.get("limit", ["100"])[0] or 100)
            jobs = read_jobs(limit)
            for j in jobs:
                j.pop("prompt", None) if False else None
            # 列表不带图字节，只给元数据；详情接口单独取图会很大，这里不返回 b64
            self._send(200, {"jobs": [{k: v for k, v in j.items()} for j in jobs]})
            return
        if path.startswith("/api/jobs/"):
            jid = path[len("/api/jobs/"):]
            j = read_job_by_id(jid)
            if j:
                for ext2 in (".png", ".jpg", ".webp", ".gif"):
                    mp = os.path.join(DATA_DIR, "media", jid + ext2)
                    if os.path.exists(mp):
                        with open(mp, "rb") as f:
                            b64d = base64.b64encode(f.read()).decode()
                        break
                else:
                    b64d = None
                if b64d is not None:
                    # 流式回：{"job": {...job..., "b64_json": "<b64>"}}，不先拼含大图的 dict
                    prefix = b'{"job":' + json.dumps(j, ensure_ascii=False).encode("utf-8")[:-1] + b',"b64_json":"'
                    self._send_stream(prefix, b64d.encode("utf-8"), b'"}}')
                else:
                    self._send(200, {"job": j})
                return
            self._err(404, "job not found")
            return
        if path.startswith("/v1/images/generations/async/"):
            aid = path[len("/v1/images/generations/async/"):]
            ent = _async_map_get(aid)
            if not ent:
                self._err(404, "async 任务不存在")
                return
            if ent.get("status") == "processing":
                self._send(200, {"id": aid, "status": "processing",
                                 "channel": ent.get("channel"), "model": ent.get("model")})
                return
            if ent.get("status") == "failed":
                self._send(200, {"id": aid, "status": "failed",
                                 "channel": ent.get("channel"), "model": ent.get("model"),
                                 "error": ent.get("error", "")})
                return
            # done：由 media 文件取图，响应形状与同步口一致（多 async/async_id 两字段）
            mime = ent.get("mime") or ""
            ext = {"image/png": ".png", "image/jpeg": ".jpg",
                   "image/webp": ".webp", "image/gif": ".gif"}.get(mime)
            mp = None
            if ent.get("job_id") and ext:
                cand = os.path.join(DATA_DIR, "media", ent["job_id"] + ext)
                if os.path.exists(cand):
                    mp = cand
            if mp is None and ent.get("job_id"):
                for ext2 in (".png", ".jpg", ".webp", ".gif"):
                    cand = os.path.join(DATA_DIR, "media", ent["job_id"] + ext2)
                    if os.path.exists(cand):
                        mp = cand
                        break
            if mp is None:
                self._err(500, "图片文件已不在（可能被清理），请重新提交")
                return
            with open(mp, "rb") as f:
                b64d = base64.b64encode(f.read()).decode()
            meta = {"created": int(time.time()), "id": ent.get("job_id"),
                    "async": True, "async_id": aid, "status": "done",
                    "channel": ent.get("channel"), "aspect_ratio": ent.get("aspect_ratio"),
                    "duration_s": ent.get("duration_s"), "mime": mime,
                    "upstream_model": ent.get("upstream_model"),
                    "width": ent.get("width"), "height": ent.get("height"),
                    "applied_style": ent.get("applied_style"),
                    "steps_applied": ent.get("steps_applied"),
                    "auto": False, "auto_tried": [], "fallback": False, "fallback_tried": []}
            prefix = json.dumps(meta, ensure_ascii=False).encode("utf-8")[:-1] + b', "data": [{"b64_json": "'
            self._send_stream(prefix, b64d.encode("utf-8"), b'"}]}')
            return
        self._err(404, f"路径未找到: {path}")

    def do_POST(self):
        p = urlparse(self.path)
        path = p.path
        # 面板首次自设也不走 API Key 鉴权：未配置时用户自己在浏览器里设账号密码，
        # 助理不生成、不在聊天里发账号密码，用户设完自己记得，设完即关闭自设入口。
        if path == "/api/panel/setup":
            body = self._read_json()
            if load_panel_auth():
                self._err(409, "面板账号已配置，不能再自设")
                return
            u = (body.get("username") or "").strip()
            p = body.get("password") or ""
            if not u or not p:
                self._err(400, "账号和密码不能为空")
                return
            d = {"username": u, "password_hash": hashlib.sha256(p.encode("utf-8")).hexdigest()}
            with open(PANEL_AUTH_FILE, "w", encoding="utf-8") as f:
                json.dump(d, f)
            os.chmod(PANEL_AUTH_FILE, 0o600)
            self._send(200, {"ok": True, "username": u, "api_key": API_KEY})
            return
        # 面板登录不走 API Key 鉴权（否则就是“没密钥不能登录、没登录拿不到密钥”的死循环）
        if path == "/api/panel/login":
            body = self._read_json()
            if not load_panel_auth():
                self._err(503, "面板账号未配置，请先配置面板账号密码")
                return
            if panel_login_ok(body.get("username", ""), body.get("password", "")):
                self._send(200, {"ok": True, "username": body.get("username", ""), "api_key": API_KEY})
            else:
                self._err(401, "账号或密码不对")
            return
        if not self._auth_ok():
            self._err(401, "invalid or missing api key")
            return
        body = self._read_json()
        if path == "/api/proxies":
            raw = (body.get("proxy") or "").strip()
            if not raw:
                self._err(400, "proxy 不能为空")
                return
            if not valid_proxy(raw):
                self._err(400, "代理格式不对，应为 http(s)://[user:pass@]host:port 或 socks5://[user:pass@]host:port（端口必填）")
                return
            with _PROXY_LOCK:
                cur = load_proxies()
                if raw in cur:
                    self._err(409, "该代理已在池里")
                    return
                with open(PROXY_FILE, "a", encoding="utf-8") as f:
                    f.write(raw + "\n")
                try:
                    os.chmod(PROXY_FILE, 0o600)
                except Exception:
                    pass
            self._send(200, {"ok": True, "proxies": masked_proxies(), "count": len(load_proxies())})
            return
        if path == "/api/proxies/import":
            raw_list = body.get("proxies")
            if isinstance(raw_list, str):
                lines = raw_list.splitlines()
            elif isinstance(raw_list, list):
                lines = [str(x) for x in raw_list]
            else:
                self._err(400, "proxies 应为多行文本或数组")
                return
            if len(lines) > 1000:
                self._err(400, "一次最多导入 1000 条")
                return
            added, skipped = [], []
            with _PROXY_LOCK:
                cur = load_proxies()
                seen = set(cur)
                for ln in lines:
                    s = ln.strip()
                    if not s or s.startswith("#"):
                        continue
                    if not valid_proxy(s):
                        skipped.append({"proxy": _mask_proxy_line(s), "reason": "格式不对"})
                    elif s in seen:
                        skipped.append({"proxy": _mask_proxy_line(s), "reason": "已在池里"})
                    else:
                        seen.add(s)
                        added.append(s)
                if added:
                    with open(PROXY_FILE, "a", encoding="utf-8") as f:
                        for s in added:
                            f.write(s + "\n")
                    try:
                        os.chmod(PROXY_FILE, 0o600)
                    except Exception:
                        pass
            self._send(200, {"ok": True, "added": len(added), "skipped": skipped,
                             "proxies": masked_proxies(), "count": len(load_proxies())})
            return
        if path == "/api/proxies/delete":
            try:
                idx = int(body.get("index"))
            except Exception:
                self._err(400, "index 必须是数字")
                return
            with _PROXY_LOCK:
                cur = load_proxies()
                if idx < 0 or idx >= len(cur):
                    self._err(404, "代理序号不存在")
                    return
                cur.pop(idx)
                with open(PROXY_FILE, "w", encoding="utf-8") as f:
                    for ln in cur:
                        f.write(ln + "\n")
                try:
                    os.chmod(PROXY_FILE, 0o600)
                except Exception:
                    pass
            self._send(200, {"ok": True, "proxies": masked_proxies(), "count": len(cur)})
            return
        if path == "/v1/images/generations/async":
            # 异步提交：只接直接模型（auto 本身 85 秒内回，走同步口）。
            # 慢模型（base 100 秒+、horde 排队 174 秒）走同步必被隧道 100 秒掐断，
            # 异步让生成在服务端线程里跑完，调用方轮询 poll 取图，每次轮询都 <1 秒。
            prompt = (body.get("prompt") or "").strip()
            if not prompt:
                self._err(400, "prompt 不能为空")
                return
            model = body.get("model") or ""
            if model.strip().lower() == "auto":
                self._err(400, "async 只接直接模型；auto 本身 85 秒内回，请走同步 /v1/images/generations")
                return
            ch_name = channel_from(model, body.get("channel"))
            if ch_name not in CHANNELS:
                self._err(400, f"未知渠道: {ch_name}")
                return
            # 每次调用只生成 1 张图（爸爸令，默认 1）：要多张请多次提交 async，
            # 多次提交才是并发（每个提交占一个并发位、用一个独立 key，并行生成）。
            _n = body.get("n", 1)
            try:
                _n = int(_n)
            except Exception:
                _n = 1
            if _n != 1:
                self._err(400, "每次调用只生成 1 张图（n 只能是 1）；需要多张图请多次提交，"
                               "多次提交会并行生成（每个提交占一个并发位、用一个独立 key）。")
                return
            status, status_note = channel_status(ch_name)
            if status == "unavailable" and not body.get("allow_unavailable"):
                self._err(503, f"渠道 {ch_name} 当前不可用：{status_note}。请换可用渠道，或传 allow_unavailable=true 强制实测一次。")
                return
            m = _async_map_load()
            if sum(1 for v in m.values() if v.get("status") == "processing") >= _ASYNC_CONC:
                self._err(503, "async 处理中已满 32 路，稍后再提交")
                return
            aid = "async-" + uuid.uuid4().hex[:16]
            _async_map_update(aid, status="processing", channel=ch_name, model=model,
                              prompt=prompt, created=int(time.time()))
            threading.Thread(target=_async_run, args=(aid, ch_name, model, prompt, body),
                             daemon=True).start()
            self._send(202, {"id": aid, "status": "processing",
                             "poll": f"/v1/images/generations/async/{aid}",
                             "channel": ch_name, "model": model,
                             "note": "轮询 poll 直到 status=done 再取图；映射落盘，网关重启后已完成任务仍可查"})
            return
        if path == "/v1/images/generations":
            prompt = (body.get("prompt") or "").strip()
            if not prompt:
                self._err(400, "prompt 不能为空")
                return
            # auto 兜底：只有显式传 model="auto" 才走，按可用顺序依次尝试，
            # 首个成功即回；总预算 85 秒（公网隧道约 100 秒上限），不含不可用渠道。
            # 每次尝试跑在守护线程里、按剩余预算 join——单次尝试本身可能排队
            # 174 秒（horde AlbedoBase 基线实测），不设上限会直接拖垮整次 auto；
            # 超预算放弃的线程可能随后在后台完成并记一条成功历史，属已知噪声。
            # 每次尝试失败不单独记历史（会刷屏），全败时只记一条 auto 失败。
            auto_tried = None
            fallback_used = False
            fallback_tried = []
            if (body.get("model") or "").strip().lower() == "auto":
                res, ch_name, auto_tried, auto_err = _run_auto(prompt, body)
                if res is None:
                    append_job({"id": "img-" + uuid.uuid4().hex[:16], "channel": "auto",
                                "model": "auto", "prompt": prompt,
                                "status": "failed",
                                "error": f"auto 全败，试过 {auto_tried}：{str(auto_err)[:200] if auto_err else '无可用候选'}",
                                "created": int(time.time())})
                    self._err(502, f"auto 兜底全败，试过 {auto_tried}，最后一次失败：{str(auto_err)[:300] if auto_err else '无可用候选'}")
                    return
                job_id, b64, dt, ar, mime, _last = res
            else:
                ch_name = channel_from(body.get("model"), body.get("channel"))
                if ch_name not in CHANNELS:
                    self._err(400, f"未知渠道: {ch_name}")
                    return
                # 每次调用只生成 1 张图（爸爸令，默认 1）：perchance 不支持单次调用
                # 生成多张；要多张请多次调用——多次调用才是并发（多个用户同时调、
                # 多个提示词、每个调用占一个并发位、用一个独立 key，并行生成）。
                # 单次调用并发生成多张又慢又没必要，不做。
                _n = body.get("n", 1)
                try:
                    _n = int(_n)
                except Exception:
                    _n = 1
                if _n != 1:
                    self._err(400, "每次调用只生成 1 张图（n 只能是 1）；需要多张图请多次调用，"
                                   "多次调用会并行生成（每个调用占一个并发位、用一个独立 key）。")
                    return
                try:
                    job_id, b64, dt, ar, mime, _last = do_generate(ch_name, body.get("model"), prompt, body)
                except Exception as e:
                    # fallback=true（显式 opt-in 才触发，不动默认行为）：直调失败后
                    # 按 auto 顺序依次换渠道，首个成功即回，响应里如实标 fallback；
                    # 全败才记失败并报错。没传 fallback 的调用行为与原来完全一致。
                    if body.get("fallback") in (True, "true", "1", 1):
                        res, fb_ch, fallback_tried, fb_err = _run_auto(prompt, body)
                        if res is not None:
                            job_id, b64, dt, ar, mime, _last = res
                            ch_name = fb_ch
                            fallback_used = True
                        else:
                            append_job({"id": "img-" + uuid.uuid4().hex[:16], "channel": ch_name,
                                        "model": body.get("model") or "", "prompt": prompt,
                                        "status": "failed",
                                        "error": f"直调失败 + fallback 全败，试过 {fallback_tried}：{str(fb_err)[:200] if fb_err else '无可用候选'}",
                                        "created": int(time.time())})
                            self._err(502, f"直调失败，fallback 也全败，试过 {fallback_tried}，最后一次：{str(fb_err)[:300] if fb_err else '无可用候选'}")
                            return
                    else:
                        status = getattr(e, "status", 502)
                        append_job({"id": "img-" + uuid.uuid4().hex[:16], "channel": ch_name,
                                    "model": body.get("model") or "", "prompt": prompt,
                                    "status": "failed", "error": str(e)[:300], "created": int(time.time())})
                        self._err(status if isinstance(status, int) else 502, str(e)[:500])
                        return
            prefix = json.dumps({"created": int(time.time()), "id": job_id,
                                 "channel": ch_name, "aspect_ratio": ar, "duration_s": dt,
                                 "mime": mime, "upstream_model": _last.get("upstream_model"),
                                 "width": _last.get("width"), "height": _last.get("height"),
                                 "applied_style": _last.get("applied_style"),
                                 "steps_applied": _last.get("steps"),
                                 "auto": auto_tried is not None,
                                 "auto_tried": auto_tried or [],
                                 "fallback": fallback_used,
                                 "fallback_tried": fallback_tried,
                                 "data": [{"b64_json": ""}]},
                                ensure_ascii=False).encode("utf-8")
            # prefix 尾部是 '"}]}'，去掉它再拼 b64 与收尾，避免造第二份大 JSON
            prefix = prefix[:-4]
            self._send_stream(prefix, b64.encode("utf-8"), b'"}]}')
            return
        if path == "/v1/chat/completions":
            msgs = body.get("messages") or []
            last = None
            for m in reversed(msgs):
                if m.get("role") == "user":
                    last = m
                    break
            if not last:
                self._err(400, "未找到用户消息")
                return
            content = last.get("content") or ""
            if isinstance(content, list):
                content = " ".join(str(x.get("text", "")) for x in content if isinstance(x, dict))
            prompt = str(content)
            ar = "1:1"
            clean = prompt
            # 原 Worker 的 --ar 解析 + 新增 --style / --auto（风格转提示词，与 images 接口同口径）
            style_arg = None
            for _s in ("movie", "cartoon", "space", "horror", "nature", "auto"):
                if f"--style {_s}" in prompt:
                    style_arg, clean = _s, clean.replace(f"--style {_s}", "").strip()
            if "--auto" in prompt:
                style_arg, clean = "auto", clean.replace("--auto", "").strip()
            if "--ar 16:9" in prompt:
                ar, clean = "16:9", prompt.replace("--ar 16:9", "").strip()
            elif "--ar 9:16" in prompt:
                ar, clean = "9:16", prompt.replace("--ar 9:16", "").strip()
            # 上面 --ar 分支用了原 prompt，重新把 style 标记清掉（避免风格词残留进 prompt）
            if style_arg:
                for _s in ("movie", "cartoon", "space", "horror", "nature", "auto"):
                    clean = clean.replace(f"--style {_s}", "").strip()
                clean = clean.replace("--auto", "").strip()
            ch_name = channel_from(body.get("model"), body.get("channel"))
            if ch_name not in CHANNELS:
                self._err(400, f"未知渠道: {ch_name}")
                return
            try:
                _chat_body = {**body, "aspect_ratio": ar}
                if style_arg and not _chat_body.get("style"):
                    _chat_body["style"] = style_arg
                job_id, b64, dt, _ar, _mime, _last = do_generate(ch_name, body.get("model"), clean, _chat_body)
            except Exception as e:
                status = getattr(e, "status", 502)
                self._err(status if isinstance(status, int) else 502, str(e)[:500])
                return
            md_prefix = f"![Generated Image](data:{_mime};base64,"
            rid = "chatcmpl-" + uuid.uuid4().hex[:16]
            if body.get("stream"):
                md = md_prefix + b64 + ")"
                chunks = [
                    {"id": rid, "object": "chat.completion.chunk", "created": int(time.time()),
                     "model": body.get("model") or "flux2_klein",
                     "choices": [{"index": 0, "delta": {"content": md}, "finish_reason": None}]},
                    {"id": rid, "object": "chat.completion.chunk", "created": int(time.time()),
                     "model": body.get("model") or "flux2_klein",
                     "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                ]
                sse = "".join(f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks) + "data: [DONE]\n\n"
                self._send(200, sse.encode("utf-8"), "text/event-stream")
            else:
                # 流式拼 markdown：content 前缀 + b64 + 收尾，不先拼整条 markdown 大串
                head = json.dumps({"id": rid, "object": "chat.completion", "created": int(time.time()),
                                   "model": body.get("model") or "flux2_klein",
                                   "choices": [{"index": 0, "message": {"role": "assistant", "content": ""},
                                                "finish_reason": "stop"}]},
                                  ensure_ascii=False).encode("utf-8")
                # head 在 content 的 "" 处断开：找到 'content": ""' 并切到引号内
                marker = b'"content": ""'
                idx = head.find(marker)
                prefix = head[:idx] + b'"content": "' + md_prefix.encode("utf-8")
                suffix = b'"' + head[idx + len(marker):]
                self._send_stream(prefix, b64.encode("utf-8"), suffix)
            return
        self._err(404, f"不支持的 API 路径: {path}")


class Server(ThreadingHTTPServer):
    # 并发：默认监听积压只有 5，突发一到就拒连接；提到 128，让突发先排队
    # 而不是直接被操作系统拒掉。线程本身仍是每连接一个（daemon），真正的
    # 生成并发由 GENERATION_SEM 再卡一道。
    request_queue_size = 128
    daemon_threads = True


# 生成并发上限：保护上游（众包/免费端点最怕同 IP 齐发）与本机线程数。
# 32 路同时生成已远超实测突发（10 路全过）；等 30 秒拿不到位子就 503
# 明说“并发已满请稍后重试”，而不是让所有人一起拖垮。
GENERATION_SEM = threading.BoundedSemaphore(32)
GENERATION_WAIT_S = 30

# imagefree 免费任务是单 IP 维度的：上游 429 FREE_TASK_IP_ACTIVE 原文
# "Too many free image tasks are currently running from your network"。
# 本机所有 imagefree 任务走同一出口 IP，32 路齐发必撞上限。单路串行
# （1 路）+ 排队等 300 秒（单张约 110 秒，可排约 2 张），排满才 503 明说。
IMAGEFREE_SEM = threading.BoundedSemaphore(1)
IMAGEFREE_WAIT_S = 300


def main():
    host = os.environ.get("ANY_IMAGE_HOST", "127.0.0.1")
    port = int(os.environ.get("ANY_IMAGE_PORT", "17891"))
    srv = Server((host, port), Handler)
    print(f"[any-image-2api] listening {host}:{port} channels={list(CHANNELS)}", flush=True)
    print(f"[any-image-2api] console http://{host}:{port}/console", flush=True)
    try:
        d, j, a = _cleanup_expired_media()
        print(f"[any-image-2api] media-cleanup(startup): 删图 {d} 张，清历史 {j} 条，清 async {a} 条", flush=True)
    except Exception as e:
        print(f"[any-image-2api] media-cleanup(startup) error: {e}", flush=True)
    threading.Thread(target=_media_cleanup_loop, daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

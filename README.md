# any-image-2api

零依赖 stdlib Python 的本地生图反代网关（`ThreadingHTTPServer`，无第三方包）。
把若干免费生图站的接口统一成 OpenAI 式 `/v1/images/generations`，
控制台在 `/console`。

## 跑法

```bash
python3 main.py            # 默认 127.0.0.1:17891
ANY_IMAGE_HOST=0.0.0.0 ANY_IMAGE_PORT=17891 python3 main.py
```

生产用 systemd（见 `deploy/any-image-2api.service`，`WorkingDirectory` 指到
代码目录，`User` 改成自己的运行用户）：

```bash
sudo cp deploy/any-image-2api.service /etc/systemd/system/
sudo systemctl enable --now any-image-2api
```

## 鉴权

- `X-API-Key` 或 `Authorization: Bearer`，`/v1/*` 与 `/api/*` 都要 Key。
- Key 来源：环境变量 `ANY_IMAGE_API_KEY` 优先，否则 `data/api_key.txt`
  （首次启动自动生成 `a2i_…`，文件 600）。`data/` 已 gitignore，绝不进仓库。
- 控制台登录：`POST /api/panel/setup` 设账号密码（存 `data/panel_auth.json`
  的 sha256 哈希），之后 `POST /api/panel/login`。

## 渠道（2026-12-01 现状，5 渠道 8 模型）

| 渠道 | 模型 | 说明 |
| --- | --- | --- |
| midgenai | sdxl_base、sdxl_lightning、flux2_klein | 仅文生图；sdxl_base 上游偶发 120 秒超时 |
| pollinations | flux、sana | 见下方 pollinations 说明 |
| imagefree | z-image-turbo（文生图） | 图生图是另一模型 FireRed-Image-Edit，需 Turnstile 求解器，见下方 |
| freeforai | flux-dev | 约 20 秒 |
| perchance | image | 免费无限；见下方 perchance 说明（出口被 CF 拦，需干净代理） |

已删渠道（不稳定/上游问题，删前均有备份）：aifreeforever、horde、
huggingface、genbox。调已删渠道返回 400 未知渠道。

## 接口

- `GET /v1/models`：模型列表（`channel/model` 形式；旧冒号/裸名调用仍兼容，
  裸名默认走 midgenai）。
- `POST /v1/images/generations`：`{model, prompt, size, aspect_ratio, steps,
  style, negative_prompt, images}`。`model="auto"` 时按速度依次兜底
  （pollinations/flux → lightning → imagefree → freeforai），总预算 85 秒。
  `allow_unavailable=true` 可强制实测一次不可用渠道。
- `POST /v1/images/generations/async`：直接模型专用，返回 202 + 轮询地址。
- `POST /v1/chat/completions`：取最后一条 user 消息当提示词。
- `GET /api/channels`、`/api/jobs`、`/api/jobs/{id}`：渠道与历史
  （历史图落盘在 `data/media/`）。
- 代理池：`GET /api/proxies`（打码列表）、`POST /api/proxies`（单条加）、
  `POST /api/proxies/import`（批量导入）、`POST /api/proxies/delete`。

## 代理池（pollinations / perchance 轮询、imagefree 图生图）

- 池子文件 `data/proxies.txt`，每行一个代理 URL，现读现用，控制台改动
  立即生效，不用重启。
- pollinations、perchance 生成与 imagefree 图生图的编辑器调用按轮询用池子：
  http/https 走 urllib 原生代理，socks5 走 curl 临时配置文件（凭证与 URL
  绝不上命令行）；代理本身连不上或被上游 Cloudflare 拦时立刻轮换，
  轮换用完回落直连。
- 池空时行为与无池子完全一致（直连）。imagefree 文生图与 freeforai、
  midgenai 直连，不走池子。

## pollinations 说明（实测结论）

- flux 匿名 2026-10-31 晚起大多 401，属常态拒绝：401 立刻报错不重试
  （实测重试 25 次 0 次转成功），且换 WARP 出口仍 401，与 IP 无关。
- sana 走 legacy 端点，正常。
- 匿名另有 45 秒/IP 限流：402 时先轮换池子代理，再试本机 WARP 出口
  （免等，匿名专用），最后按服务器给的 Retry after 等再试（最多 2 次、
  累计 ≤60 秒）。
- 有 key 时走 gen 端点，模型/seed/宽高全传；无 key 时 gen 不能传 seed
  （传了就 401）。key 来源：`POLLINATIONS_API_KEY` 环境变量优先，否则
  `data/pollinations_api_key.txt`（600）。

## imagefree 图生图与求解器

图生图（FireRed-Image-Edit）需要有效的 Turnstile token，经通用求解器服务
拿 token：求解器地址与密钥只读环境变量 `CF_SOLVER_API_KEY`
或 `data/cf_solver_key.txt`（600），文件不存在时图生图报 503。
文生图（z-image-turbo）不需要 token。
求解超时 180 秒（2026-12-01 实测出 token 用了 85.7 秒，默认 90 秒太贴边）。
编辑器 API（upload-url / 提交 / 状态轮询）走代理池轮询：2026-12-01 实测
`/ai-photo-editor` 路径从 AWS 直连与 WARP 全回 Cloudflare 502，但沙箱与
华为出口能正常打开，说明编辑器没死，是 AWS 出口被 CF 拦；池子里有干净
代理才能真跑通，池空时调用会快速 502 明说原因。

## perchance 说明（2026-12-01 逆向结论）

- 协议来自 eeemoon/perchance imagegen.py 源码：POST
  `image-generation.perchance.org/api/generate`，全部参数放 query
  （prompt、negativePrompt、userKey、seed、resolution、guidanceScale、
  channel=ai-text-to-image-generator、subChannel=public、requestId、
  __cache_bust）；status=queued 时隔 4 秒重发，success 后
  GET `/downloadTemporaryImage?imageId=` 取图；invalid_key / invalid_data
  立刻报错。分辨率三档：512x512 / 512x768 / 768x512。
- 上游模型名未公开（第三方称 SD 系），模型列表只列一个 `perchance/image`，
  风格参数暂不支持（风格表未接入，不假装映射）。
- userKey：环境变量 `PERCHANCE_USER_KEY` 优先，否则
  `data/perchance_userkey.txt`（600，每次调用现读）。缺 key 时 503 明说，
  取 key 办法：浏览器里打开生成器页面生成一次，从开发者工具网络请求里
  找到 `/verifyUser` 响应中的 userKey 写入该文件。invalid_key 时 401 直报。
- 出口现状（2026-12-01 实测）：AWS 直连、WARP、沙箱出口调 generate 与
  verifyUser 全被 Cloudflare “Just a moment” 403，从未走到 API 逻辑；
  适配器全部调用走代理池轮询（最多 5 个池代理 + WARP + 直连），全部出口
  都 403 时 502 明说需干净代理。池空时调用会快速 502，不会空等。
- 注意：该站允许生成和展示成人内容，网关原样透传提示词、不做内容过滤。

## 并发与限制

- 监听积压 128，生成并发上限 32 路，等 30 秒拿不到位子就 503 明说。
- 不可用的渠道直接 503（不再等 90 秒）。

## 图片保留期

- 图片与对应历史只保留 1 天：网关内后台线程每小时扫一次，启动时先扫一次，
  到期的图连同历史记录一起删（async 映射的超期条目同理）。
- 只删到期的：mtime 超保留期的图、且“已超保留期、图已不在”的历史；
  新鲜失败记录、图还在的记录都不动。
- 保留期走环境变量：`ANY_IMAGE_MEDIA_TTL_S`（默认 86400）、
  `ANY_IMAGE_MEDIA_CLEANUP_INTERVAL_S`（默认 3600）。

## 新增渠道

只加两文件：`config/channels/<名>.json` + `channels/<名>.py`（实现 `generate()`），重启服务即生效。

## 测试

```bash
python3 tests/test_poll_retry.py channels/pollinations.py   # 单测，无需联网
python3 tests/test_perchance.py                            # 单测，无需联网
python3 tests/test_imagefree_editor.py                     # 单测，无需联网
python3 tests/test_genbox_del.py <base_url> <api_key>        # 删除回归 + keeper
```

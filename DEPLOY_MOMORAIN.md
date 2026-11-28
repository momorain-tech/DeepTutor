# momorain 网页多用户部署

读者：维护本 fork、Dokploy 部署或用户会话的开发者。基线是上游 v1.7.0 后的 `1ea7df155`；`upstream` 保留 HKUDS/DeepTutor，`origin` 指向 momorain-tech/DeepTutor。

## 接入与费用

- `MOMORAIN_ENABLED=true` 开启网页模式。所有 API、文件下载和 WebSocket 在 ASGI 边界检查 momorain `session` Cookie；通过 `/api/auth/session` 查身份，不持有 JWT 签名密钥。
- **先浏览，保存或调用模型时再登录**（2026-11-06 起）。未登录访客只能读 `deeptutor/momorain/guest.py` 里 `GUEST_ROUTES` 白名单的公共只读接口（登录状态、模块/能力说明、界面与页面定制的出厂默认值），这些由 guest.py 单独作答，**不进原路由**——上游 `get_current_user()` 缺身份会回退到本地管理员。其余一律 401：私人数据读取、所有写入和上传、WebSocket、模型调用。访客不建用户目录、不取 provision。登录服务故障（503）不当作访客处理。不能简单放行所有 GET：有的 GET 读私人数据，有的会取 provision。
- 前端 `web/lib/momorain-guest.ts` 有同一张白名单（`GUEST_PATHS`），两边一起改。`apiFetch` 在 momorain 模式下：访客对非白名单接口**不发请求**、本地回 401（读操作静默，写操作弹「需要登录」说明框）；已登录用户收到真实 401 视为登录过期，只弹一次「重新登录」框，不再整页跳转。访客不启动任务板同步、不建聊天 WebSocket；点发送时拦下，内容留在输入框。
- 去登录前，输入框把草稿（文字、附件、对话模式）暂存到本机 IndexedDB，登录回到同一页面后填回输入框、**不自动发送**（避免登录回来自动扣费或重复提交），30 分钟过期。服务端仍独立把关：路由层 `require_auth`、回合入口 `start_turn` 的 provision、WebSocket 鉴权都各自检查身份。
- 浏览器访问站点根 `/api/auth/session` 续期；登录跳到 `https://momorain.com/login?next=...`，昵称链到全站 `/account`。
- 后端转发当前用户 Cookie 获取 one-api provision。模型选择只存 `{profile_id: "momorain", model_id: ...}`；模型 key 不写入数据库、目录、会话、环境变量或前端。
- 每个新回合在线程取一次 provision，后台回合只继承自己的操作上下文。provision 结果按 userId 在**进程内存**缓存（ready 60 秒、未就绪 10 秒，`MOMORAIN_PROVISION_CACHE_SECONDS` 可调），绝不跨用户复用、不落盘；上游 401 立即删缓存；上游 429 后该用户进入冷却（30 秒起、连续 429 翻倍、封顶 10 分钟，尊重 Retry-After），冷却期内不请求上游，5xx/超时冷却 5 秒；期间 30 分钟内的 ready 旧结果可临时顶用。one-api 侧已改为按用户限流（见 PLATFORM.md），两边需一起上线。原因：one-api 的 provision 按来源 IP 限流（60 次/20 分钟），DeepTutor 服务端代调时所有用户共用服务器 IP 这一个桶，不缓存会被页面上的模型列表、工具状态等读取打满（2026-11-04 事故）。模型列表等读取只返回去除 key 的元数据。
- 开回合被拒（取 key 失败、额度不足等）时，WebSocket 回 `start_turn_rejected` 并保持连接；前端收到后丢弃这条待发消息、不在重连后重发，重连退避在连接稳定 10 秒后才清零。
- 对话与后台任务模型走用户 key 的 `/v1/chat/completions`；知识库向量走同一用户 key 的 `/v1/embeddings`。按 `ready` 阻止未就绪的付费动作，额度不足返回 402，账号服务不可用返回 503。
- one-api 必须先配置已开通、有输入定价并标记 `embedding` 的向量模型。通义等使用 OpenAI 兼容渠道，避免原生适配丢掉 dimensions。没有模型时不会借用运营者的 key。

## 多会话保存设计

复用上游统一 SQLite 存储与 durable turn 引擎，避免在前端另外维护一份对话真相：

- 每位用户独占 `data/users/<momorain-userId>/`；会话数据库在其中的 `user/chat_history.db`。网页切换工作区时仍在该用户之内；本地身份记录只保存稳定 uid，不复制昵称、不分配密码、不提升首位用户。
- 每个会话拥有独立 id、标题、消息分支、模型引用和偏好。新建、重命名、搜索、删除/恢复均使用上游持久化接口。
- 每回合拥有 turn id、单调递增事件序号；刷新或掉线后按最后序号重放。提交带 client_submission_id，重试能识别同一条消息，避免重复保存或重复发起。
- 用户关闭网页后，已受理任务仍可结束并保存。进程重启后保留消息与事件；正在生成但未结束的回合标记可重试的中断，**不会自动重放付费调用**。
- SQLite 启用 WAL 和 busy_timeout。单个异步后端同时服务多用户、多标签页和不同会话；同一会话的运行中回合由上游协调器控制。
- 当前固定一个进程、一个服务副本。启动时以数据卷文件锁拒绝第二个内存协调器；Dokploy 更新必须 stop-first。横向扩容需要先改成 Redis 协调，不能直接把副本数调到 2。
- 账号切换时重新加载页面，避免旧账号的客户端缓存和 WebSocket 留在当前页。恢复草稿继续使用上游按 principal 隔离的机制。

## 网页边界

关闭 CLI、exec、MCP、子 agent、机器人/Partners、设备配对和厂商 OAuth。后端路由、工具权限、子 agent 注册表以及 TurnRequest 均独立限制，不能只靠隐藏菜单。普通用户无法访问管理接口；统一账号和 one-api 控制台负责身份与额度管理。

## Dokploy 首次填写

| 配置项 | 值 |
|---|---|
| GitHub | `momorain-tech/DeepTutor`，分支 `main` |
| Build Type | Dockerfile |
| Docker File | `Dockerfile.momorain` |
| Docker Context Path | `.` |
| Container Port | `3000` |
| Domain Host / Path | `momorain.com` / `/deeptutor` |
| HTTPS | 开启，复用 Let's Encrypt |
| Strip Path | **关闭** |
| Auto Deploy | **关闭**，先发布前端产物，再手动 Deploy |
| Replicas | **1** |
| Update order | **stop-first** |
| Volume | 命名卷 `deeptutor-data` → `/app/data` |

环境变量只需按需覆盖（默认已经可用，无任何厂商 key）：

```text
MOMORAIN_ENABLED=true
MOMORAIN_PUBLIC_ORIGIN=https://momorain.com
MOMORAIN_SESSION_URL=https://momorain.com/api/auth/session
MOMORAIN_PROVISION_URL=https://momorain.com/one-api/api/momorain/provision
```

服务器内网可替换后两个 URL，但务必包含对应原始路径。构建期的 `/deeptutor` 前缀和网页模式已入库于 `web/.env.production`，不依赖手填 build args。

## 独立主机版：deptutur.momorain.com（PR D，2026-11-27，本地开发，未上线）

同一份代码的第二种形态：根路径 + 自己的主机名 + 自己的会话。**现有 `/deeptutor` 版保持不变，用于回退**；
两种形态的前端产物 tag 不同（`frontend-version.txt` / `frontend-version-root.txt`），互不覆盖。

为什么要换会话：新的中央会话 Cookie `__Host-momorain_session` 只发给 momorain.com，到了 deptutur 主机上浏览器根本不带。
所以 DeepTutor 用授权码 + PKCE 从主域换一个**挂在中央会话下面**的子会话（协议见 user-login `docs/server-session.md` 第 7 节），
写进本主机的 `__Host-deeptutor_session`（Secure、HttpOnly、无 Domain）。每个请求都向 user-login 内网核对，
中央退出 / 退出全部设备 / 封禁后下一个请求就 401；已连着的 WebSocket 每收到一条新指令都重新核对，失效即关闭（4401；依赖故障 1013）。
写请求要求精确 Origin + `X-CSRF-Token`（HMAC 派生自本主机会话，页面从 `/api/auth/status` 的 `csrf_token` 读）。
模型调用走 one-api 的**委托授权**（评审阻塞项一）：后端拿子会话调 `POST /api/momorain/provision/delegated` 只取模型、额度这些元数据，
**拿不到任何 Key**；每次调模型时用现拼的 `mdg1.<委托凭证>.<子会话>` 作为 Bearer，one-api 网关每一次都回 user-login 核对会话——
退出、退出全部设备、封禁、只退出 DeepTutor 之后，同一串凭证下一次调用就 401，不会再产生账单。
计费落在同一用户的 one-api 账号，日志里的令牌名是 `momorain-delegated:deptutur`。
重连重发同一 `client_submission_id` 时，上游的回合去重会返回已接受的回合，不会重复调用模型。

| 位置 | 内容 |
|---|---|
| `deeptutor/momorain/host.py` | 模式开关、启动自检、Cookie、CSRF、state 签名、换码 / introspect / revoke / 委托 provision |
| `deeptutor/momorain/middleware.py` | host 模式的 `/api/momorain/{login,callback,logout,session}`、Origin + CSRF、WS 每条指令重新核对 |
| `deeptutor/momorain/access.py` | `authenticate` / `_fetch_provision` 按模式分派；shared 路径未改 |
| `web/lib/momorain-host.ts` | 前端模式、CSRF 内存存放、登录地址、退出 |
| `deploy/momorain/nginx-root.conf` | 根路径版 nginx：`/(api|ws|files|outputs)` 原样转 FastAPI，其余给 Next |
| `Dockerfile.momorain` | Build Arg `DEEPTUTOR_WEB_VARIANT=subpath|root` 选前端产物和 nginx 配置 |
| `.github/workflows/momorain-frontend.yml` | 输入 `variant`；root 用 `.env.production.local` 覆盖为空前缀 + host 模式，并按构建配置做守卫 |
| `tests/momorain/test_host_session.py`、`tests/momorain/test_central_session.py`、`web/tests/momorain-host.spec.ts` | host 模式后端 30 项、central 模式 16 项、前端 9 项 |

### 首次部署时在 Dokploy 上填写（新建一个应用，不要改原来的 /deeptutor 应用）

| 配置项 | 值 |
|---|---|
| Build Type / Docker File / Context | Dockerfile / `Dockerfile.momorain` / `.` |
| Build Args | `DEEPTUTOR_WEB_VARIANT=root` |
| Domain Host / Path | `deptutur.momorain.com` / `/`，HTTPS 开启，**Strip Path 关闭** |
| Container Port | `3000` |
| Replicas / Update order | 1 / stop-first |
| Volume | 试跑用**新的空卷**；切换正式数据时见下方顺序，同一卷同一时间只能有一个实例写入 |

```text
MOMORAIN_ENABLED=true
MOMORAIN_AUTH_MODE=host
MOMORAIN_PUBLIC_ORIGIN=https://deptutur.momorain.com
MOMORAIN_CLIENT_ID=deptutur
MOMORAIN_CLIENT_TOKEN=<openssl rand -base64 32；SHA-256 登记到 user-login OAUTH_CLIENTS>
MOMORAIN_AUTHORIZE_URL=https://momorain.com/api/auth/oauth/authorize
MOMORAIN_OAUTH_URL=http://<user-login 服务名>:<INTERNAL_PORT>
MOMORAIN_DELEGATED_PROVISION_URL=http://<one-api 服务名>:3000/one-api/api/momorain/provision/delegated
MOMORAIN_DELEGATE_TOKEN=<另一个随机值，≥32 字符且不含 "."；SHA-256 登记到 one-api MOMORAIN_DELEGATE_CLIENTS>
MOMORAIN_CSRF_KEY=<openssl rand -base64 32>
```

one-api 侧登记（`models` 必填，只写 DeepTutor 真正要用的对话模型和向量模型）：
`MOMORAIN_DELEGATE_CLIENTS=[{"clientId":"deptutur","tokenSha256":"<hex>","models":["<对话模型>","bge-m3"]}]`。

缺任何一项，FastAPI 启动即失败（容器不健康），不会带着半套配置对外服务。user-login 侧：`OAUTH_CLIENTS` 登记
`{"clientId":"deptutur","redirectUri":"https://deptutur.momorain.com/api/momorain/callback"}`，one-api 的 `INTERNAL_AUTH_CLIENTS` 条目加 `introspect` 模式。
这些都依赖 user-login 切到 server 模式，所以**只能在中央切换窗口之后**接公网；之前只能本机或 SSH 转发试跑。

### 切换顺序（需求文档第 4 节）

1. 先用空卷 + 测试账号在独立应用上验收：首页/深层页面/静态资源、登录交接、HTTP、WS 对话与重连、注销、重启后数据。
2. 中央 server 模式切换、旧 `Domain=.momorain.com` Cookie 清退完成后，才绑定 deptutur 公网域名。
3. 切正式数据：先停原 `/deeptutor` 服务并做 SQLite online backup，再把 `deeptutor-data` 挂给新应用（同一时间只一个写入实例；卷锁也会拒绝第二个）。
   用户目录按 momorain userId 存放，两种形态下 userId 相同，旧会话和资料原样可读。
4. 最后才把 `/deeptutor` 旧址改成跳转。回退时停止新应用，按下方步骤将卷挂回 `/deeptutor` 并部署已验收的 `central` 模式镜像。

### 回退目标：支持中央新会话的 `/deeptutor` 镜像（评审阻塞项二）

中央一切到 `SESSION_MODE=server`，旧父域 `session` Cookie 就没了，**现在线上的 `/deeptutor` 镜像（shared 模式）登录不了**。
所以回退目标不是"原来那个镜像"，而是同一份代码的 `MOMORAIN_AUTH_MODE=central`：

- 仍是子路径版（Build Arg 不填 / `DEEPTUTOR_WEB_VARIANT=subpath`），前端产物 `momorain-web-20261127-1`（`frontend-version.txt`）。
  这个前端在运行时自己判断中央模式（问主域 `/api/auth/csrf`：404=legacy，200=server，legacy 的结论只信 60 秒），
  所以**同一个镜像**在 legacy 中央下跑 `shared`、在 server 中央下跑 `central`，只改环境变量。
- 读 `__Host-momorain_session`（同名出现两次就都不信），每个请求交给 user-login 内网 `/internal/auth/check`：
  读请求和 WS 用 read 模式；写请求要求精确 Origin（`https://momorain.com`，缺了也拒绝）并把 `X-CSRF-Token` 原样交给中央按 write 模式判断，
  CSRF 不对回 `403 {"code":"csrf_invalid"}`，前端重新取一次再重发（这个 403 在进路由之前返回，重发不会做两次）。
  已连着的 WS 每条新指令都重新核对，失效关闭 4401。
- 模型同样走委托授权，调用方是单独登记的 `deeptutor-path`（`session=central`），账单令牌名 `momorain-delegated:deeptutor-path`。
  用户 ID、`data/users/<userId>` 存储目录、额度都和独立主机版相同，同一份卷两边都能读。

**在原 `/deeptutor` 应用的 Environment 页改成**（Domain、Volume、Build Args 都不动）：

```text
MOMORAIN_ENABLED=true
MOMORAIN_AUTH_MODE=central
MOMORAIN_PUBLIC_ORIGIN=https://momorain.com
SESSION_AUTH_CHECK_URL=http://<user-login 服务名>:<INTERNAL_PORT>/internal/auth/check
AUTH_SERVICE_TOKEN=<openssl rand -base64 32；SHA-256 登记到 user-login INTERNAL_AUTH_CLIENTS>
MOMORAIN_DELEGATED_PROVISION_URL=http://<one-api 服务名>:3000/one-api/api/momorain/provision/delegated
MOMORAIN_DELEGATE_TOKEN=<又一个随机值，≥32 字符不含 "."；不能和 AUTH_SERVICE_TOKEN 相同>
```

user-login `INTERNAL_AUTH_CLIENTS` 加 `{"name":"deeptutor","tokenSha256":"<hex>","origins":["https://momorain.com"],"modes":["read","write"]}`；
one-api `MOMORAIN_DELEGATE_CLIENTS` 加 `{"clientId":"deeptutor-path","tokenSha256":"<hex>","session":"central","models":[…]}`。
缺任何一项 FastAPI 启动即失败。

**回退演练**（用生产数据结构的备份副本，全程保持中央 `SESSION_MODE=server`）：

1. 停独立主机应用（stop-first，确认 `docker service ps` 里没有运行中的任务），对卷做 SQLite online backup；
2. 把卷挂回原 `/deeptutor` 应用，按上面改环境变量后部署；同一卷同一时间只有一个写入实例（卷锁也会拒绝第二个）；
3. 两个测试账号分别登录：读原有资料和历史会话、完成一次模型调用并在 one-api 日志核对令牌名和扣费、互相读对方会话应 404、
   WS 断开重连重发不重复扣费、主站退出后旧页面的下一条指令被关闭；
4. 记录：部署的镜像 commit、前端 tag、卷名、切换前后的备份文件名。

### 日志里不留登录凭证（同批修复）

- 容器内：uvicorn 用 `--no-access-log`（`supervisord.conf`），访问日志改由 nginx 记，格式 `redacted` 只有
  方法、`$uri`（不含查询串）、状态、字节数、耗时，所以 `/api/momorain/callback?code=…&state=…` 只会留下路径。
- 故障路径（复审修复 11-28）：nginx 的 error_log 格式改不了，上游连不上、超时、提前断开时会以 error 级别写出完整请求行
  `request: "GET /api/momorain/callback?code=…&state=…"`。所以回调单独一个精确匹配的 location，这一处
  `error_log /dev/null emerg`（请求处理不会产生 emerg 级日志）。其余接口的错误日志照常；回调出错时排查看
  access_log 的状态和 `urt`，以及应用日志（换码失败只记结论，不记码，`tests/momorain/test_host_session.py::test_callback_failures_do_not_log_secrets`）。
  uvicorn 的 "Exception in ASGI application" 只有调用栈、不带 URL；回调响应带 `Referrer-Policy: no-referrer`，下一页的 Referer 里也没有码。
- user-login：访问日志不再用 `gin.Default()`，同样只记路径（`routers/accesslog.go`），authorize 的 `state` 和微信回调的授权码不进日志。
  panic 恢复也换掉了 `gin.Recovery()`（`routers/recovery.go`）：gin 自带的在调试模式和客户端断开时会把请求行和整份请求头（含 Cookie）打出来，
  新的只记方法、路径、错误和调用栈。公网路由和内网路由（请求体里是会话凭证）都换了。
- Traefik（Dokploy → Web Server → Traefik 的 Requests 开关）：它的访问日志 `RequestPath` 含查询串，而且无法按路径脱敏。
  **保持关闭**；需要临时打开排查时，在 `traefik.yml` 的 `accessLog` 下加
  `fields: {names: {RequestPath: drop}}`（保留状态、耗时、路由名），排查完关掉。注意 Dokploy 的开关会覆盖手改的 accessLog 配置。
  Traefik 自己的错误日志（`log.level` 默认 ERROR）不带请求 URL；**不要**把它调到 DEBUG，DEBUG 会打出请求细节。
- 隔离环境验收（正常 + 故障各一次，四处日志都看）：
  1. 正常：完整跑一次登录（DeepTutor 独立主机版 + 微信/短信各一次）。
  2. 故障：① 在隔离副本中，把回调 `location` 的 `proxy_pass` 临时指向未监听的本机端口，重新加载 nginx 后访问回调，确认返回 502。测试完恢复原配置；
     ② 回调时让 user-login 不可达（换码 503）；③ 访问 authorize 时客户端中途断开（`curl --max-time 0.01`）。
  3. 检查：`docker service logs <DeepTutor 服务> 2>&1`、`docker service logs <user-login 服务> 2>&1`、Traefik 容器日志
     （Dokploy → Web Server → Traefik → Logs）分别 `grep -E 'code=|state=|momorain_session=|session='`，都应为空；
     同时确认 nginx 访问日志里有那几次 502 / 503 的路径、状态和耗时（排查信息还在）。

### 本地验证记录（2026-11-27）

真实 user-login（server + SESSION_DEV）+ 真实 one-api（委托接口）+ 真实 DeepTutor 后端（host + MOMORAIN_HOST_DEV），两个真实手机号短信账号：
未登录跳主站登录页且 next 为 authorize 相对地址；两账号交接成功、303 后地址栏无授权码、no-referrer；身份互不相同；
回调重放 400；无 Origin / 恶意子域 / 缺 CSRF / 他人 CSRF 均 403；委托 provision 返回该用户的 one-api 账号与 key（未配渠道故 no_models）；
alice 在主站退出后 DeepTutor 身份与取凭证均 401、bob 不受影响。root 与 subpath 两种前端各构建一次：根路径首页、深层页面、静态资源 200，
`/login` 经后端到授权页；subpath 版登录仍去主域、前缀不变。真实 Chrome 草稿回归通过。
⚠️ 未验证：HTTPS 下的 `__Host-` Cookie、Docker 镜像实际构建、生产 MySQL 迁移、真实数据卷与两个线上测试账号的资料读取、真实模型调用计费。

**评审修复后的复测（2026-11-27 晚）**：真实 user-login（server）+ 真实 one-api（委托网关，SQLite，渠道指向本机假上游并配了价格）+
真实 DeepTutor + 真实 WS 回合，多个短信账号：
- host：alice、bob 各一个回合，各扣 2 次 × 180（与渠道价一致），日志令牌名 `momorain-delegated:deptutur`、用户各自分开；委托 provision 无 Key。
- 记录 alice 退出前的 `mdg1.…` 凭证：退出前直调 200；中央退出后对话、向量都 401 `session_invalid`，DeepTutor 发起回合被拒，**新增账单 0、上游调用 0**；
  bob 照常可用，拿去调图片接口 403 `capability_denied`。退出全部设备、只退出 DeepTutor（中央会话仍 200）、封禁（epoch+状态）后同样 401。
- user-login 停掉：网关 503 `auth_unavailable`、DeepTutor 取凭证 503、回合被拒、上游 0 调用；恢复后同一凭证恢复可用。
- WS 重发同一 `client_submission_id`：返回同一回合，上游 0 新调用。
- 回退：停 host 实例后在**同一数据目录**起 central：alice、bob 的 userId 与 host 下相同，各自看到原来的历史会话，读对方会话 404；
  写请求 无 Origin / 恶意子域 403、缺 CSRF / 他人 CSRF 403 `csrf_invalid`、正确 200；回合计费令牌 `momorain-delegated:deeptutor-path`；
  重发不重复扣费；已连着的 WS 中途中央退出，下一条指令连接以 4401 关闭、上游 0 调用；退出前的 central 委托凭证 401。
- 日志：完整登录后 user-login / one-api / DeepTutor 日志里 `state=`、`code=`、子会话、中央会话均 0 处（修复前 user-login 的 authorize 行带 `state`）。
  本机没有 nginx 和 Docker，nginx 的 `redacted` 日志格式未实际跑过。

容器内 nginx 监听 3000，Next 监听 127.0.0.1:3001，FastAPI 监听 127.0.0.1:8001。nginx 保留页面前缀，只对内部 API / WS 转发剥一次 `/deeptutor`，关闭上传和流式响应缓冲。前端在 `.github/workflows/momorain-frontend.yml` 中由 GitHub Actions 进行类型检查、路径测试和构建，再发布 Linux x64 压缩包及 SHA256。服务器 Dockerfile 只下载 `deploy/momorain/frontend-version.txt` 指定的版本并验校验值，完全不在生产机器编译 Next。Python 使用 `requirements/momorain-linux.lock`，不在服务器重复解析整棵依赖图。阶段之间串行，运行内存限制不等于 Docker 构建限制，仍不要同时启动多个首次构建。

每次修改 web，先修改前端版本文件为新值、推送，再运行 `momorain 网页构建` workflow；成功后才在 Dokploy 部署。版本产物不可覆盖，方便回滚到一致的前端。

Dockerfile 使用国内 npm、pip、apt 源；前端使用本机字体，不访问 Google Fonts。

健康检查：API `/health/ready`。未登录请求 `/deeptutor/api/sessions` 应为 401，`/deeptutor/api/auth/status` 应为 enabled=true/authenticated=false，`/deeptutor/api/modules` 应为 200。禁止功能应为 404。无痕窗口打开 `/deeptutor/chat` 应停在页面上（不跳登录），点发送才弹登录说明。聊天和知识库操作还需要一个真实已登录且 provision ready 的账号。

## 备份与恢复

只备份数据库主文件会漏掉 WAL 中的最新消息。`/app/backup.py` 使用 SQLite online backup，包含各用户数据库和非数据库文件：

```sh
python /app/backup.py /backups/deeptutor-20261102
```

`/backups` 应另挂卷；备份目录必须在 `/app/data` 之外。需要同一时刻一致的附件与数据库快照时，先停服务，再备份整个数据卷。恢复时停服务、恢复整个 data 树、保持目录权限，再启动一个副本。

## 本地验收

```sh
.venv-web/bin/python -m pytest tests/momorain tests/api/test_unified_ws_protocol.py tests/api/test_session_search.py -q
cd web && npx vitest run tests/momorain-base-path.spec.ts tests/momorain-guest.spec.ts
npm run build
```

完整本机协议验收（先运行本机 API、前端和模拟服务）：

```sh
.venv-web/bin/python tests/momorain/smoke_check.py
```

覆盖两个账号、三个并发会话、重复提交去重、历史保存、跨账号 404 和 after_seq 增量回放；模型调用使用本机模拟 key。

`tests/momorain/smoke_server.py` 是仅监听 127.0.0.1 的模拟账号/模型网关，用于全流程检查，不连接真实付费服务、不用于部署。正式镜像不包含 tests 目录。

固定依赖更新命令（在开发机执行）：

```sh
uv pip compile requirements/full.txt --python-version 3.12 --python-platform x86_64-unknown-linux-gnu --index-url https://pypi.tuna.tsinghua.edu.cn/simple -o requirements/momorain-linux.lock
```

## 官方课程

课程包随后端代码一起发布，放在 `deeptutor/learning/courses/catalog/`；格式、接口、撤下与撤题操作见
`deeptutor/learning/courses/CONTRACT.md`。

- 发布前：`python -m deeptutor.learning.courses validate`（CI 同样会跑），新发布的版本用 `lock` 写入哈希。
- 不需要新的环境变量或数据卷；选课数据存在现有 `deeptutor-data` 卷的学习库里，`backup.py` 已覆盖。
- 访客能读 `/api/courses`、`/api/courses/<id>`、`/api/courses/<id>/preview`，其余课程接口要登录。
- 浏览、加入、阅读、客观题都不调用模型；只有学员主动发起的辅导和开放题评分会按用户计费。
- 本机联调：`DEEPTUTOR_COURSES_DIR=tests/fixtures/courses/catalog` 指向虚构的模拟课程。

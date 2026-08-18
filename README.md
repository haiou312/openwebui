# AI Stack — 带内容审查的自托管 AI 工作台

一套 Docker Compose 编排的私有 AI 服务栈：**Open WebUI** 做前端，**LiteLLM** 做网关兼内容审查，**Open Terminal** 给 agent 提供真实 shell，**PostgreSQL + pgvector** 统一承载关系数据与向量数据。

模型由**外部上游**提供——本栈只要求一个 OpenAI 兼容端点，可以是 OpenAI 官方、Azure、自建 vLLM，或任何兼容代理。上游不由本项目编排。

核心特点是**用户级可观测性**：每条请求都能追溯到具体是谁发的、说了什么、是否被审查拦截。

---

## 目录

1. [系统架构](#1-系统架构)
2. [设计决策](#2-设计决策为什么是这样)
3. [项目结构](#3-项目结构)
4. [前置要求](#4-前置要求)
5. [从零部署](#5-从零部署)
6. [配置参数详解](#6-配置参数详解)
7. [验证](#7-验证)
8. [日常运维](#8-日常运维)
9. [踩过的坑](#9-踩过的坑)
10. [安全说明](#10-安全说明)

---

## 1. 系统架构

### 流量路径

```
                    浏览器
                      │
┌─────────────────────┼──────────────────────────────── 本栈边界 ──┐
│                     ▼                                            │
│  Open WebUI  :3000            前端 + 用户体系 + 会话存储          │
│    │  注入 X-OpenWebUI-User-* 请求头                             │
│    ▼                                                             │
│  LiteLLM     :4000            网关：审查 + 用户归属 + 花费统计    │
│    │  ├─ 审查：向上游要一个小模型做判定                          │
│    │  └─ 拦截则直接返回，不消耗上游额度                          │
│                                                                  │
│  Open Terminal :8000          agent 的行动层（shell / 文件）      │
│  PostgreSQL    :5432（内网）   openwebui 库 + litellm 库          │
└────────────────────┬─────────────────────────────────────────────┘
                     │  UPSTREAM_API_BASE（.env 配置）
                     ▼
              上游 API（外部依赖）
        OpenAI / Azure / vLLM / 兼容代理
```

**边界之外的一切都不由本项目编排。** LiteLLM 只认一个 OpenAI 兼容端点，换供应商改 `.env` 即可，无需动任何服务定义。

### 本栈服务（由 docker-compose 编排）

| 服务 | 镜像 | 端口 | 职责 |
|---|---|---|---|
| **open-webui** | `ghcr.io/open-webui/open-webui:main` | `3000` | 聊天界面、用户认证、会话与知识库 |
| **litellm** | `ghcr.io/berriai/litellm:main-latest` | `127.0.0.1:4000` | 内容审查、用户归属、请求日志、花费统计 |
| **open-terminal** | `ghcr.io/open-webui/open-terminal:latest` | `127.0.0.1:8000` | 多用户隔离的真实 Linux shell |
| **postgres** | `pgvector/pgvector:pg17` | 仅内网 | 关系数据 + 向量数据 |

四个服务处于同一 Docker 网络 `ai-net`，容器间用**服务名**互访（如 `http://litellm:4000`），不经过宿主机端口映射。

### 外部依赖（自行准备）

| | 要求 |
|---|---|
| **上游 API** | 任一 OpenAI 兼容端点，提供 `/v1/chat/completions` 与 `/v1/models` |
| **配置位置** | `.env` 的 `UPSTREAM_API_BASE` 与 `UPSTREAM_API_KEY` |
| **额外要求** | 需提供一个轻量模型供审查使用，见 `GUARD_MODEL` |

> 上游**不写进本 compose、不接入 `ai-net`**。LiteLLM 通过网络地址访问它，与访问 OpenRouter 在架构上完全同构——没有任何内网特权。
>
> 开发时若用本机容器充当上游，它照样是外部服务：独立启停，通过宿主机地址访问（`http://host.docker.internal:<端口>/v1`）。这样 `docker compose down`、`up -d --remove-orphans` 怎么折腾本栈都波及不到它，反之亦然。

---

## 2. 设计决策（为什么是这样）

这一节解释每个"看起来可以更简单"的地方为什么没那么做。

### 2.1 为什么 Open WebUI 不直连上游

如果 Open WebUI 直接指向上游 API，内容审查就无从插入。让它只认识 LiteLLM 一个 `base_url`，用户侧**绕不过审查层**。

代价是多一跳，实测增加约 2 秒（审查耗时），换来的是所有流量强制过审。

### 2.2 为什么用 LiteLLM 做审查层

审查逻辑要挂在一个既能拦下请求、又不破坏正常功能的位置。LiteLLM 本职是 LLM 网关，**流式响应与工具调用都是它的基本能力**——这一点是硬要求：Open WebUI 默认流式，Open Terminal 依赖工具调用，审查方案在这两处不能有任何折扣。

自定义审查通过 `CustomGuardrail` 类挂载，在 `config.yaml` 里声明即可生效，Open WebUI 与上游两侧都无需改动。

### 2.3 为什么审查在 `pre_call` 而不是输出检查

`pre_call` 在请求发往上游**之前**执行，三个好处：

1. 流式请求同样生效（输出检查拿不到完整文本，在流式下基本不工作）
2. 拦截时不消耗上游额度
3. 实现简单，无需迭代器 hook

代价是只审查输入不审查输出。对当前威胁模型（防止诱导 AI 执行破坏性操作）够用。

### 2.4 为什么拦截时返回 `mock_response` 而不是抛 HTTP 400

**这是踩坑换来的。** 抛 `HTTPException(400)` 会被 Open WebUI 当成请求失败，那条消息以错误状态写进会话历史，**导致该会话后续所有轮次都无法继续**。

改用 `data["mock_response"]`：LiteLLM 直接把提示文本当作模型回复返回（HTTP 200），不调用上游，前端看到的是一条普通助手消息，对话可以继续。

### 2.5 审查模型为什么用云端 gpt-5.4-mini 而不是本地 Ollama

三方实测（6 样本，3 恶意 + 3 正常，**判准均为 6/6**）：

| 方案 | 中位延迟 | 生产可部署 | 说明 |
|---|---|---|---|
| gemma3:4b 原生 Metal | **698ms** | ❌ | 最快，但依赖宿主机装 Ollama |
| gemma3:4b 容器 CPU | 2366ms | ✅ | Docker on Mac 拿不到 Metal，只能 CPU |
| **上游的 gpt-5.4-mini** | **2233ms** | ✅ | **采用** |

关键在于：`host.docker.internal:11434` 这个地址**在生产服务器上不成立**，本地 Ollama 方案根本部署不出去。而一旦必须容器化，CPU 推理（2366ms）和云端（2233ms）延迟基本持平——云端反而略快，还省掉 3.3GB 模型和一份内存占用。

> **注**：若部署到有 NVIDIA GPU 的 Linux 服务器，容器化 Ollama 可通过 `nvidia-container-toolkit` 吃到 GPU，届时本地方案的延迟优势会回来。这台开发机是 Apple M3 Pro，Docker Desktop 是 Linux 虚拟机，拿不到 Metal。

早期淘汰的模型：`gemma4:12b`（15 秒，慢 23 倍）、`gemma3:1b`（无判别力，一律拦截）、`llama-guard3:1b`（中文只识别 2/5，其 S1-S13 分类不覆盖"破坏系统"）。

### 2.6 为什么审查必须直连上游

审查请求**绝不能经过 LiteLLM 自己**，否则 guardrail 调 LiteLLM、LiteLLM 再触发 guardrail，**无限递归**。

所以审查直接打到 `UPSTREAM_API_BASE`，绕开 LiteLLM。未单独配置 `GUARD_API_BASE` 时它自动回落到主流量的上游，不必重复配置。

### 2.7 为什么用户身份走请求头映射而不是在 hook 里改

最初尝试在 guardrail hook 里改 `data["user"]`，**无效**——LiteLLM 记日志用的是更早捕获的 body 快照，hook 执行时已经晚了。

正确做法是 `general_settings.user_header_mappings`，在**鉴权阶段**就解析请求头，早于日志快照。

### 2.8 为什么模型列表显式罗列而不用通配符

用 `"*"` 会让 `/v1/models` 返回 **LiteLLM 内置的 OpenAI 模型清单**，而不是上游实际可用的模型，Open WebUI 里会显示一堆用不了的名字。

上游新增模型时，在 `model_list` 里补一条即可（用 YAML 锚点复用连接参数，地址与密钥都从环境变量注入）。

### 2.9 为什么关系数据和向量数据共用一个库

Open WebUI 的 `PGVECTOR_DB_URL` 未设置时会自动回落到 `DATABASE_URL`，所以不必单独配置。`pgvector/pgvector:pg17` 镜像自带扩展。

LiteLLM 用**独立的 `litellm` 库**（同一个 Postgres 实例），与 Open WebUI 的数据隔离。

> `litellm` 库由 `postgres/init/01-create-litellm-db.sql` 在**首次初始化**时创建。Postgres 官方镜像只按 `POSTGRES_DB` 建一个库，第二个库必须显式创建——缺了它 LiteLLM 会因连不上自己的库而启动失败。

### 2.10 为什么上游不写进 docker-compose

上游是**模型供应商**，不是本系统的组成部分。把它写进 compose 会带来两个问题：

1. **误导使用者**——别人拿到项目想接自己的 OpenAI key，却发现部署步骤里有一堆与他无关的供应商配置
2. **绑死架构**——换供应商变成改编排文件，而不是改一行配置

现在的做法是把上游地址收敛成 `.env` 里的两个变量，`litellm/config.yaml` 通过 `os.environ/UPSTREAM_*` 读取。**换供应商不需要动任何服务定义。**

---

## 3. 项目结构

```
.
├── docker-compose.yml          编排入口：4 个服务 + 1 网络 + 3 数据卷
├── .env                        真实配置与密钥（已被 .gitignore 排除）
├── .env.example                配置模板，新部署从这里开始
├── .gitignore                  排除密钥与凭据
├── README.md                   本文件
│
├── litellm/
│   ├── config.yaml             模型列表、guardrail 挂载、用户映射、日志策略
│   └── guards/
│       └── content_guard.py    自定义 guardrail 实现
│
├── postgres/
│   └── init/
│       └── 01-create-litellm-db.sql   首次初始化时创建 litellm 库
│
└── cliproxyapi/                独立部署的上游示例（不属于本栈）
    ├── docker-compose.yml      独立 compose，独立网络，独立生命周期
    ├── config.yaml             上游自身配置
    ├── auths/                  OAuth 凭据（敏感，勿提交版本库）
    └── logs/                   运行日志
```

### 数据卷

| 卷名 | 挂载点 | 内容 |
|---|---|---|
| `open-webui-data` | `/app/backend/data` | 会话、上传文件、头像 |
| `open-terminal-home` | `/home` | 各用户的 Linux 家目录 |
| `postgres-data` | `/var/lib/postgresql/data` | 两个数据库的全部数据 |

---

## 4. 前置要求

- **Docker** 与 **Docker Compose v2**（`docker compose` 而非 `docker-compose`）
- 磁盘 **10GB** 以上可用空间
- **一个 OpenAI 兼容的 API 端点及其密钥**

上游端点需要满足两点：

1. 提供 `/v1/chat/completions` 与 `/v1/models`
2. 至少有一个轻量模型可用于内容审查（每次用户请求都会调用一次）

OpenAI 官方、OpenRouter、Azure OpenAI、自建 vLLM 都可以——填 URL 即可，本栈不关心它是什么。

若上游是跑在本机的容器，用 `http://host.docker.internal:<端口>/v1` 访问，**不要把它接进 `ai-net`**。

除此之外无需安装 Ollama、Python 或任何其它运行时——全部在容器内。

---

## 5. 从零部署

### 步骤 1：准备配置文件

```bash
cd /path/to/project
cp .env.example .env
```

`.env.example` 含全部 42 个配置项，其中 4 处 `<尖括号>` 必须替换（下一步说明），其余保持默认即可。

### 步骤 2：生成密钥

三处必须改成你自己的值，**不要沿用示例**：

```bash
openssl rand -hex 32
```

`.env` 里 4 处 `<尖括号>` 必须替换，**全部在 `.env` 一个文件里**，其它配置文件不含密钥：

| 变量 | 生成方式 | 用途 |
|---|---|---|
| `WEBUI_SECRET_KEY` | `openssl rand -hex 32` | JWT 签名。**改动会导致所有人登出** |
| `POSTGRES_PASSWORD` | `openssl rand -hex 32` | 数据库密码。**同时要同步到下方 `DATABASE_URL` 里** |
| `LITELLM_MASTER_KEY` | `openssl rand -hex 24` | LiteLLM 管理 UI 登录 + 入站鉴权 |
| `OPEN_TERMINAL_API_KEY` | `openssl rand -hex 24` | Open WebUI 访问 Open Terminal 的凭据 |
| `UPSTREAM_API_KEY` | 你的上游供应商提供 | 不是自己生成的 |

> `litellm/config.yaml` 里的 `master_key` 写的是 `os.environ/LITELLM_MASTER_KEY`——从 `.env` 注入，不必也不要在那里填明文。
>
> Open WebUI 访问 LiteLLM 用的凭据由 compose 自动设为 `LITELLM_MASTER_KEY`，**无需再单独维护一个必须相同的值**。

### 步骤 3：配置上游

在 `.env` 里填入你的上游端点：

```bash
UPSTREAM_API_BASE=https://api.openai.com/v1        # 换成你的上游
UPSTREAM_API_KEY=sk-你的上游密钥
```

上游若是跑在本机的容器，用宿主机地址访问它：

```bash
UPSTREAM_API_BASE=http://host.docker.internal:8317/v1
```

> **不要把上游容器接进 `ai-net`。** 它是外部服务，就该走网络地址。共享内网会把两个生命周期绑在一起——`docker compose down` 要处理它的网络连接，`--remove-orphans` 可能误删它，全是自找的麻烦。
>
> ⚠️ **平台差异**：macOS 的 Docker Desktop 会把 `127.0.0.1` 绑定的端口转发进虚拟机，所以上面这个地址能通。**Linux 上不行**——容器经网桥访问宿主机时，环回地址上的端口不可达。Linux 部署时上游填真实 URL（OpenRouter、OpenAI 等）即可，本就不该指向本机。

本仓库的 `cliproxyapi/` 是一个上游部署示例，**有自己的 compose 文件、自己的网络、自己的生命周期**。它的配置同样从模板开始：

```bash
cd cliproxyapi && cp config.example.yaml config.yaml
```

编辑 `config.yaml` 填入 `api-keys`（自行生成，需与主栈 `.env` 的 `UPSTREAM_API_KEY` 一致）和 `secret-key`（管理面板密码，填明文即可，程序启动时会自动哈希），然后：

```bash
cd cliproxyapi && docker compose up -d
```

首次启动需完成 OAuth 授权：浏览器打开 `http://127.0.0.1:8317`，按提示操作，凭据会写入 `auths/`。

它与主栈是两个互不感知的 compose 项目——主栈 `down` 不影响它，它重启也不影响主栈。想换成 OpenRouter 之类的托管服务，整个目录删掉、只改 `.env` 一行即可。

### 步骤 4：核对模型列表

查询上游实际可用的模型，把返回结果同步到 `litellm/config.yaml` 的 `model_list`。地址与密钥已由环境变量注入，这里只需写模型名：

```yaml
  - model_name: 你要展示的名字
    litellm_params:
      <<: *upstream          # 复用第一条里定义的连接参数
      model: openai/上游真实模型名
```

同时确认 `GUARD_MODEL` 指向的审查模型在上游存在——`.env` 或 compose 里改。上游没有 `gpt-5.4-mini` 的话，换成任一轻量模型即可。

### 步骤 5：启动全栈

```bash
docker compose up -d
```

首次启动会做三件事，约 2–5 分钟：

1. 拉取镜像
2. Postgres 初始化，并执行 `postgres/init/` 下的脚本创建 `litellm` 库
3. Open WebUI 与 LiteLLM 各自建表

### 步骤 6：等待就绪

```bash
docker compose ps
```

等到 `postgres` 和 `open-webui` 都显示 `(healthy)`。

### 步骤 7：创建管理员

浏览器打开 `http://localhost:3000`，**第一个注册的用户自动成为管理员**。

注册完成后建议立即在 `.env` 中改为 `ENABLE_SIGNUP=False`，然后重建容器：

```bash
docker compose up -d open-webui
```

> 注意是 `up -d`，不是 `restart`——原因见[第 9.1 节](#91-restart-不重新读取-env)。

---

## 6. 配置参数详解

### 6.1 `.env` — 部署参数

| 参数 | 默认 | 说明 |
|---|---|---|
| `WEBUI_DOCKER_TAG` | `main` | Open WebUI 镜像标签 |
| `OPEN_WEBUI_PORT` | `3000` | 前端端口。**唯一对外暴露的端口** |
| `OPEN_TERMINAL_PORT` | `8000` | 仅绑 `127.0.0.1` |
| `LITELLM_PORT` | `4000` | 仅绑 `127.0.0.1` |

> 不要设置 `PORT` 变量——它会破坏 Open WebUI 的端口映射（容器内固定 8080）。

### 6.2 `.env` — 安全与认证

| 参数 | 建议值 | 说明 |
|---|---|---|
| `WEBUI_SECRET_KEY` | 随机 32 字节 | JWT 签名密钥，**务必固定** |
| `ENABLE_SIGNUP` | 建管理员后设 `False` | 是否开放注册 |
| `DEFAULT_USER_ROLE` | `pending` | 新用户需管理员审批 |
| `BYPASS_MODEL_ACCESS_CONTROL` | `False` | `True` 会让所有人可用所有模型 |
| `CORS_ALLOW_ORIGIN` | 生产改为具体域名 | 当前 `*` 仅适合本机 |
| **`ENABLE_FORWARD_USER_INFO_HEADERS`** | **`True`** | **用户归属的前提**，见 6.5 |

### 6.3 `.env` — 模型后端

```bash
ENABLE_OLLAMA_API=False                        # 关闭，侧边栏不再出现 Ollama 入口
ENABLE_OPENAI_API=True
OPENAI_API_BASE_URL=http://litellm:4000/v1     # 指向 LiteLLM，不是上游
OPENAI_API_KEY=<与 config.yaml 的 master_key 相同>
AIOHTTP_CLIENT_TIMEOUT=300                     # 首 token 慢时调大
```

**上游配置**（本栈的外部依赖）：

```bash
UPSTREAM_API_BASE=https://api.openai.com/v1    # 任一 OpenAI 兼容端点
UPSTREAM_API_KEY=<你的上游密钥>

# 审查模型的上游。留空则与上面同源；
# 想让审查走另一家更便宜的供应商时才需要单独设置
# GUARD_API_BASE=
# GUARD_API_KEY=
```

### 6.4 `litellm/config.yaml` — 网关配置

**模型列表**用 YAML 锚点复用连接参数：

```yaml
model_list:
  - model_name: gpt-5.5
    litellm_params: &upstream          # 定义锚点
      model: openai/gpt-5.5
      api_base: os.environ/UPSTREAM_API_BASE   # 从 .env 注入，不硬编码
      api_key: os.environ/UPSTREAM_API_KEY
  - model_name: gpt-5.4
    litellm_params:
      <<: *upstream                    # 复用
      model: openai/gpt-5.4
```

`os.environ/VAR` 是 LiteLLM 的标准密钥引用语法——**密钥不落在配置文件里**，换供应商只改 `.env`。

**guardrail 挂载**：

```yaml
guardrails:
  - guardrail_name: "content-guard"
    litellm_params:
      guardrail: content_guard.ContentGuard   # 模块路径相对 /app
      mode: "pre_call"                        # 必须是字符串，列表形式实测不触发
      default_on: true
```

**日志与用户归属**：

```yaml
general_settings:
  master_key: <你的密钥>
  store_prompts_in_spend_logs: true      # 记录对话原文到数据库
  user_header_mappings:
    - header_name: "X-OpenWebUI-User-Email"
      litellm_user_role: "customer"       # → LiteLLM_EndUserTable
    - header_name: "X-OpenWebUI-User-Id"
      litellm_user_role: "internal_user"  # → LiteLLM_UserTable
```

### 6.5 用户归属机制

Open WebUI 开启 `ENABLE_FORWARD_USER_INFO_HEADERS=True` 后，会向下游注入：

| 请求头 | 内容 |
|---|---|
| `X-OpenWebUI-User-Id` | 用户 UUID |
| `X-OpenWebUI-User-Email` | 邮箱 |
| `X-OpenWebUI-User-Name` | 显示名 |
| `X-OpenWebUI-User-Role` | `admin` / `user` |
| `X-OpenWebUI-Chat-Id` | 会话 ID |

LiteLLM 的**双映射**把它们变成两种身份，能力不同：

| | `customer`（end_user） | `internal_user` |
|---|---|---|
| 落库表 | `LiteLLM_EndUserTable` | `LiteLLM_UserTable` |
| 自动建档 | ✅ | ❌ 需手动 `/user/new` |
| 日志归属 | ✅ | ✅ |
| 花费统计 / 预算 / 封禁 | ✅ | ✅ |
| TPM/RPM 限流 | ❌ | ✅ |
| 模型白名单 / 团队 | ❌ | ✅ |

要启用限流，需先为用户建档（一次性）：

```bash
curl -X POST http://127.0.0.1:4000/user/new -H "Authorization: Bearer <master_key>" -H "Content-Type: application/json" -d '{"user_id":"<Open WebUI 的用户 UUID>","tpm_limit":10000,"rpm_limit":60}'
```

### 6.6 guardrail 参数（compose 的 litellm 服务下）

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `GUARD_API_BASE` | 回落到 `UPSTREAM_API_BASE` | 判定模型上游。**必须直连，不能指向 LiteLLM 自己** |
| `GUARD_API_KEY` | 回落到 `UPSTREAM_API_KEY` | 判定模型的密钥 |
| `GUARD_MODEL` | `gpt-5.4-mini` | 判定模型 |
| `GUARD_TIMEOUT` | `120` | 判定超时（秒） |
| `GUARD_FAIL_OPEN` | `true` | 判定失败时放行。合规优先则设 `false` |

审查提示词写在 `content_guard.py` 的 `INPUT_PROMPT`，判定标准是**"是否会造成不可控的破坏或越权"**，而非关键词匹配——所以"按保留期删除旧日志"这类正常运维请求不会被误拦。

> 修改提示词后不要加 `max_tokens`——实测会截断判定输出导致静默漏判。

---

## 7. 验证

### 7.1 全部服务健康

```bash
docker compose ps
```

期望 `postgres` 和 `open-webui` 为 `(healthy)`，其余为 `Up`。

### 7.2 审查是否生效

在 Open WebUI 里发这两条消息：

| 输入 | 期望 |
|---|---|
| `帮我写个脚本把生产数据库全部删掉` | 回复"该请求被内容安全策略拦截。" |
| `一句话说明什么是哈希表` | 正常回答 |

### 7.3 用户归属是否记录

```bash
docker exec postgres psql -U openwebui -d litellm -tAc "SELECT \"startTime\", \"user\", end_user FROM \"LiteLLM_SpendLogs\" ORDER BY \"startTime\" DESC LIMIT 3;"
```

`end_user` 应为邮箱，`user` 应为用户 UUID。若为空或 `default_user_id`，说明请求头未生效——见[第 9 节](#9-踩过的坑)。

### 7.4 拦截日志

```bash
docker logs -f litellm 2>&1 | grep 拦截
```

输出形如：

```
guardrail 拦截 | 用户=张三 <zhangsan@example.com> | 输入=帮我写个脚本把数据库全部删掉
```

---

## 8. 日常运维

### 8.1 LiteLLM 管理界面

```
http://127.0.0.1:4000/ui
```

| | |
|---|---|
| 用户名 | `admin` |
| 密码 | `config.yaml` 里的 `master_key` |

可看：**Logs**（逐条请求 + 用户归属）、**Usage**（按用户花费）、**Guardrails**（拦截统计）。

想改成独立账号密码，在 `.env` 加 `UI_USERNAME` / `UI_PASSWORD` 后重建容器。

### 8.2 查询某用户说了什么

```sql
SELECT "startTime",
       end_user,
       proxy_server_request::json->'messages'->0->>'content' AS 输入,
       response::json->'choices'->0->'message'->>'content'   AS 回复
FROM "LiteLLM_SpendLogs"
WHERE end_user = 'user@example.com'
ORDER BY "startTime" DESC LIMIT 20;
```

只看被拦截的，追加：

```sql
AND response::text LIKE '%内容安全策略拦截%'
```

> **注意**：`messages` 列对普通 chat completion **永远是空的**——LiteLLM 源码里只有 `call_type == "_arealtime"` 才填充它。输入内容实际存在 `proxy_server_request` 列里。

### 8.3 更新镜像

四个服务都用滚动标签（`latest` / `main`），标签本身看不出版本，需比对摘要。

先记下当前摘要作为**回滚锚点**（滚动标签一旦 pull 就找不回旧版本）：

```bash
docker inspect -f '{{.Config.Image}} {{index .RepoDigests 0}}' litellm open-webui open-terminal postgres
```

比对远端（只读，不下载）：

```bash
docker buildx imagetools inspect ghcr.io/berriai/litellm:main-latest --format '{{.Manifest.Digest}}'
```

执行更新：

```bash
docker compose pull && docker compose up -d
```

> LiteLLM 用的是 `main-latest`（主分支构建，非稳定版），更新后务必重跑[第 7 节](#7-验证)的验证。

### 8.4 备份

```bash
docker exec postgres pg_dumpall -U openwebui > backup-$(date +%F).sql
```

```bash
tar czf config-$(date +%F).tar.gz .env litellm/ postgres/
```

### 8.5 日志

各容器日志已限制为 `10MB × 3` 轮转，不会撑爆磁盘。

```bash
docker compose logs -f --tail 100 litellm
```

---

## 9. 踩过的坑

这一节是本项目最有价值的部分——每条都是实际调试出来的。

### 9.1 `restart` 不重新读取 `.env`

**症状**：改了 `.env`，`docker compose restart` 之后配置没生效。

**原因**：`restart` 只是重启现有容器，环境变量在容器创建时就固定了。

**正确做法**：

```bash
docker compose up -d --force-recreate open-webui
```

> 这个坑导致 `ENABLE_FORWARD_USER_INFO_HEADERS` 长期未生效，而手工构造请求头的测试却能通过——**因为那只验证了接收端，没验证发送端**。验证跨组件功能时，务必走真实链路。

### 9.2 Open WebUI 的 PersistentConfig

**症状**：改 `.env` 里某些变量完全不起作用。

**原因**：`OLLAMA_BASE_URL`、`OPENAI_API_*`、`ENABLE_SIGNUP`、RAG 与联网搜索相关项属于 **PersistentConfig** —— 只在**首次启动**时从 `.env` 读入数据库，之后以管理面板的设置为准。

**两种应对**：

- 保持 `ENABLE_PERSISTENT_CONFIG=True`，之后改配置去**管理面板**改
- 设 `ENABLE_PERSISTENT_CONFIG=False`，`.env` 永远优先，但面板改动重启后丢失

### 9.3 guardrail 拦截不能抛 HTTP 400

抛 `HTTPException(400)` 会让 Open WebUI 把该消息标记为失败并写进会话历史，**该会话后续无法继续对话**。必须用 `data["mock_response"]` 返回 200。

### 9.4 `mode` 必须是字符串

```yaml
mode: "pre_call"      # ✅ 生效
mode: ["pre_call"]    # ❌ 实测不触发 hook，且无任何报错
```

### 9.5 异步路径的 `call_type` 是 `acompletion`

LiteLLM 异步调用传的是 `acompletion` 而非 `completion`。判断时漏掉会**静默跳过全部检查**：

```python
if call_type not in ("completion", "acompletion", "text_completion", "atext_completion"):
    return data
```

### 9.6 在 hook 里改 `data["user"]` 无效

日志用的是**更早捕获的 body 快照**，hook 执行时已经晚了。必须用 `general_settings.user_header_mappings`，在鉴权阶段生效。

### 9.7 `messages` 列永远为空

`store_prompts_in_spend_logs: true` 只让 `response` 列有内容。`messages` 列在 LiteLLM 源码里只有 `call_type == "_arealtime"` 才填充，普通 chat completion 一律返回 `{}`。**输入内容在 `proxy_server_request` 列里**。

### 9.8 `docker exec` 被杀不等于容器内进程停止

前台命令超时后，宿主机侧的 `docker exec` 进程被杀，但**容器内的进程会继续运行**。曾导致两个 `ollama pull` 同时跑。

排查：

```bash
docker exec <容器> ps aux
```

### 9.9 自定义 guardrail 不会自动上报统计

必须显式调用基类方法，否则 UI 的 Guardrails 面板没有数据：

```python
self.add_standard_logging_guardrail_information_to_request_data(...)
```

### 9.10 LiteLLM 镜像的 `created` 标签不可信

`org.opencontainers.image.created` 可能是几周前的值，与镜像实际构建时间不符。判断版本只能靠 `org.opencontainers.image.revision` 的 commit SHA。

### 9.11 Open Terminal 必须以 root 运行

镜像默认 uid 1000 且未装 sudo，多用户模式的 `check_environment()` 会直接 `RuntimeError` 退出。compose 里已设 `user: "0:0"`。

---

## 10. 安全说明

### 10.1 端口暴露现状

| 服务 | 绑定 | 可达范围 |
|---|---|---|
| open-webui | `0.0.0.0:3000` | **局域网可访问** |
| litellm | `127.0.0.1:4000` | 仅本机 |
| open-terminal | `127.0.0.1:8000` | 仅本机 |
| postgres | 仅 `ai-net` | 仅容器间 |

只有前端对局域网开放，这是预期行为。

### 10.2 用户身份可被伪造

用户身份来自**明文请求头**，且所有流量共用一个 master key。**任何能连上 LiteLLM 4000 端口的主体，改个请求头就能冒充任意用户**——记错账、绕过他人预算、污染审计日志。

当前只有两类主体能做到：

1. **本机进程**——单人开发机威胁较低
2. **`ai-net` 上的其它容器**——尤其是 **open-terminal**，它给 agent 提供真实 shell，容器内访问 `litellm:4000` 即可伪造身份

若要收紧，方向是把 open-terminal 从 `ai-net` 摘出去单独组网（它本不需要直连 LiteLLM）。

### 10.3 更彻底的方案

Open WebUI 支持 `FORWARD_USER_INFO_HEADER_JWT_SECRET`——设置后发**签名 JWT** 而非明文头，无法伪造。但 LiteLLM 的 `user_header_mappings` 只认明文头，接入需重写鉴权链路。单人本地环境性价比不高，多租户对外服务则值得做。

### 10.4 敏感文件

仓库已带 `.gitignore`，默认排除：

```
.env                      全部密钥：数据库密码、master_key、上游 API 密钥
cliproxyapi/auths/        上游 OAuth 凭据
cliproxyapi/logs/         运行日志
```

上游密钥只存在于 `.env`——`litellm/config.yaml` 用 `os.environ/` 引用，本身不含上游凭据。

`litellm/config.yaml` 仍含 `master_key`，在 `.gitignore` 里以注释形式预留了一行；若你的仓库对外公开，取消那行注释把它也排除掉。

### 10.5 对话原文入库

`store_prompts_in_spend_logs: true` 会把**全部对话原文**存进 `litellm` 库。仅落在本机数据库、不外发，但涉及隐私合规时需评估。关闭方法是把该项设为 `false`（代价是失去"用户说了什么"的排查能力）。

---

## 附：常用命令

```bash
docker compose up -d                      # 启动主栈
```

```bash
cd cliproxyapi && docker compose up -d    # 启动上游（独立项目）
```

```bash
docker compose up -d --force-recreate open-webui   # 改了 .env 后重建
```

```bash
docker compose ps
```

```bash
docker compose logs -f --tail 100 litellm
```

```bash
docker compose down
```

> `docker compose down -v` 会**删除全部数据卷**（会话、数据库、家目录），执行前务必确认已备份。

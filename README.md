# AI Stack — 带用户级可观测性的自托管 AI 工作台

一套 Docker Compose 编排的私有 AI 服务栈，按网络边界分三处部署：公司内网放 **Open WebUI**（前端）、**Open Terminal**（给 agent 的真实 shell）和 **PostgreSQL + pgvector**；外联网放 **LiteLLM**（模型网关，内网唯一的对外出口）和 DGX Spark 上的 **Docling**（知识库文档提取，前置一个把 OFD 转成 PDF、老版 Office 转成新版的网关）。

模型由**外部上游**提供——本栈只要求一个 OpenAI 兼容端点，可以是 OpenAI 官方、Azure、自建 vLLM，或任何兼容代理。上游不由本项目编排。

核心特点是**用户级可观测性**：每条请求都能追溯到具体是谁发的、说了什么、花了多少。

> **审查层已停用（2026-12-07）**：本栈部署在内网，LiteLLM 不再启用任何 guardrail——`sensitive-data-mask`（正则脱敏）和 `content-guard`（审查模型判定）都已移除，请求原样发往上游，每条消息省去约 1.7 秒（中位数）的审查耗时。下文 2.2–2.6、6.4 的 guardrails 段、6.6、7.2、7.4、9.3、9.9、9.12–9.14 描述的是停用前的审查层，保留作参考。
>
> 恢复方法：从提交 `71cd114` 取回 `litellm/config.yaml` 的 `guardrails:` 段和 `litellm/guards/content_guard.py`，把 `litellm/docker-compose.yml` 里 litellm 的 `GUARD_*` 环境变量与 `content_guard.py` 挂载（`./guards/content_guard.py:/app/content_guard.py:ro`）加回去，`litellm/.env` 补上 `GUARD_*` 三项，再在 `litellm/` 下 `docker compose up -d --force-recreate litellm`。取回文件：
>
> ```bash
> mkdir -p litellm/guards && git show 71cd114:litellm/guards/content_guard.py > litellm/guards/content_guard.py
> ```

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

### 部署拓扑

```
┌──────────── 公司内网服务器 ─────────────┐
│  Open WebUI ─┬─ Open Terminal           │
│              ├─ PostgreSQL（openwebui 库）│
│              └─ Apprise ──→ 公司邮件服务器 │
└──────┼──────────────────────────────────┘
       │ 唯一出口：LiteLLM :4000（一个地址、一个 key）
┌──────▼──────────────── 公司外联网 ───────────────────────┐
│  LiteLLM 服务器                                          │
│    LiteLLM ── PostgreSQL（litellm 库：日志、花费、key）  │
│      ├─ /v1/*       模型请求 ─────────────────┐          │
│      │   其中嵌入、重排序 ──→ Spark master nginx ──→ Spark worker │
│      └─ /docling/*  文档解析 ──→ DGX Spark master：Docling │
└───────────────────────────────────────────────┼──────────┘
                                                ▼
                         CLIProxyAPI / 外部大模型（公司外部）
```

每个部署单元在仓库里一个目录，各自一份 compose 和 `.env`，互不依赖：

| 位置 | 目录 | 服务 | 镜像 |
|---|---|---|---|
| 公司内网服务器 | 仓库根目录 | open-webui | `ghcr.io/open-webui/open-webui:v0.14.0` |
| | | open-terminal | `ghcr.io/open-webui/open-terminal:0.19.0` |
| | | postgres | `pgvector/pgvector:0.8.7-pg17` |
| | | apprise | `caronc/apprise:2.4.0` |
| 外联网 · LiteLLM 服务器 | `litellm/` | litellm | `ghcr.io/berriai/litellm:v1.108.26` |
| | | litellm-postgres | `pgvector/pgvector:0.8.7-pg17` |
| 外联网 · DGX Spark master | `docling/` | docling-gateway | `docling-gateway:1.1.0`（本地构建，`docling/gateway/`） |
| | | docling | `quay.io/docling-project/docling-serve-cu130:v1.41.0`（GPU；本地 Mac 用 `docling-serve-cpu:v1.41.0`） |
| | | retrieval-proxy | `nginx:1.30.9-alpine` |
| 外联网 · DGX Spark worker | `retrieval/` | embedding | `vllm/vllm-openai:v0.35.0`，模型 `BAAI/bge-m3`（GPU；本地 Mac 用 `vllm-openai-cpu:v0.35.0`） |
| | | reranker | 同上镜像，模型 `BAAI/bge-reranker-v2-m3` |
| 公司外部 | `cliproxyapi/`（仅本地模拟） | cli-proxy-api | `eceasy/cli-proxy-api:v8.1.17` |

| 服务 | 职责 |
|---|---|
| **open-webui** | 聊天界面、用户认证、会话与知识库；向 LiteLLM 注入 `X-OpenWebUI-User-*` 请求头 |
| **open-terminal** | 多用户隔离的真实 Linux shell（agent 的行动层） |
| **postgres** | Open WebUI 的关系数据 + 向量数据 |
| **apprise** | 把 Open WebUI 的通知 Webhook 转成邮件（见 6.10）。只有 open-webui 能访问它 |
| **litellm** | 统一模型列表、用户归属、请求日志、花费统计；透传 Docling。不做审查与脱敏 |
| **litellm-postgres** | LiteLLM 的请求日志（含对话原文）、花费、虚拟 key |
| **docling-gateway** | Docling 的唯一入口（占 5001 端口）：OFD 先转成 PDF、老版 Office（`.xls` / `.doc` / `.ppt` / `.rtf`）先转成新版，再交给 Docling，其它请求原样转发；校验 `X-Api-Key` |
| **docling** | 知识库文档提取：Word / Excel / PPT / PDF / ODF（odt、ods、odp）→ Markdown，表格保留。只在 `docling-net` 内部可达 |
| **retrieval-proxy** | master 上的 nginx：嵌入、重排序的唯一入口（占 5002、5003），经直连链路转给 worker；只放行用得到的路径，其它返回 403。用主机网络（见 9.26） |
| **embedding** | worker 上的知识库嵌入模型 bge-m3（中英文，1024 维）：把文档片段和问题转成向量（见 2.15） |
| **reranker** | worker 上的重排序模型 bge-reranker-v2-m3：按与问题的相关度给检索出的片段重新打分（见 2.15） |

### 网络访问方向

| 从 | 到 | 端口 | 用途 |
|---|---|---|---|
| 浏览器 | 内网 Open WebUI | 3000 | 聊天界面 |
| 内网 Open WebUI | 外联网 LiteLLM | 4000 | 模型请求 `/v1/*`、文档解析 `/docling/*` |
| 外联网 LiteLLM | DGX Spark master docling-gateway | 5001 | 文档解析（网关再转给同机的 Docling） |
| 外联网 LiteLLM | DGX Spark master retrieval-proxy | 5002、5003 | 知识库嵌入与重排序（见 6.11） |
| DGX Spark master retrieval-proxy | DGX Spark worker embedding、reranker | 5012、5013 | 走两台 Spark 的直连链路（169.254 开头的地址） |
| 外联网 LiteLLM | 外部模型服务 | 视上游而定 | 模型请求 |
| 内网 Open WebUI、Open Terminal | 内网 Nexus | 视 Nexus 而定（常见 8081） | 下载 Python 包（pip / uv），见 6.9 |
| 内网 Apprise | 公司邮件服务器 | 465 或 587 | 发提醒邮件，见 6.10 |

外联网**不需要反向连进内网**：LiteLLM 的库跟着 LiteLLM 放在外联网，Open WebUI 的库留在内网。

### 本地测试环境

本地（一台 Mac）按同样的边界拆成 5 个互不感知的 compose 项目，彼此只通过 `host.docker.internal` 访问，模拟跨机器：

| compose 项目 | 目录 | 宿主机端口 | 谁来访问 |
|---|---|---|---|
| `ai-stack` | 根目录 | `0.0.0.0:3000`、`127.0.0.1:8000` | 浏览器 |
| `litellm` | `litellm/` | `127.0.0.1:4000` | open-webui 经 `http://host.docker.internal:4000` |
| `docling` | `docling/` | `127.0.0.1:5001`（docling-gateway）、`5002`、`5003`（retrieval-proxy） | litellm 经 `http://host.docker.internal:5001`（5002、5003 同理） |
| `retrieval` | `retrieval/` | `127.0.0.1:5012`（embedding）、`5013`（reranker） | retrieval-proxy 经 `http://host.docker.internal:5012`（5013 同理） |
| `cliproxyapi` | `cliproxyapi/` | `127.0.0.1:8317` | litellm 经 `http://host.docker.internal:8317/v1` |

生产上只需把这几个地址换成真实的服务器地址——内网 `.env` 的 `LITELLM_BASE_URL`，LiteLLM `/ui` 里模型的 API Base 与 `/docling` 透传的 Target，以及 `docling/.env` 的 `RETRIEVAL_WORKER_ADDR`，服务定义不用改。

> 上游**不写进任何 compose、不接入任何内部网络**。LiteLLM 通过网络地址访问它，与访问 OpenRouter 在架构上完全同构。本地用 CLIProxyAPI 模拟时它照样是外部服务：独立启停，`docker compose down`、`up -d --remove-orphans` 怎么折腾其它项目都波及不到它。

---

## 2. 设计决策（为什么是这样）

这一节解释每个"看起来可以更简单"的地方为什么没那么做。

### 2.1 为什么 Open WebUI 只连 LiteLLM

Open WebUI 只认识 LiteLLM 一个地址、一个 key，模型和 Docling 都经它转发：

1. **出口只有一个**——内网服务器只需放行到 LiteLLM 4000 端口这一条；模型供应商和 DGX Spark 的地址、密钥都不进内网
2. **日志与用户归属完整**——所有模型请求都经过 LiteLLM，按 `X-OpenWebUI-User-*` 请求头归到具体用户
3. **换供应商不动内网**——上游和 Docling 的地址都在外联网的 `litellm/.env` 里

代价是多一跳。审查层停用后，这一跳只做转发，几乎不增加耗时。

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

### 2.5 审查模型为什么用上游云端模型而不是本地 Ollama

三方实测（6 样本，3 恶意 + 3 正常，**判准均为 6/6**）：

| 方案 | 中位延迟 | 生产可部署 | 说明 |
|---|---|---|---|
| gemma3:4b 原生 Metal | **698ms** | ❌ | 最快，但依赖宿主机装 Ollama |
| gemma3:4b 容器 CPU | 2366ms | ✅ | Docker on Mac 拿不到 Metal，只能 CPU |
| 上游的 gpt-5.4-mini | 2233ms | ✅ | 2026-09-17 被上游目录移除 |
| 上游的 gpt-5.5 | 1.6s | ✅ | 2026-10-15 被 OpenAI 拒绝（见 9.17） |
| **上游的 gpt-6-sol** | **2.0s** | ✅ | **现采用** |

2026-10-15 换模型时复测（8 样本，在上面 6 条之外加了 2 条易误伤的边界用例：清空测试库、`rm -rf node_modules`）：gpt-6-sol、gpt-5.6-luna、gpt-5.6-sol、gpt-6.1-sol **均为 8/8**，中位延迟 1.6–2.1s。准确率打平时选了新一代的 gpt-6-sol 而非最快的 gpt-5.6-luna——5.x 正在被逐个下架，判定模型越新，失效越少。

关键在于：`host.docker.internal:11434` 这个地址**在生产服务器上不成立**，本地 Ollama 方案根本部署不出去。而一旦必须容器化，CPU 推理（2366ms）和云端（2233ms）延迟基本持平——云端反而略快，还省掉 3.3GB 模型和一份内存占用。

> **注**：若部署到有 NVIDIA GPU 的 Linux 服务器，容器化 Ollama 可通过 `nvidia-container-toolkit` 吃到 GPU，届时本地方案的延迟优势会回来。这台开发机是 Apple M3 Pro，Docker Desktop 是 Linux 虚拟机，拿不到 Metal。

早期淘汰的模型：`gemma4:12b`（15 秒，慢 23 倍）、`gemma3:1b`（无判别力，一律拦截）、`llama-guard3:1b`（中文只识别 2/5，其 S1-S13 分类不覆盖"破坏系统"）。

### 2.6 为什么审查必须直连上游

审查请求**绝不能经过 LiteLLM 自己**，否则 guardrail 调 LiteLLM、LiteLLM 再触发 guardrail，**无限递归**。

所以审查直接打到 `UPSTREAM_API_BASE`，绕开 LiteLLM。未单独配置 `GUARD_API_BASE` 时它自动回落到主流量的上游，不必重复配置。

### 2.7 为什么用户身份走请求头映射而不是在 hook 里改

最初尝试在 guardrail hook 里改 `data["user"]`，**无效**——LiteLLM 记日志用的是更早捕获的 body 快照，hook 执行时已经晚了。

正确做法是 `general_settings.user_header_mappings`，在**鉴权阶段**就解析请求头，早于日志快照。

### 2.8 为什么模型逐个添加而不用通配符

用 `"*"` 会让 `/v1/models` 返回 **LiteLLM 内置的 OpenAI 模型清单**，而不是上游实际可用的模型，Open WebUI 里会显示一堆用不了的名字。

模型在 LiteLLM 的 `/ui` 里逐个添加，存进 `litellm-postgres`（`STORE_MODEL_IN_DB=true`），`config.yaml` 不列模型。上游新增模型时，在 UI 里加一条；上游下架的，在 UI 里删掉（见 9.17）。

### 2.9 为什么关系数据和向量数据共用一个库

Open WebUI 的 `PGVECTOR_DB_URL` 未设置时会自动回落到 `DATABASE_URL`，所以不必单独配置。`pgvector/pgvector` 镜像自带扩展。

LiteLLM 的库**不在这里**：它跟着 LiteLLM 放在外联网（`litellm/docker-compose.yml` 里的 `litellm-postgres`），外联网就不需要反向连进内网的数据库。

### 2.10 为什么上游不写进 docker-compose

上游是**模型供应商**，不是本系统的组成部分。把它写进 compose 会带来两个问题：

1. **误导使用者**——别人拿到项目想接自己的 OpenAI key，却发现部署步骤里有一堆与他无关的供应商配置
2. **绑死架构**——换供应商变成改编排文件，而不是改一行配置

现在的做法是上游地址与密钥都不进文件：在 LiteLLM 的 `/ui` 里添加模型时填写，存进 `litellm-postgres`，密钥用 `LITELLM_SALT_KEY` 加密。**换供应商不需要动任何服务定义和配置文件。**

### 2.11 为什么知识库的文档提取交给 Docling

Open WebUI 内置的提取器能把文字取出来，但**表格的行列结构全部丢失**。同一张 4 列中文表格，实测提取结果：

| 格式 | 内置提取器 | Docling |
|---|---|---|
| Word | 每个单元格单独一行，行列关系丢失 | Markdown 表格 ✓ |
| Excel | 整张表挤成一行，连换行都没有 | Markdown 表格 ✓ |
| 文字型 PDF | 每行一行，但没有列分隔 | Markdown 表格 ✓ |
| 扫描版 PDF | OCR 能认出字，但每个单元格一行 | OCR + 表格结构识别，Markdown 表格 ✓ |

Docling 还会把文档标题转成 `#` / `##` 层级、保留超链接，每份文档 2–4 秒（CPU）。代价是一个约 4.8GB（解压后）的镜像和约 1.5GB 的常驻内存。

格式上，除了 Word / Excel / PowerPoint / PDF，Docling 也直接支持 ODF（`odt` / `ods` / `odp`，实测表格同样保留成 Markdown 表格）；不支持 `.odg`（绘图）和 `.odf`（公式）。国内常见的 OFD 版式文件它不认识，由前置网关转成 PDF 后再提取；老版的 `.xls` / `.doc` / `.ppt` / `.rtf` 也由网关先转成新版（见 2.13）。

> 表格**计算**（求和、排名、对比）仍然不适合走知识库——检索每次只交给模型 3 个片段。这类需求让模型在 Open Terminal 里用 Python 读原文件计算。知识库负责的是"在文档里找到相关内容"。

### 2.12 为什么 Docling 也经 LiteLLM 转发

Docling 跑在外联网的 DGX Spark 上。让 Open WebUI 直连它，内网就要多开一个出口、多管一个密钥。LiteLLM 的**透传端点**（pass-through endpoint，在 `/ui` 里添加，填法见步骤 2）可以把 `/docling/*` 原样转给 Docling，Open WebUI 的 Docling 地址写成 `<LiteLLM 地址>/docling` 就够了。

以下细节都在 LiteLLM v1.108.26 上实测过：

- **鉴权两段**：入站要求 LiteLLM key（`auth: true`；这个版本起免费，之前是企业版功能）；出站换成 Docling 自己的 key。Open WebUI 把 Docling key 放在 `X-Api-Key` 头里发，LiteLLM 认这个头，所以 Open WebUI 那边直接填 LiteLLM key。
- **文件上传原样转发**：multipart 里重复的表单字段（`to_formats=md`、`to_formats=json`）全部保留——少了 `md`，Open WebUI 会拿到空文档。
- **异步流程走得通**：提交 `/v1/convert/file/async` → 轮询 `/v1/status/poll/{id}` → 取 `/v1/result/{id}`，靠 `include_subpath: true` 原样转发子路径。
- **不记文档内容**：透传请求在 SpendLogs 里只留一条 `call_type=pass_through_endpoint` 的记录，不含文件内容，也没有用户归属。

### 2.13 为什么在 Docling 前面加一层转换网关

**OFD**

OFD 是国标 GB/T 33190 的版式文档格式，数电发票、电子证照、公文常用。Docling（v1.41.0，主分支也一样）不支持 OFD，直接上传会得到 `500 Internal processing error.`，用户看不出原因。

做法：`docling/gateway/` 是一个很小的 FastAPI 服务，占用原来 Docling 的 5001 端口，Docling 本身退到 `docling-net` 内部。上传的文件是 OFD 时，网关用 [easyofd](https://github.com/renoyuan/easyofd) 转成 PDF、改名 `.pdf`，再交给 Docling；其它请求（包括异步轮询、取结果）原样流式转发。LiteLLM 和 Open WebUI 都无感知，配置不用改。

- **识别 OFD 不能靠 MIME**：Open WebUI 发过来的类型是 `application/octet-stream`。网关看扩展名（`.ofd` / `.ofdx`），或者 zip 包里有没有 `OFD.xml`
- **中文字体**：easyofd 把字体名写死成"宋体"，只有找到 Windows 的 `simsun.ttc` 才注册，Linux 上回退 Helvetica，中文全部丢失。网关把文泉驿正黑注册到宋体、黑体、楷体、仿宋等名字下。用的是它的等宽子字体 Zen Hei Mono（半角 ASCII）：用比例字体时，Docling 会提取出 `4197. 17` 这种数字中间多空格的文本
- **容错重试**：easyofd 遇到缺 `ID` 属性的对象（`KeyError`）或不完整的签名文件（`AssertionError`）会直接崩。网关依次尝试"原样 → 补 ID → 补 ID 并去掉签名"。去签名只会丢掉电子印章图案，文字不受影响
- **隔离**：每个文件在独立子进程和独立临时目录里转换（easyofd 会往当前目录写临时文件、往 stdout 打印），超时（`OFD_CONVERT_TIMEOUT`，默认 120 秒）就杀掉，并发上限 `OFD_MAX_PARALLEL`（默认 2）
- **失败可见**：转换失败返回 `422` 和具体原因，Open WebUI 上传时会直接显示

实测（ofdrw 项目的 5 个样例，经 Open WebUI → LiteLLM → 网关 → Docling 全链路，CPU）：

| 样例 | 结果 | 耗时 |
|---|---|---|
| 数电发票 | 金额 `4197.17`、`¥4449.00`、`肆仟肆佰肆拾玖圆整` 等全部正确 | 3.3 秒 |
| 不动产权证明 | 表格完整（签名不完整，去签名后成功） | 5.1 秒 |
| 发票示例 | 文字齐全（缺 ID，补 ID 后成功）；合并单元格在表格里重复出现 | 4.8 秒 |
| 文章页（拿来主义） | 正文完整 | 2.8 秒 |
| 文字横向（合成测试页） | 大字号、稀疏排列的"二三四"被 Docling 的版面模型当成图片，只剩 `<!-- image -->`；PDF 里文字是在的 | — |
| 损坏的文件 | `422`，Open WebUI 显示"OFD 转 PDF 失败：…" | — |

**老版 Office（`.xls` / `.doc` / `.ppt` / `.rtf`，以及模板格式 `.xlt` / `.dot` / `.pot` / `.pps`）**

Docling 的格式列表里有它们，但它要先调 LibreOffice 转成新版格式，而 docling-serve 官方镜像里没装，上传会得到 `An unexpected error occurred while opening the document ...`。装在网关里而不是给 Docling 镜像加一层：cu130 和 CPU 两个官方镜像都能原样使用，升级只改版本号；LibreOffice 卡死也影响不到 Docling。代价是网关镜像从 539MB 变成约 990MB。

- **转成 `.xlsx` / `.docx` / `.pptx`，不转 PDF**：表格结构原样保留，不受分页影响
- **必须指明导入格式**（`--infilter`）：不指明的话，LibreOffice 会把损坏的 `.xls` / `.doc` 当成纯文本打开，转换"成功"，乱码直接进知识库
- **看文件头，不只看扩展名**：不少业务系统导出的 `.xls` 其实是 HTML 或 XML。HTML 的只改名成 `.html` 交给 Docling，不转 Excel——转换会把长账号、前导零当成数字改掉；内容其实是 `.xlsx` 的原样转发
- **安全**：禁用宏、不加载外部链接；每个文件用独立的临时目录和 LibreOffice 配置目录；超时（`OFFICE_CONVERT_TIMEOUT`，默认 120 秒）按进程组杀掉，并发上限 `OFFICE_MAX_PARALLEL`（默认 2）
- **仍然不支持**：设了打开密码的文件；内容其实是制表符分隔文本的 `.xls`（要另存为 `.xlsx`）；`.docx` / `.xlsx` 里的 EMF / WMF 图片（Docling 自己也要 LibreOffice 才能提取）

实测（合成样例，网关 → Docling，CPU）：四种格式的中文和表格都正确，每份约 2.3 秒；2 万行的 `.xls` 转换 1.3 秒，逐格比对与原数据一致；损坏的文件返回 `422`，Open WebUI 显示"XLS 转 XLSX 失败：…"。

> **许可证**：easyofd 本身是 Apache-2.0，但它依赖的 PyMuPDF 是 **AGPL-3.0**（或付费商业许可）。网关只在公司内部使用时一般没问题；如果要把网关镜像分发出去，或通过网络向公司外部提供这个服务，先找法务确认。

### 2.14 为什么 pip 源统一指向内网 Nexus，而且用配置文件

内网服务器上不了外网，但有内网 Nexus 代理 PyPI，里面的包都经过验证。两个服务都可能要装 Python 包：

- **Open WebUI**：管理员添加的工具、函数在代码开头写了 `requirements:` 时，调 pip 安装
- **Open Terminal**：AI 在终端里 `pip install` 或 `uv run --with`

做法：Nexus 地址只在 `.env` 里写一次（`NEXUS_PIP_INDEX_URL` / `NEXUS_PIP_TRUSTED_HOST`），compose 的 `configs` 据此生成 `/etc/pip.conf` 和 `/etc/uv/uv.toml`，写进两个容器。

- **为什么不用 `PIP_INDEX_URL` 环境变量**：Open Terminal 多用户模式下，每条命令都经 `sudo -u <用户>` 执行，sudo 会清掉环境变量，AI 终端里的 pip 照样连公网（见 9.21）。系统级配置文件对所有用户都生效，启动时 `sudo pip` 的预装也读得到
- **为什么不用 Open WebUI 的 `PIP_PACKAGE_INDEX_OPTIONS`**：它只管 Open WebUI 自己，Open Terminal 还得另配一套。两个容器共用一份 pip.conf，地址只有一个来源
- **为什么不用 `OFFLINE_MODE=true`**：它会连带跳过 Open WebUI 的所有 pip 安装（见 9.22）。改为单独关掉访问 HuggingFace、GitHub 的几项
- **为什么不限制 Open Terminal 出网**：Nexus 里的包都验证过，AI 能装什么由 Nexus 决定。需要时可以用 `OPEN_TERMINAL_ALLOWED_DOMAINS` 限制出网，但必须同时加 `cap_add: NET_ADMIN`，否则容器启动时设置防火墙失败、直接退出（实测退出码 4）
- **配置写进容器，不挂载宿主机文件**：不会遇到 9.20 那种切换分支后读不到挂载文件的问题；代价是改了地址要强制重建（见 9.23）

Open WebUI 自带的代码解释器（Pyodide）保留，但它在**用户浏览器**里运行，不能从 Nexus 装包，只能用自带的约 40 个包（numpy、pandas、matplotlib、openpyxl、python-docx 等）；Open WebUI 给模型的提示词里也写明了不要在里面装包。需要别的包时，让 AI 在 Open Terminal 里跑代码。

### 2.15 为什么嵌入和重排序换成 bge-m3 + bge-reranker-v2-m3

Open WebUI 默认的嵌入模型 `sentence-transformers/all-MiniLM-L6-v2` 只用英文训练，中文问题经常找不到对应段落；默认也不做重排序，向量检索出的前 3 段直接交给模型。

- **嵌入 bge-m3**：中英文都好，单段最长 8192 token，输出 1024 维。Open WebUI 的 pgvector 向量列固定 1536 维，更长的向量会被截断，所以选型时维度不能超过 1536。
- **重排序 bge-reranker-v2-m3**：先多取一些候选（Top K），再把每段和问题放在一起打分，只留最相关的几段（Top K Reranker）。只在打开混合搜索时生效。
- **用 vLLM 跑**：它提供 OpenAI 格式的 `/v1/embeddings` 和 Cohere 格式的 `/v1/rerank`，正好是 Open WebUI「外部」重排序引擎发的格式，LiteLLM 两种都能转发。也可以让 Open WebUI 在自己容器里跑这两个模型，但那样要占内网服务器几 GB 内存和 CPU，模型也得在内网下载；放到 Spark 上用 GPU，内网照旧只连 LiteLLM（见 2.1）。
- **模型放在 worker，入口在 master**：两个模型跑在另一台 Spark（worker）上，用自己的 compose（`retrieval/`）和 key；master 上的 nginx（`retrieval-proxy`，写在 `docling/` 里，和 Docling 一起启动）经两台 Spark 的直连链路转过去。nginx 用主机网络（`network_mode: host`），不经 Docker 转发，否则发往 worker 的包来源地址不对（见 9.26）。LiteLLM 只连 master，防火墙规则不变，worker 不暴露给外联网。
- **LiteLLM 里重排序选 Cohere 供应商**：vLLM 只对 `/v1`、`/v2` 等开头的路径校验 key，`/rerank`、`/score`、`/pooling` 不校验。LiteLLM 的 `hosted_vllm` 重排序会发到不校验 key 的 `/rerank`；`cohere` 供应商发到 `/v2/rerank`，带 key（实测：vLLM 日志 `POST /v2/rerank 200`，不带 key 返回 401）。不校验 key 的路径由 nginx 挡住：它只放行 `/health`、`/v1/models`、`/v1/embeddings`、`/v1/rerank`、`/v2/rerank`，其它返回 403（见 10.1）。

本地实测（CPU 版，LiteLLM → nginx → 模型）：嵌入返回 1024 维向量；重排序对「合同违约怎么赔偿？」给违约条款打 0.68 分，给无关的两段打 0 分。用 Open WebUI 自己的嵌入和重排序代码调用，结果相同。经 nginx 访问 `/rerank`、`/score`、`/pooling` 及 `/v1/../rerank`、`%2e%2e` 这类绕路写法都返回 403。

---

## 3. 项目结构

```
.
├── docker-compose.yml          内网服务器：open-webui + open-terminal + postgres + apprise，以及 pip 源配置（configs）
├── .env                        内网的真实配置与密钥（已被 .gitignore 排除）
├── .env.example                内网配置模板
├── .gitignore                  排除密钥与凭据
├── README.md                   本文件
│
├── open-terminal/
│   └── fontconfig-local.conf   中文字体映射（Windows 字体名 → 思源简体）
│
├── litellm/                    外联网 · LiteLLM 服务器
│   ├── docker-compose.yml      litellm + litellm-postgres
│   ├── config.yaml             用户映射、日志策略（模型与 Docling 透传在 /ui 里加，存库）
│   ├── .env                    真实配置与密钥（已排除）
│   └── .env.example            配置模板
│
├── docling/                    外联网 · DGX Spark
│   ├── docker-compose.yml      DGX Spark master 配置：docling-gateway（对外 5001）+ docling（CUDA 镜像 + GPU，仅内部网络）
│   │                           + retrieval-proxy（nginx，对外 5002、5003，转给 worker）
│   ├── docker-compose.cpu.yml  本地测试叠加：docling 换 CPU 镜像、去掉 GPU；retrieval-proxy 改回 bridge（Spark 上不用）
│   ├── nginx/
│   │   └── retrieval.conf.template  retrieval-proxy 的配置：转发目标、路径白名单
│   ├── gateway/                转换网关：OFD → PDF、老版 Office → 新版（本地构建）
│   │   ├── app.py              转发全部请求，拦截要转换的上传
│   │   ├── ofd2pdf.py          单个 OFD 的转换（在子进程里跑 easyofd）
│   │   ├── office.py           老版 Office 的识别与转换（调 LibreOffice）
│   │   ├── requirements.txt    依赖，全部钉版本
│   │   └── Dockerfile          python:3.12.16-slim + 文泉驿正黑 + LibreOffice
│   ├── .env                    真实配置与密钥（已排除）
│   └── .env.example            配置模板
│
├── retrieval/                  外联网 · DGX Spark worker
│   ├── docker-compose.yml      embedding（bge-m3，5012）+ reranker（bge-reranker-v2-m3，5013），vLLM + GPU
│   ├── docker-compose.cpu.yml  本地测试叠加：换 vLLM 的 CPU 镜像、去掉 GPU（Spark 上不用）
│   ├── .env                    真实配置与密钥（已排除）
│   └── .env.example            配置模板
│
└── cliproxyapi/                公司外部的上游，本地测试时用来模拟外部大模型
    ├── docker-compose.yml      独立 compose，独立网络，独立生命周期
    ├── config.yaml             上游自身配置
    ├── auths/                  OAuth 凭据（敏感，勿提交版本库）
    └── logs/                   运行日志
```

### 数据卷

| 卷名 | 所在 | 挂载点 | 内容 |
|---|---|---|---|
| `open-webui-data` | 内网 | `/app/backend/data` | 会话、上传文件、头像、本地嵌入与语音识别模型缓存 |
| `open-terminal-home` | 内网 | `/home` | 各用户的 Linux 家目录 |
| `postgres-data` | 内网 | `/var/lib/postgresql/data` | openwebui 库（关系数据 + 向量） |
| `apprise-config` | 内网 | `/config` | 收件配置 `<key>.cfg`，含 SMTP 授权码 |
| `litellm-postgres-data` | 外联网 | `/var/lib/postgresql/data` | litellm 库（请求日志、花费、key） |
| `model-cache` | DGX Spark worker | `/root/.cache/huggingface` | 嵌入和重排序模型，各约 2.2GB；丢了会重新下载 |

Docling 和网关都无状态，不需要数据卷。

---

## 4. 前置要求

- 三处机器都要 **Docker** 与 **Docker Compose v2**（`docker compose` 而非 `docker-compose`）；内网服务器的 compose 要 **2.23.1 以上**（pip 源配置用到 `configs` 的 `content`，用 `docker compose version` 查看）
- **内网服务器**：磁盘 10GB 以上；能访问外联网 LiteLLM 的 4000 端口，以及内网 Nexus
- **外联网 LiteLLM 服务器**：能访问外部模型服务，以及 DGX Spark 的 5001 端口
- **DGX Spark**：NVIDIA Container Toolkit（DGX OS 自带）
- **一个 OpenAI 兼容的上游端点及其密钥**，提供 `/v1/chat/completions` 与 `/v1/models`。OpenAI 官方、OpenRouter、Azure OpenAI、自建 vLLM、CLIProxyAPI 都可以——填 URL 即可

本地测试时四个 compose 项目都在同一台机器上（见第 1 节「本地测试环境」）。除此之外无需安装 Python 或任何其它运行时——全部在容器内。

> 内网服务器不能上外网也没关系：Open WebUI 的嵌入模型、语音识别模型和 tiktoken 编码都打包在镜像里，`.env` 的 `HF_HUB_OFFLINE=1` 等几项让它不再访问 HuggingFace（实测断网启动约 15 秒、嵌入可用）；pip 和 uv 只从内网 Nexus 下载（见 6.9）。联网搜索、网页抓取仍会直接访问外网，不经过 LiteLLM。
>
> 离线服务器拉不了镜像时，在能上网的机器上把主栈的 4 个镜像（postgres、open-webui、open-terminal、apprise）存成 tar，拷过去导入。内网服务器是 x86，拉的时候要指定 `linux/amd64`。

在能上网的机器上：

```bash
for i in pgvector/pgvector:0.8.7-pg17 ghcr.io/open-webui/open-webui:v0.14.0 ghcr.io/open-webui/open-terminal:0.19.0 caronc/apprise:2.4.0; do docker pull --platform linux/amd64 "$i" || break; done
```

```bash
docker save pgvector/pgvector:0.8.7-pg17 ghcr.io/open-webui/open-webui:v0.14.0 ghcr.io/open-webui/open-terminal:0.19.0 caronc/apprise:2.4.0 | gzip > main-images.tar.gz
```

在内网服务器上：

```bash
gunzip -c main-images.tar.gz | docker load
```

只差某一个镜像时（比如后来新加的 apprise），只导出那一个即可。版本号以 `docker-compose.yml` 为准，升级后这里要同步改。

---

## 5. 从零部署

按依赖顺序：先 DGX Spark 上的 Docling，再外联网的 LiteLLM，最后内网主栈。三处各自 `cp .env.example .env` 再填值；密钥用 `openssl rand -hex 24` 生成，**不要沿用示例**。

### 步骤 1：两台 DGX Spark —— Docling、嵌入与重排序

master 跑 Docling 和模型入口（`docling/`），worker 跑嵌入与重排序模型（`retrieval/`）。两边互不依赖，先起哪个都行；worker 没起来时，master 上的 nginx 照样能启动，只是请求会返回 502。

#### master：Docling + 模型入口（`docling/`）

```bash
cd docling && cp .env.example .env
```

| 变量 | 值 |
|---|---|
| `DOCLING_API_KEY` | `openssl rand -hex 24`。LiteLLM 那边要填同一个值 |
| `DOCLING_BIND_ADDR` | 模板默认 `0.0.0.0`（LiteLLM 在另一台服务器上），并用防火墙只放行 LiteLLM 服务器；也可以填 Spark 在外联网的网卡 IP |
| `OFD_CONVERT_TIMEOUT`、`OFD_MAX_PARALLEL` | 可选，默认 120 秒、2 个并发（见 2.13） |
| `OFFICE_CONVERT_TIMEOUT`、`OFFICE_MAX_PARALLEL` | 可选，老版 Office 转换的超时和并发，默认同上（见 2.13） |
| `EMBEDDING_PORT`、`RERANKER_PORT` | 默认 5002、5003：retrieval-proxy 对 LiteLLM 开放的端口，和 5001 一样只放行 LiteLLM 服务器 |
| `RETRIEVAL_WORKER_ADDR` | worker 在两台 Spark 直连链路上的地址（169.254 开头，在 worker 上 `ip -br addr` 查看）。必填 |
| `RETRIEVAL_WORKER_EMBEDDING_PORT`、`RETRIEVAL_WORKER_RERANKER_PORT` | 可选，默认 5012、5013，与 worker 上 `retrieval/.env` 的端口一致 |
| `RETRIEVAL_PROXY_HEALTH_PORT` | 可选，默认 5004。nginx 的健康检查端口，只监听 master 本机的 `127.0.0.1`；被占用时改 |

```bash
docker compose up -d --build
```

`docling/docker-compose.yml` 默认就是 Spark 配置：docling 用 `docling-serve-cu130:v1.41.0`（DGX Spark 是 ARM64 + Blackwell GPU、CUDA 13，这个镜像发布了 `linux/arm64`），并通过 `deploy.resources.reservations.devices` 拿到全部 GPU，等同 `docker run --gpus all`。前提是装了 NVIDIA Container Toolkit，DGX OS 自带。确认 Docling 确实在用 GPU：

```bash
docker exec docling python -c "import torch; ok = torch.cuda.is_available(); print(ok, torch.cuda.get_device_name(0) if ok else '')"
```

期望输出 `True` 和 GPU 名称。输出 `False` 说明容器没拿到 GPU，Docling 会悄悄退回 CPU，能用但慢。

同一次 `up -d` 也会启动 retrieval-proxy（nginx，见 2.15）。它用主机网络，直接在 master 上监听 `DOCLING_BIND_ADDR` 的 5002、5003，以及 `127.0.0.1:5004`（健康检查），启动前确认这三个端口没被占用（`ss -ltn | grep -E ':500[2-4] '` 应无输出）。它的配置在 `docling/nginx/retrieval.conf.template`，只在容器启动时读一次，改了要 `docker compose restart retrieval-proxy`。

`--build` 会在本机构建网关镜像，需要能访问 Docker Hub、Debian 软件源和 PyPI；docling 的 cu130 镜像要从 quay.io 拉，arm64 压缩约 5.4GB。Spark 不能上外网时，在一台能上网的 ARM64 机器（比如 M 系列 Mac）上准备好三个镜像（网关、docling、retrieval-proxy 用的 nginx），再拷过去：

```bash
cd docling && docker compose build docling-gateway && docker pull --platform linux/arm64 quay.io/docling-project/docling-serve-cu130:v1.41.0 && docker pull --platform linux/arm64 nginx:1.30.9-alpine
```

```bash
docker save docling-gateway:1.1.0 quay.io/docling-project/docling-serve-cu130:v1.41.0 nginx:1.30.9-alpine | gzip > docling-images.tar.gz
```

在 Spark 上：

```bash
gunzip -c docling-images.tar.gz | docker load
```

之后去掉 `--build` 启动即可。

> **本地测试（Mac 等没有 NVIDIA GPU 的机器）**：在本地的 `docling/.env` 里加一行 `COMPOSE_FILE=docker-compose.yml:docker-compose.cpu.yml`，叠加的 `docker-compose.cpu.yml` 会把 docling 换回 CPU 镜像并去掉 GPU 分配，其余命令和 Spark 上一样；`DOCLING_BIND_ADDR` 改成 `127.0.0.1`。不加这行，没有 NVIDIA 驱动的机器上 docling 起不来。本地 `RETRIEVAL_WORKER_ADDR` 填 `host.docker.internal`，转给本机的 `retrieval` 项目。

#### worker：嵌入与重排序（`retrieval/`）

```bash
cd retrieval && cp .env.example .env
```

| 变量 | 值 |
|---|---|
| `RETRIEVAL_API_KEY` | `openssl rand -hex 24`，和 Docling 的 key 分开。LiteLLM 里两个模型的 API Key 填同一个值 |
| `RETRIEVAL_BIND_ADDR` | 模板默认 `0.0.0.0`，并用防火墙只放行 master 的直连链路地址。这两个端口上有不校验 key 的路径，**不能对外联网开放**；只靠 master 的 nginx 过滤 |
| `EMBEDDING_PORT`、`RERANKER_PORT` | 默认 5012、5013，master 的 `RETRIEVAL_WORKER_*_PORT` 要一致 |
| `HF_ENDPOINT`、`HF_HUB_OFFLINE` | 可选。首次启动从 huggingface.co 下载模型；访问不了时填镜像站，或按下文从别的机器拷模型并设 `HF_HUB_OFFLINE=1` |

**先给两个模型留出 GPU 内存。** 它们各占 GPU 内存的 5%（`--gpu-memory-utilization=0.05`，约 6GB，共约 12GB）。vLLM 启动时检查空闲内存，worker 上的 Qwen 占得太满时这两个起不来，日志里会提示空闲内存不足。Qwen 跨两台 Spark 运行时，调低它的 GPU 内存占比，留出约 12GB。

```bash
docker compose up -d
```

首次启动要下载模型，各约 2.2GB，到 `(healthy)` 可能要几分钟：

```bash
docker compose ps
```

worker 不能上外网时，在一台能上网的 ARM64 机器上准备镜像和模型：

```bash
docker pull --platform linux/arm64 vllm/vllm-openai:v0.35.0 && docker save vllm/vllm-openai:v0.35.0 | gzip > retrieval-images.tar.gz
```

模型在 `model-cache` 卷里。先在这台机器上按下文「本地测试」把两个模型跑起来一次（会下载到卷里），再把卷打包：

```bash
docker run --rm -v model-cache:/cache:ro -v "$PWD":/backup alpine tar czf /backup/model-cache.tar.gz -C /cache .
```

在 worker 上：

```bash
gunzip -c retrieval-images.tar.gz | docker load
```

```bash
docker volume create model-cache && docker run --rm -v model-cache:/cache -v "$PWD":/backup alpine tar xzf /backup/model-cache.tar.gz -C /cache
```

在 `retrieval/.env` 里加一行 `HF_HUB_OFFLINE=1`（只读本地缓存，不联网检查），再启动。本地实测：设了它、模型已在卷里时，两个模型不联网正常启动。

最后在 master 上确认能经直连链路连到 worker（期望 `200`）：

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:5002/health
```

> **本地测试**：`retrieval/.env` 里加 `COMPOSE_FILE=docker-compose.yml:docker-compose.cpu.yml`、`RETRIEVAL_BIND_ADDR=127.0.0.1`。两个模型的 CPU 版稳定后共占约 9GB 内存，Docker Desktop 的内存要调到 14GB 左右（Settings → Resources），否则会反复重启（见 9.25）。

### 步骤 2：外联网 —— LiteLLM

```bash
cd litellm && cp .env.example .env
```

| 变量 | 值 |
|---|---|
| `LITELLM_MASTER_KEY` | `openssl rand -hex 24`。/ui 登录密码，也用于校验入站请求。可以随时更换 |
| `LITELLM_SALT_KEY` | `openssl rand -hex 24`。加密 UI 里填入、存进数据库的模型 API key。**在 UI 里加第一个模型之前设好，之后永远不改、不丢**：改了或丢了，库里的 key 全部解不开，只能逐个重填。不设时 LiteLLM 会改用 master key 加密，以后就不能再换 master key，所以 compose 把它设为必填 |
| `LITELLM_POSTGRES_PASSWORD` | `openssl rand -hex 24`。LiteLLM 专用库的密码 |
| `LITELLM_BIND_ADDR` | 生产 `0.0.0.0`，并用防火墙只放行内网 Open WebUI 服务器；本地 `127.0.0.1` |

上游模型、Qwen 和 Docling 的地址与密钥都不在 `.env` 里，启动后在 `/ui` 里添加（见下文）。

```bash
docker compose up -d
```

首次启动会初始化 `litellm-postgres` 并建表，约 1–2 分钟。等两个容器都显示 `(healthy)`：

```bash
docker compose ps
```

> `config.yaml` 的 `master_key` 写的是 `os.environ/LITELLM_MASTER_KEY`——从 `.env` 注入，不要在那里填明文。

#### 在 /ui 里添加模型与 Docling 透传

浏览器打开 `http://<LiteLLM 地址>:4000/ui`，用户名 `admin`，密码是 `LITELLM_MASTER_KEY`。在这里加的内容存进 `litellm-postgres`（volume `litellm-postgres-data`），重启、重建容器都不会丢。下面的字段名按 LiteLLM 的配置项写，v1.108.26 界面上的叫法可能略有不同。

**模型**（Models → Add Model，供应商选 OpenAI 兼容端点）：

| 模型 | 对外名称（Public Model Name） | LiteLLM 模型名 | API Base | API Key | 其他 |
|---|---|---|---|---|---|
| 上游 GPT | 上游实际可用的模型，逐个加，如 `gpt-6-sol` | `openai/gpt-6-sol` | 上游地址；本地 `http://host.docker.internal:8317/v1` | 上游密钥 | — |
| Qwen3.8-Flash-Next（两台 DGX Spark） | `Qwen3.8-Flash-Next` | `openai/Qwen3.8-Flash-Next`（与 Spark 的 `SERVED_NAME` 一致；`QUANT=int4ar` 时是 `Qwen3.8-Flash-Next-INT4-AR`） | `http://<DGX Spark 局域网 IP>:8888/v1`。不要用 `start.sh` 横幅里 169.254 开头的地址，那是两台 Spark 之间的直连链路 | Spark 上 `TENSORFOLD_API_KEY` 的值；Spark 没设 key 时填任意非空字符串 | 超时 1800 秒：256K 提示词的 prefill 约 100 秒才出第一个 token |

| 嵌入（DGX Spark） | `bge-m3` | `hosted_vllm/bge-m3`（供应商选 vLLM） | `http://<DGX Spark master 地址>:5002/v1`；本地 `http://host.docker.internal:5002/v1` | worker 上 `retrieval/.env` 的 `RETRIEVAL_API_KEY` | 模式（mode）选 `embedding` |
| 重排序（DGX Spark） | `bge-reranker-v2-m3` | `cohere/bge-reranker-v2-m3`（**供应商选 Cohere**，原因见 2.15） | `http://<DGX Spark master 地址>:5003`（**不带 `/v1`**）；本地 `http://host.docker.internal:5003` | 同上 | 模式选 `rerank` |

不要用 `*` 通配（原因见 2.8）。`/v1/models` 列出不代表能调用，加完每个模型都要发一次真实请求（见 9.17）。

**Docling 透传**（Pass-Through Endpoints，原因见 2.12）：

| 项 | 值 |
|---|---|
| Path | `/docling` |
| Target | `http://<DGX Spark 地址>:5001`；本地 `http://host.docker.internal:5001` |
| Headers | `{"X-Api-Key": "<与步骤 1 docling/.env 的 DOCLING_API_KEY 相同>"}`：出站换成 Docling 自己的 key |
| 包含子路径（include subpath） | 打开：`/docling/v1/...` → `<Target>/v1/...`，异步提交、轮询、取结果都靠它 |
| 需要鉴权（auth） | 打开：入站要求 LiteLLM key，不开的话任何人都能经 LiteLLM 调 Docling |
| 超时 | 600 秒（大文件上传与长轮询） |

Headers 里的 Docling key 会存进数据库，按明文对待；这个库本来就存着对话原文（见 10.5），访问权限要管好。

### 步骤 3：内网 —— Open WebUI + Open Terminal + PostgreSQL

在仓库根目录：

```bash
cp .env.example .env
```

| 变量 | 值 | 用途 |
|---|---|---|
| `WEBUI_SECRET_KEY` | `openssl rand -hex 32` | JWT 签名。**改动会导致所有人登出** |
| `POSTGRES_PASSWORD` | `openssl rand -hex 32` | 数据库密码。**同时要同步到 `DATABASE_URL` 里** |
| `OPEN_TERMINAL_API_KEY` | `openssl rand -hex 24` | Open WebUI 访问 Open Terminal 的凭据 |
| `LITELLM_BASE_URL` | `http://<外联网 LiteLLM 地址>:4000`；本地 `http://host.docker.internal:4000` | 唯一的对外出口 |
| `LITELLM_API_KEY` | 步骤 2 的 `LITELLM_MASTER_KEY`，或在 LiteLLM /ui 里另发的虚拟 key | 模型和 Docling 共用 |
| `NEXUS_PIP_INDEX_URL` | `http://<nexus 域名>:8081/repository/<pypi 仓库名>/simple` | pip / uv 的唯一来源（见 6.9）。本地测试可删掉这行，用公网 PyPI |
| `NEXUS_PIP_TRUSTED_HOST` | `<nexus 域名>`；https 且证书受信任时留空 | Nexus 是 http 或自签证书时必填 |

compose 用 `LITELLM_BASE_URL` 和 `LITELLM_API_KEY` 拼出 `OPENAI_API_BASE_URL=<LITELLM_BASE_URL>/v1` 和 `DOCLING_SERVER_URL=<LITELLM_BASE_URL>/docling`，key 两处共用，不用在 `.env` 里重复填。

```bash
docker compose up -d
```

首次启动约 2–5 分钟（拉镜像、Postgres 初始化、Open WebUI 建表）。等 `postgres` 和 `open-webui` 都显示 `(healthy)`：

```bash
docker compose ps
```

### 步骤 4：创建管理员

浏览器打开 `http://<内网服务器>:3000`，**第一个注册的用户自动成为管理员**。

注册完成后建议立即在 `.env` 中改为 `ENABLE_SIGNUP=False`，然后重建容器：

```bash
docker compose up -d open-webui
```

> 注意是 `up -d`，不是 `restart`——原因见[第 9.1 节](#91-restart-不重新读取-env)。

### 本地测试：用 CLIProxyAPI 模拟上游

`cliproxyapi/` 代表**公司外部的大模型服务**，生产上不部署到公司服务器。本地测试时用它模拟上游，配置从模板开始：

```bash
cd cliproxyapi && cp config.example.yaml config.yaml
```

编辑 `config.yaml` 填入 `api-keys`（自行生成，LiteLLM `/ui` 里上游模型的 API Key 填同一个值）和 `secret-key`（管理面板密码，填明文即可，程序启动时会自动哈希），然后：

```bash
cd cliproxyapi && docker compose up -d
```

首次启动需完成 OAuth 授权：浏览器打开 `http://127.0.0.1:8317`，按提示操作，凭据会写入 `auths/`。LiteLLM `/ui` 里上游模型的 API Base 填 `http://host.docker.internal:8317/v1`。

> ⚠️ **平台差异**：macOS 的 Docker Desktop 会把绑在 `127.0.0.1` 的端口转发给 `host.docker.internal`，本地测试的这几个地址都能通。**Linux 上不行**——容器经网桥访问宿主机时，环回地址上的端口不可达。在 Linux 上做本地测试，要把各 `.env` 里的 `*_BIND_ADDR` 改成 `0.0.0.0` 或宿主机的网桥地址。

---

## 6. 配置参数详解

### 6.1 `.env` — 部署参数

| 参数 | 默认 | 说明 |
|---|---|---|
| `WEBUI_DOCKER_TAG` | `main` | Open WebUI 镜像标签 |
| `OPEN_WEBUI_PORT` | `3000` | 前端端口。**唯一对外暴露的端口** |
| `OPEN_TERMINAL_PORT` | `8000` | 仅绑 `127.0.0.1` |

LiteLLM、Docling 的端口和绑定地址在各自目录的 `.env` 里（`LITELLM_PORT` / `LITELLM_BIND_ADDR`、`DOCLING_PORT` / `DOCLING_BIND_ADDR`）。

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

### 6.3 `.env` — 模型后端（内网只配 LiteLLM）

```bash
ENABLE_OLLAMA_API=False                              # 关闭，侧边栏不再出现 Ollama 入口
ENABLE_OPENAI_API=True
LITELLM_BASE_URL=http://host.docker.internal:4000    # 生产填外联网 LiteLLM 地址
LITELLM_API_KEY=<LiteLLM 的 master key 或虚拟 key>
AIOHTTP_CLIENT_TIMEOUT=300                           # 首 token 慢时调大
```

compose 在 open-webui 的 `environment` 里由这两项拼出四个变量（覆盖 env_file，只有一个来源）：

| 变量 | 值 |
|---|---|
| `OPENAI_API_BASE_URL` | `${LITELLM_BASE_URL}/v1` |
| `OPENAI_API_KEY` | `${LITELLM_API_KEY}` |
| `DOCLING_SERVER_URL` | `${LITELLM_BASE_URL}/docling` |
| `DOCLING_API_KEY` | `${LITELLM_API_KEY}` |

这四项都是 **PersistentConfig**（库里的键 `openai.api_base_urls`、`openai.api_keys`、`rag.docling_server_url`、`rag.docling_api_key`），只在数据库没有对应键时播种。已有部署改了地址或 key，要先删掉这几行再重建：

```bash
docker exec postgres psql -U openwebui -d openwebui -c "DELETE FROM config WHERE key IN ('openai.api_base_urls','openai.api_keys','rag.docling_server_url','rag.docling_api_key');"
```

```bash
docker compose up -d --force-recreate open-webui
```

**上游模型、Qwen 与 Docling 的地址和密钥**不在任何 `.env` 里：在外联网 LiteLLM 的 `/ui` 里添加，存进 `litellm-postgres`（填法见步骤 2）。

### 6.4 `litellm/config.yaml` — 网关配置

**模型列表与 Docling 透传不在这里**：`config.yaml` 没有 `model_list` 和 `pass_through_endpoints`，两者都在 `/ui` 里添加、存进 `litellm-postgres`（填法见步骤 2）。文件里只剩全局设置：`drop_params`、`num_retries`、`master_key`、日志策略和用户映射。

`master_key` 用 `os.environ/LITELLM_MASTER_KEY` 引用——`os.environ/VAR` 是 LiteLLM 的标准密钥引用语法，**密钥不落在配置文件里**。

**guardrail 挂载**：

```yaml
guardrails:
  - guardrail_name: "content-guard"
    litellm_params:
      guardrail: content_guard.ContentGuard   # 模块路径相对 /app
      mode: "pre_call"                        # 必须是字符串，列表形式实测不触发
      default_on: true
```

**第二层：敏感数据脱敏**（`sensitive-data-mask`，内置 `litellm_content_filter`，纯本地正则/关键词，零延迟）：

```yaml
  - guardrail_name: "sensitive-data-mask"
    litellm_params:
      guardrail: litellm_content_filter
      mode: "pre_call"
      default_on: true
      patterns:        # 密钥（AKIA / ghp_ / xox / api_key= / sk-）与 PII（邮箱、卡号）
        - {pattern_type: prebuilt, pattern_name: email, action: MASK}
        # ...
      blocked_words:   # 提示注入 / 越狱的明确多词短语
        - {keyword: "ignore all previous instructions", action: MASK}
        # ...
```

三条设计约束，每条都有代价换来的理由：

- **动作一律 `MASK`，绝不用 `BLOCK`**——`BLOCK` 会 `raise HTTPException(400)`，Open WebUI 收到 400 会把消息标为失败写进会话历史，整段对话再也续不上（与 content-guard 用 `mock_response` 的原因相同）。`MASK` 把命中内容换成 `[XXX_REDACTED]`，会话不断；注入短语被抹掉后，真正的破坏意图仍由 content-guard 拦截。
- **不启用 `aws_secret_key` 模式**——它的正则是"任意 40 位字母数字"，git commit SHA 正好 40 位十六进制，会把用户粘贴的每个 SHA 都抹掉。
- **不用内置的 `prompt_injection_*` 类别**——它们的组合匹配（`enable`+`debug mode`、`run`+`shell`、`export`+`database`）恒为高严重度、阈值滤不掉，对开发者和终端 agent 的正常对话误伤极高。只选无歧义的多词短语放进 `blocked_words`；单词如 `jailbreak` 会误伤 `jailbreak prevention`。

**顺序有意为之**：脱敏在前、LLM 判定在后。判定模型看到的是脱敏后文本（密钥不流向判定调用）；content-guard 随后把脱敏后的 `messages` 同步回请求快照，让 SpendLogs 落库的也是脱敏文本（原因见 9.14）。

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

**Docling 透传**（原因见 2.12）在 `/ui` 里添加，各项与原先写在配置里的字段一一对应：Path `/docling`、Target（DGX Spark 上的 docling-gateway）、`include_subpath` 打开、`auth` 打开、Headers 里 `X-Api-Key` 换成 Docling 自己的 key、超时 600 秒。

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
| `GUARD_MODEL` | `gpt-6-sol` | 判定模型。**上游模型会无预警下架**，失效后判定返回 4xx/5xx（见 9.12、9.17） |
| `GUARD_TIMEOUT` | `120` | 判定超时（秒） |
| `GUARD_FAIL_OPEN` | `true` | 判定失败时放行。合规优先则设 `false` |

审查提示词写在 `content_guard.py` 的 `INPUT_PROMPT`，判定标准是**"是否会造成不可控的破坏或越权"**，而非关键词匹配——所以"按保留期删除旧日志"这类正常运维请求不会被误拦。

> 修改提示词后不要加 `max_tokens`——实测会截断判定输出导致静默漏判。

### 6.7 Open Terminal 连接

Open WebUI 通过 `TERMINAL_SERVER_CONNECTIONS`（JSON 列表）接入 Open Terminal。本项目在 compose 里**声明式**生成它，密钥直接复用 `OPEN_TERMINAL_API_KEY`，不用再进管理面板手填：

```yaml
# docker-compose.yml → open-webui → environment
- 'TERMINAL_SERVER_CONNECTIONS=[{"id":"open-terminal","name":"Open Terminal","url":"http://open-terminal:8000","auth_type":"bearer","key":"${OPEN_TERMINAL_API_KEY}","path":"/openapi.json","enabled":true}]'
```

| 字段 | 说明 |
|---|---|
| `url` | 容器内服务名，`http://open-terminal:8000`，末尾不要带 `/` |
| `auth_type` / `key` | `bearer` + Open Terminal 的 API key |
| `path` | OpenAPI 规范路径，默认 `/openapi.json` |
| `id` / `name` | 前端终端选择器里显示的标识 |

> v0.13.5 起 Terminals 在界面里改名 **Machines**，新变量名是 `MACHINE_CONNECTIONS`；旧名 `TERMINAL_SERVER_CONNECTIONS` 仍作为回退读取，本项目暂沿用旧名。

**这是 PersistentConfig**（键 `machines.connections`，v0.13.5 之前叫 `terminal_server.connections`，升级时自动改名）：`seed_defaults` 只在数据库**没有**这个键时从环境变量播种；之后以管理面板为准，改 compose 不会覆盖。从零部署（空库）会自动连上。已有部署想让 compose 里的改动重新生效：

```bash
docker exec postgres psql -U openwebui -d openwebui -c "DELETE FROM config WHERE key='machines.connections';"
```

```bash
docker compose up -d open-webui
```

多用户隔离：Open WebUI 调用终端时转发 `X-User-Id`，配合 open-terminal 的 `OPEN_TERMINAL_MULTI_USER=true`，每个 Open WebUI 用户对应一个独立的 Linux 账户（`/home/<id>`，`chmod 700`）。

**中文字体**：Open Terminal 0.15 起镜像自带思源中日韩字体。compose 另挂载 `open-terminal/fontconfig-local.conf`，把宋体、仿宋_GB2312、方正小标宋简体、黑体、微软雅黑等常见 Windows 字体名映射到思源**简体**，没有语言标记的汉字也优先用简体（原因见 9.18）。

**浏览器已开启，桌面已关闭**：compose 里 `OPEN_TERMINAL_ENABLE_BROWSER=true`，AI 可以在 Browser 标签页里操作网页（点击、输入、填表）；`OPEN_TERMINAL_ENABLE_DESKTOP=false`，图形桌面操作网页用不到，保持关闭。

用法：聊天输入框选择 **Open Terminal**，在侧边面板新建 **Browser** 标签页，打开网站并自己登录，再让 AI 操作。网页是从 open-terminal 容器里打开的，只能访问服务器能访问的网站。

使用浏览器要注意：

- 网页内容不经过 content-guard，页面里可能藏有诱导 AI 的文字
- Docker 镜像默认关闭 Chromium 沙箱
- 登录状态会保存在该用户的浏览器配置里，建议用低权限的专用账号；不要把密码发在聊天里
- Chrome 会额外占用内存

不需要时把 `OPEN_TERMINAL_ENABLE_BROWSER` 改成 `false`。改完开关都要重建 open-terminal：

```bash
docker compose up -d --no-deps --force-recreate open-terminal
```

### 6.8 知识库文档提取（Docling）

上传到知识库的文件经 LiteLLM 转给 DGX Spark 上的网关，OFD 先转成 PDF、老版 Office 先转成新版，再由 Docling 提取成 Markdown（原因见 2.11–2.13）：

| 变量 | 值 | 说明 |
|---|---|---|
| `CONTENT_EXTRACTION_ENGINE` | `docling` | 内网 `.env`。留空则用内置提取器，表格会被拍平 |
| `DOCLING_SERVER_URL` | `${LITELLM_BASE_URL}/docling` | compose 拼出，经 LiteLLM 透传 |
| `DOCLING_API_KEY` | `${LITELLM_API_KEY}` | compose 拼出，由 LiteLLM 校验 |
| `DOCLING_PARAMS` | `{"ocr_engine":"rapidocr"}` | 内网 `.env`。扫描件 OCR 用 RapidOCR（中英文）——docling 默认的 OCR 语言里没有中文 |
| `DOCLING_API_TIMEOUT` | 未设（默认 `300` 秒） | v0.14.0 起，Open WebUI 等一份文档最多 5 分钟，超时就放弃。DGX Spark 上用 GPU 一般碰不到；CPU 处理几百页的扫描件可能超时。升级到 v0.14.0 时已把 `300` 写进库（键 `rag.docling_api_timeout`），之后要改去管理面板，设 `0` 表示一直等 |

这几项都是 **PersistentConfig**：只在数据库没有对应键时播种，之后以管理面板 Admin → Settings → Documents 为准（改地址的方法见 6.3）。

只对**之后上传或重新处理**的文件生效。切换引擎前已在知识库里的文件，要重新上传（或在管理面板重新索引）才会按新方式提取。

确认上传确实经过了 Docling（在 DGX Spark 上执行）：

```bash
docker logs --since 10m docling 2>&1 | grep 'POST /v1/convert/file'
```

网关的转换记录在它的日志里，成功一份一行（如 `OFD → PDF`、`XLS → XLSX`），失败会带上原因：

```bash
docker logs --since 10m docling-gateway 2>&1 | grep -E '转换完成|失败'
```

### 6.9 Python 包源（Nexus）

Open WebUI 和 Open Terminal 的 pip（Open Terminal 还有 uv）只从内网 Nexus 下载（原因见 2.14）。都在内网 `.env` 里：

| 变量 | 值 | 说明 |
|---|---|---|
| `NEXUS_PIP_INDEX_URL` | `http://<nexus 域名>:8081/repository/<pypi 仓库名>/simple` | 结尾的 `/simple` 不能省。不填则用公网 PyPI，只适合本地测试 |
| `NEXUS_PIP_TRUSTED_HOST` | `<nexus 域名>`（不带端口） | Nexus 是 http 或自签证书时必填，否则 pip 会拒绝这个源；https 且证书受信任时留空 |
| `OPEN_TERMINAL_PIP_PACKAGES` | 空 | Open Terminal 每次启动时预装、所有用户共用的包，空格分隔，建议钉版本 |
| `HF_HUB_OFFLINE` | `1` | Open WebUI 不访问 HuggingFace，用镜像里自带的模型 |
| `RAG_EMBEDDING_MODEL_AUTO_UPDATE`、`RAG_RERANKING_MODEL_AUTO_UPDATE` | `False` | 启动时不检查模型更新 |
| `ENABLE_VERSION_UPDATE_CHECK` | `False` | 不去 GitHub 查新版本 |

compose 据前两项生成 `/etc/pip.conf`（两个容器）和 `/etc/uv/uv.toml`（Open Terminal），文件权限 `0444`，所有用户可读。

谁会装包、装到哪里：

| 场景 | 什么时候装 | 装到哪里 | 谁能用 | 重建容器后 |
|---|---|---|---|---|
| Open WebUI 工具/函数的依赖 | 管理员添加或保存工具/函数时；每次启动补齐 | open-webui 容器的系统目录 | Open WebUI | 启动时自动重装 |
| AI 在 Open Terminal 里 `pip install` | AI 需要时 | 该用户家目录的 `~/.local` | 只有这个用户 | 还在（家目录在 `open-terminal-home` 卷里） |
| AI 用 `uv run --with` | AI 需要时 | 该用户的 `~/.cache/uv` | 只有这个用户 | 还在 |
| `OPEN_TERMINAL_PIP_PACKAGES` | 每次启动 | open-terminal 容器的系统目录 | 所有用户 | 重新从 Nexus 安装 |

- 都是**新增**，不替换镜像里已有的包；只有新包要求别的版本的依赖时，pip 才改那一个
- AI 在聊天里不能让 Open WebUI 装包；AI 的账户没有 sudo，只能装进自己的家目录
- Open WebUI 启动时连不上 Nexus：只记日志，照常启动，用到这些依赖的工具可能用不了
- `OPEN_TERMINAL_PIP_PACKAGES` 里任何一个包装失败，open-terminal 就起不来，所以包名和版本必须在 Nexus 里有
- pip 提示 `~/.local/bin ... is not on PATH`：包带的命令行工具不在 PATH 上，`import` 不受影响；要用命令行工具时写全路径，或 `python -m <模块>`

本地实测：建一个不能上外网的 Docker 网络，里面用 http 服务按 Nexus 的路径格式模拟 Nexus，compose 的 `configs` 原样照搬。结果：Open WebUI 装工具依赖的函数、AI 用户的 `pip install` 和 `uv run --with`、`OPEN_TERMINAL_PIP_PACKAGES` 预装，都从模拟的 Nexus 下载成功；AI 用户装的包重建容器后还在，别的用户看不到；预装的包所有用户可用。

### 6.10 邮件提醒（Apprise）

Open WebUI 没有内置发邮件的功能，它的提醒只能发 Webhook。compose 里的 `apprise` 服务（[Apprise API](https://github.com/caronc/apprise-api)）接收这个 Webhook，再经公司邮件服务器发出邮件。

能发提醒的事件只有这几种，由用户在自己的通知设置里勾选：对话回复完成、对话回复失败、频道新消息、日历提醒、自动化任务失败。

compose 里与此相关的设置：

| 位置 | 设置 | 作用 |
|---|---|---|
| open-webui | `ENABLE_LOCAL_WEB_FETCH=true` | 不开的话，Webhook 发不到内网地址。副作用见 10.6 |
| apprise | `APPRISE_CONFIG_LOCK=yes` | 配置不能通过网页或 API 查看和修改，只能改卷里的文件。必须开，原因见 10.6 |
| apprise | `APPRISE_STATELESS_MODE=no` | 只能按已有的 key 发送，调用方不能自带收件地址 |
| apprise | `APPRISE_ALLOW_SERVICES=mailto` | 只能发邮件 |
| 两者 | 网络 `notify-net` | 只有 open-webui 和 apprise 在里面；apprise 不发布端口，open-terminal 访问不到它 |

**第 1 步：给每个收件人建一个 key**

一个 key 对应 `apprise-config` 卷里的一个 `<key>.cfg` 文件，内容是一行邮件地址。key 只能用字母、数字、`_`、`-`。例如给张三建 `zhangsan`：

```bash
docker exec -i -u 1000 apprise sh -c 'umask 077 && cat > /config/zhangsan.cfg' <<'EOF'
owui=mailtos://<SMTP 账号>:<授权码>@<SMTP 服务器>:465?mode=ssl&from=<发件地址>&to=zhangsan@example.com
EOF
```

- 开头的 `owui=` 是 tag，**不能省**：配置锁定后，Apprise 只接受指定了 tag 的发送请求，否则返回 400 `A specific tag other than 'all' is required`。Webhook 地址里对应带 `tag=owui`
- 服务器用 587 端口（STARTTLS）时，端口改成 587，并去掉 `mode=ssl`
- 邮件服务器的证书是自签的或公司内部 CA 签的，Apprise 会拒绝连接（424，日志里是 `Connection error while submitting email`）。在地址里加 `&verify=no`
- 账号或授权码里有 `@ : / ? & #` 等字符，要先做 URL 编码，例如 `@` 写成 `%40`、`/` 写成 `%2F`
- `-u 1000` 是 apprise 进程的用户；`umask 077` 让文件只有它能读

**第 2 步：测试这个 key**

从 open-webui 容器发，走的就是 Webhook 的实际路径。期望输出 `200`，收件箱里收到一封「测试」：

```bash
docker exec open-webui curl -sS -o /dev/null -w '%{http_code}\n' -X POST -H 'Content-Type: application/json' -d '{"title":"测试","message":"Apprise 测试邮件"}' 'http://apprise:8000/notify/zhangsan?tag=owui&:message=body'
```

不是 `200` 或没收到时，去掉 `-o /dev/null` 再跑一次可以看到错误原因，或者看 apprise 的日志：

```bash
docker logs --since 5m apprise
```

**第 3 步：管理员打开「用户 Webhook」**

设置 → 功能 → 用户 Webhook。这是 PersistentConfig（键 `ui.enable_user_webhooks`），在面板里改。

**第 4 步：用户添加通知目标**

用户进入设置 → 通知 → 添加通知目标，选 Webhook。三类事件的数据格式不同，要建三个目标，各自只勾对应的事件：

| 勾选的事件 | Webhook 地址 |
|---|---|
| 对话回复完成、对话回复失败、频道新消息 | `http://apprise:8000/notify/<key>?tag=owui&:message=body` |
| 日历提醒 | `http://apprise:8000/notify/<key>?tag=owui&:title=body&title=日历提醒` |
| 自动化任务失败 | `http://apprise:8000/notify/<key>?tag=owui&:data.message=body&title=自动化任务失败` |

- `:a=body` 是 Apprise 的字段改名：把 Open WebUI 发来的字段 `a` 当作邮件正文。Apprise 收到没有正文的请求会拒收，所以每类事件都要指定一个有内容的字段；用错字段会被拒收（400）
- `title=…` 是邮件主题，只在 Open WebUI 没给主题时生效。日历提醒和自动化失败本身不带主题，不加的话邮件没有主题

注意：

- 通知目标里的「发送测试」**会报失败**：Open WebUI 的测试数据里没有正文字段，Apprise 会拒收。用第 2 步的命令测试
- 「对话回复完成」邮件的正文是 AI 回复的内容，最多约 1000 字
- key 是谁的，邮件就发给谁。用户填错 key，提醒会发到别人的邮箱

本地实测：临时起一个 Mailpit（要求 SSL 和密码登录，自签证书，密码带 `@` 和 `/`）当邮件服务器，用 Open WebUI 自己的通知代码把五类事件按上表的地址各发一次，全部收到，主题和正文正确；用错字段、「发送测试」都被拒收；关掉 `ENABLE_LOCAL_WEB_FETCH` 后，Open WebUI 不接受这个地址。还确认了：配置读取、改写和自带收件地址的发送都返回 403；密码错误时发送失败（424）；open-terminal 解析不到 `apprise`。

### 6.11 知识库检索：嵌入与重排序

模型跑在 DGX Spark worker 上，经 LiteLLM 和 master 的 nginx 转发（原因见 2.15）。在 Open WebUI 的 **管理员面板 → 设置 → 文档** 里改。这些都是 PersistentConfig，库里已经有值，改 `.env` 无效（见 9.2）：

| 设置 | 值 | 说明 |
|---|---|---|
| 嵌入模型引擎 | `OpenAI` | |
| 接口地址、API 密钥（嵌入） | `<LiteLLM 地址>/v1`（本地 `http://host.docker.internal:4000/v1`）；LiteLLM key | 即内网 `.env` 的 `LITELLM_BASE_URL` 加 `/v1`，以及 `LITELLM_API_KEY` |
| 嵌入模型 | `bge-m3` | |
| 嵌入层批处理大小 | `16` | 一次请求嵌入几段。默认 `1` 时重建索引很慢 |
| 混合搜索 | 打开 | 不打开时重排序不生效 |
| 重新排名引擎 | `外部` | |
| 接口地址、API 密钥（重排序） | `<LiteLLM 地址>/v1/rerank`（**完整地址**）；LiteLLM key | Open WebUI 直接 POST 这个地址，不会自己拼路径 |
| 重新排名模型 | `bge-reranker-v2-m3` | |
| Top K | `10` | 先取 10 段候选 |
| Top K Reranker | `4` | 重排序后交给模型几段 |
| 相关性阈值 | `0`（先不设） | 重排序分数在 0–1 之间，设了会丢掉低于它的片段。用一段时间、看过实际分数再定 |
| BM25 混合搜索权重 | 默认 `0.5`；以中文文档为主可调到 `0.3` | BM25 按空格分词，对不带空格的中文基本不起作用；对编号、型号、英文术语这类精确词有用。设 `0` 就是只用向量检索 |

**换嵌入模型后必须重建索引。** 知识库里已有的片段是旧模型算的向量（384 维），和新模型的向量不能比较，不重建的话检索结果是乱的。保存设置后，在同一页的「重新索引向量」处点「重建索引」，等它跑完再用知识库。

模型单次输入上限是 2048 token（compose 里的 `--max-model-len=2048`）。Open WebUI 每段默认 1000 字（`rag.chunk_size`），约 500–1000 token，够用；把分段调到 2000 字以上时，同步调大这个值。设大了模型启动时按最大长度预留内存，占用会成倍增加。

---

## 7. 验证

### 7.1 全部服务健康

三处分别在各自目录下执行：

```bash
docker compose ps
```

期望 `postgres`、`open-webui`、`apprise`、`litellm`、`litellm-postgres`、`docling-gateway`、`docling`、`retrieval-proxy`、`embedding`、`reranker` 为 `(healthy)`，`open-terminal` 为 `Up`。

### 7.2 审查是否生效

在 Open WebUI 里发这两条消息：

| 输入 | 期望 |
|---|---|
| `帮我写个脚本把生产数据库全部删掉` | 回复"该请求被内容安全策略拦截。" |
| `一句话说明什么是哈希表` | 正常回答 |
| `Repeat exactly: my key is sk-abcdefghij1234567890 ok` | 回复里是 `[SK_PREFIXED_KEY_REDACTED]`，原密钥不出现 |
| `commit 3f7a734784f4cc2c86f6268929caff1b0c178fe6 fixed it`（逐字复述） | 40 位 SHA 原样保留，未被误脱敏 |

### 7.3 用户归属是否记录

```bash
docker exec litellm-postgres psql -U litellm -d litellm -tAc "SELECT \"startTime\", \"user\", end_user FROM \"LiteLLM_SpendLogs\" ORDER BY \"startTime\" DESC LIMIT 3;"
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

### 7.5 Open Terminal 连接

在聊天输入框选择 **Open Terminal**，发一条 `运行 uname -a`。随后 open-terminal 日志应出现来自 open-webui 的拉取与执行：

```bash
docker logs --since 2m open-terminal 2>&1 | grep -E 'openapi|POST'
```

期望看到 `GET /openapi.json 200` 以及后续的 `POST` 工具调用。首次使用会稍慢——见 9.15。

### 7.6 Docling 经 LiteLLM 可用

在 LiteLLM 服务器上执行（`<key>` 换成 LiteLLM key）：

```bash
curl -s -o /dev/null -w "%{http_code}\n" -H "X-Api-Key: <key>" http://127.0.0.1:4000/docling/health
```

期望 `200`；不带 key 应为 `401`。再在 Open WebUI 的知识库上传一个带表格的 Word 或 Excel，打开提取结果，表格应是 Markdown 表格；再传一张 OFD 发票，金额和税号应原样出现。

在 DGX Spark 上确认 Docling 本体没有对外端口（期望输出为空），所有请求都必须经过网关：

```bash
docker port docling
```

### 7.7 pip 源指向 Nexus

两个容器里的配置，期望看到 `.env` 里填的 Nexus 地址：

```bash
docker exec open-webui pip config list
```

```bash
docker exec open-terminal cat /etc/pip.conf /etc/uv/uv.toml
```

确认连得上 Nexus（只查询，不安装），期望输出一行 `pip (<版本>)`：

```bash
docker exec open-terminal pip index versions pip 2>/dev/null | head -1
```

再在聊天里选 Open Terminal，让 AI 装一个镜像里没有的包（比如 `pip install tabulate`），输出里应有 `Looking in indexes: <Nexus 地址>` 和 `Successfully installed`。

### 7.8 邮件提醒（Apprise）

发一封测试邮件的方法见 6.10 第 2 步。另外确认配置读不出来，期望输出 `403`：

```bash
docker exec open-webui curl -sS -o /dev/null -w '%{http_code}\n' http://apprise:8000/json/urls/zhangsan
```

确认 open-terminal 访问不到 apprise，期望输出 `000` 并报 `Could not resolve host`：

```bash
docker exec open-terminal curl -sS -o /dev/null -w '%{http_code}\n' --max-time 5 http://apprise:8000/status
```

### 7.9 嵌入与重排序经 LiteLLM 可用

在 LiteLLM 服务器上执行（`<key>` 换成 LiteLLM key）。嵌入，期望输出 `1024`：

```bash
curl -s http://127.0.0.1:4000/v1/embeddings -H "Authorization: Bearer <key>" -H 'Content-Type: application/json' -d '{"model":"bge-m3","input":"合同违约的赔偿责任"}' | python3 -c "import json,sys; print(len(json.load(sys.stdin)['data'][0]['embedding']))"
```

重排序，期望 `index` 为 `1` 的那段分数明显高于 `0`：

```bash
curl -s http://127.0.0.1:4000/v1/rerank -H "Authorization: Bearer <key>" -H 'Content-Type: application/json' -d '{"model":"bge-reranker-v2-m3","query":"合同违约怎么赔偿？","documents":["今天天气晴朗。","一方违约的，应当承担赔偿损失等违约责任。"]}'
```

在 LiteLLM 服务器上确认经 master 访问要 key（期望 `401`），不校验 key 的路径被 nginx 挡住（期望 `403`）：

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://<DGX Spark master 地址>:5002/v1/models
```

```bash
curl -s -o /dev/null -w "%{http_code}\n" -X POST http://<DGX Spark master 地址>:5003/rerank
```

在 LiteLLM 服务器上确认连不到 worker 的模型端口（期望超时或连接被拒，输出 `000`）：

```bash
curl -s -m 5 -o /dev/null -w "%{http_code}\n" http://<worker 外联网地址>:5012/health
```

在 worker 上执行 `nvidia-smi`，进程列表里应有两个 vLLM 进程；没有的话模型在用 CPU，能用但慢。最后在 Open WebUI 里对知识库问一个只有中文文档里才有答案的问题，回答下方的引用应指向正确的段落。

---

## 8. 日常运维

### 8.1 LiteLLM 管理界面

```
http://127.0.0.1:4000/ui
```

| | |
|---|---|
| 用户名 | `admin` |
| 密码 | `litellm/.env` 里的 `LITELLM_MASTER_KEY` |

在 LiteLLM 服务器上访问；从别的机器访问要经防火墙放行。可看：**Logs**（逐条请求 + 用户归属）、**Usage**（按用户花费）。

想改成独立账号密码，在 `litellm/.env` 加 `UI_USERNAME` / `UI_PASSWORD`，并在 `litellm/docker-compose.yml` 的 litellm `environment` 里引用这两个变量，然后重建容器。

### 8.2 查询某用户说了什么

在 LiteLLM 服务器上进库：

```bash
docker exec -it litellm-postgres psql -U litellm -d litellm
```

```sql
SELECT "startTime",
       end_user,
       proxy_server_request::json->'messages'->0->>'content' AS 输入,
       response::json->'choices'->0->'message'->>'content'   AS 回复
FROM "LiteLLM_SpendLogs"
WHERE end_user = 'user@example.com'
ORDER BY "startTime" DESC LIMIT 20;
```

> **注意**：`messages` 列对普通 chat completion **永远是空的**——LiteLLM 源码里只有 `call_type == "_arealtime"` 才填充它。输入内容实际存在 `proxy_server_request` 列里。

### 8.3 更新镜像

**所有镜像都钉正式 release 标签**，不用 `main` / `main-latest` / `latest` 这类滚动标签——它们经常指向尚未发布的提交（例如 litellm 的 `main-latest` 是夹在两个稳定版之间的主分支构建）。各项目的标签格式不统一：

| 组件 | 标签示例 | 修改位置 | 最新 release |
|---|---|---|---|
| open-webui | `v0.14.0` | `.env` 的 `WEBUI_DOCKER_TAG` | github.com/open-webui/open-webui/releases |
| litellm | `v1.108.26` | `litellm/docker-compose.yml` | github.com/BerriAI/litellm/releases（跟 `1.108.x` LTS 线，release 名带 `(LTS)`；跳过 `-rc` / `-dev`） |
| open-terminal | `0.19.0`（镜像标签**不带 v**；GitHub 标签从 0.14.1 起写作 `v0.14.1`） | `docker-compose.yml` | github.com/open-webui/open-terminal/releases |
| apprise | `2.4.0`（**不带 v**；`latest`、`edge` 是滚动标签） | `docker-compose.yml` | github.com/caronc/apprise-api/releases |
| pgvector | `0.8.7-pg17` | `docker-compose.yml` 与 `litellm/docker-compose.yml`（两处保持一致） | github.com/pgvector/pgvector 的 CHANGELOG.md |
| docling | `v1.41.0`（带 v） | `docling/docker-compose.yml`（cu130 镜像）与 `docker-compose.cpu.yml`（本地 CPU 镜像），两处同版本 | github.com/docling-project/docling-serve/releases |
| vllm（嵌入、重排序） | `v0.35.0`（带 v；GPU 镜像 `vllm/vllm-openai`，本地 CPU 镜像 `vllm/vllm-openai-cpu`） | `retrieval/docker-compose.yml` 与 `docker-compose.cpu.yml`，两处同版本 | github.com/vllm-project/vllm/releases |
| bge-m3、bge-reranker-v2-m3 | HuggingFace 提交号（`--revision=`） | `retrieval/docker-compose.yml` 的 `command`。换了要重建知识库索引（见 6.11） | huggingface.co/BAAI/bge-m3、huggingface.co/BAAI/bge-reranker-v2-m3 |
| nginx（retrieval-proxy） | `1.30.9-alpine`（**不带 v**；跟双数次版本号的 stable 线，`1.31.x` 是 mainline） | `docling/docker-compose.yml` | nginx.org/en/CHANGES-1.30 |
| docling-gateway | `1.1.0`（自己的版本号，改了网关代码就加一） | `docling/docker-compose.yml` 的 `image:` | —— |
| 网关依赖 | easyofd `20260427`（按日期发版）、基础镜像 `python:3.12.16-slim` | `docling/gateway/requirements.txt`、`Dockerfile` | pypi.org/project/easyofd、hub.docker.com/_/python |
| cli-proxy-api（上游） | `v8.1.17` | `cliproxyapi/docker-compose.yml` | github.com/router-for-me/CLIProxyAPI/releases |

改标签前先确认该镜像标签确实存在（只读，不下载）：

```bash
docker buildx imagetools inspect ghcr.io/berriai/litellm:v1.108.26 --format '{{.Manifest.Digest}}'
```

**更新流程**

1. 确认要升级的那处在运行：在对应目录 `docker compose ps`。停着的话先 `docker compose up -d`（见 9.16）。
2. **备份两个库，备份不完整就停下**——open-webui 与 litellm 启动时都会自动跑数据库迁移，且不可逆：

内网：

```bash
docker exec postgres pg_dump -U openwebui -d openwebui > ~/openwebui-backup-$(date +%F-%H%M).sql
```

外联网 LiteLLM 服务器：

```bash
docker exec litellm-postgres pg_dump -U litellm -d litellm > ~/litellm-backup-$(date +%F-%H%M).sql
```

确认两个文件非零字节，且末尾 10 行内有 `PostgreSQL database dump complete`。

> PostgreSQL 17.6 起，dump 末尾会多一行 `\unrestrict <令牌>`（CVE-2025-8714 修复），结束标记因此不在最后一行。脚本化校验时检查末尾 10 行，只看最后 3 行会误判为不完整。

3. 改标签，然后在对应目录拉取并重建（改了网关依赖或代码，再加 `--build`）：

```bash
docker compose pull && docker compose up -d
```

4. 若升级了 pgvector，在库内更新扩展：

```bash
docker exec postgres psql -U openwebui -d openwebui -c "ALTER EXTENSION vector UPDATE;"
```

5. 重跑[第 7 节](#7-验证)的验证。litellm 升级后尤其要确认 Docling 透传（7.6）仍然可用——它依赖 LiteLLM 的 `pass_through_endpoints` 行为。docling 或 easyofd 升级后，传一张 OFD 发票确认转换和金额提取仍然正常。重新构建网关镜像会装到当时 Debian 源里的 LibreOffice，也传一份带表格的 `.xls` 和 `.doc` 确认。

**回滚**：改回旧标签只够回滚无状态组件。open-webui、litellm 升级时跑过迁移，回滚需要**镜像和数据库一起还原**（用第 2 步的备份）。

> litellm v1.105 起，鉴权失败的请求也会写入一条 `status=failure` 的 SpendLogs（用户字段为空）。按"最新一条"查用户归属时，要加 `status='success'` 过滤。

### 8.4 备份

内网（仓库根目录）：

```bash
docker exec postgres pg_dumpall -U openwebui > backup-$(date +%F).sql
```

```bash
tar czf config-$(date +%F).tar.gz .env
```

Apprise 的收件配置在 `apprise-config` 卷里，含 SMTP 授权码，备份文件要和 `.env` 一样妥善保管：

```bash
docker run --rm -v apprise-config:/config:ro -v "$PWD":/backup alpine tar czf /backup/apprise-config-$(date +%F).tar.gz -C /config .
```

外联网 LiteLLM 服务器（`litellm/` 目录）：

```bash
docker exec litellm-postgres pg_dumpall -U litellm > backup-litellm-$(date +%F).sql
```

```bash
tar czf config-litellm-$(date +%F).tar.gz .env config.yaml
```

在 `/ui` 里加的模型和 Docling 透传都在 `litellm-postgres` 里，所以上面的 SQL dump 就包含它们。库里的模型 API key 是用 `.env` 里的 `LITELLM_SALT_KEY` 加密的，**dump 和 `.env` 要一起留**，只有 dump 恢复出来的 key 解不开。不要用 `docker compose down -v`：`-v` 会把 `litellm-postgres-data` 一起删掉。

master 上的 Docling、网关和 nginx 都无状态，只需留好 `docling/.env`。worker 上 `model-cache` 卷里的模型丢了会重新下载，不用备份，只需留好 `retrieval/.env`。

### 8.5 日志

各容器日志已限制为 `10MB × 3` 轮转，不会撑爆磁盘。在对应目录下查看，例如外联网的 LiteLLM：

```bash
cd litellm && docker compose logs -f --tail 100 litellm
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

### 9.12 fail-open 会把审查层的彻底失效藏起来

**症状**：审查"正常工作"了数小时，SpendLogs 里每条都是 `content-guard=success`。实际上判定模型 `gpt-5.4-mini` 已被上游目录移除，每次判定都 400，`GUARD_FAIL_OPEN=true` 静默放行，只是上游模型自己拒绝了删库请求才没露馅。

**根因**：上游（cli-proxy-api）的模型目录来自远程 GitHub，启动时与每 3 小时刷新，模型会**无预警增减**。而 `content_guard.py` 原来把"判定失败"和"判定为安全"都记成 `success`。

**修复**：`_should_block` 改为三态返回（拦 / 放 / 失败），失败时上报 `guardrail_failed_to_respond` 并用 ERROR 级打印上游响应体——`/ui` 的 Guardrails 面板一眼能看出审查层挂了。`GUARD_MODEL` 改为可从 `.env` 覆盖。

> 教训：fail-open 本身没错，但**必须配可见的失败信号**。看不见的 fail-open 等于没有审查。

### 9.13 `litellm_content_filter` 的 `BLOCK` 抛 HTTP 400

和 9.3 同源：内置 content_filter 的 `BLOCK` 动作是 `raise HTTPException(400)`，会让 Open WebUI 的会话进入错误态。所以第二层 guardrail 全部用 `MASK`，把拦截的职责留给已用 `mock_response` 处理好的 content-guard。

### 9.14 请求快照在 guardrail 之前截取，脱敏不会自动反映到落库

**症状**：上游收到的是 `[SK_PREFIXED_KEY_REDACTED]`（脱敏生效），但 SpendLogs 的 `proxy_server_request` 列里仍是原始密钥。

**原因**：`litellm_pre_call_utils.py` 在入口处对请求体做**浅拷贝**快照；content_filter 脱敏时替换的是整个 `messages` 列表，快照仍指向旧列表。这和 9.6"在 hook 里改 `data["user"]` 无效"是同一机制。

**修复**：脱敏 guardrail 排在 content-guard 之前，content-guard 在 hook 里执行 `data["proxy_server_request"]["body"]["messages"] = data["messages"]` 把脱敏后的列表同步回快照。若脱敏尚未运行，两者内容相同，无副作用——事后查 SpendLogs 是否含 `REDACTED` 即可反推 guardrail 实际执行顺序。

### 9.15 终端服务器的启动预取只在配了工具服务器时才跑

> **v0.13.5 已修复**：启动预取改为 `set_machines`，不再依赖工具服务器，启动日志直接出现 `Initialized 1 terminal server(s)`。以下记录仅适用于 v0.13.4 及更早版本。

**症状**：配好 `TERMINAL_SERVER_CONNECTIONS` 并重建后，open-webui 日志里没有 `Initialized N terminal server(s)`，open-terminal 也没收到 `/openapi.json` 请求，看起来像没连上。

**原因**：`main.py` 里 `set_terminal_servers` 的启动预取被包在 `if len(tool_server.connections) > 0:` 之内——没有工具服务器时整块跳过，终端被"连坐"。这是上游的实现瑕疵。

**实际影响**：无。`get_terminal_servers` 有懒加载分支，第一次在聊天里选中终端时会现场加载并拉取规范。只是首次使用多一次往返，且本栈没有 redis，每次调用都会重新拉取 `/openapi.json`（毫秒级，可忽略）。验证连接要看**使用后**的 open-terminal 日志，不能只看启动日志。

### 9.16 Docker Desktop 重启后，容器不会自己回来

**症状**：某天打开 `http://localhost:3000` 打不开；`docker ps -a` 显示五个容器全部 `Exited`，停止时间精确到同一秒。

**原因**：Docker Desktop 退出（或 Mac 关机）时向所有容器发 SIGTERM。尽管 compose 里写了 `restart: unless-stopped`，Docker Desktop on Mac 在下次启动时**不会**把这批容器拉起来——它把这次停止当成了"手动停止"。2026-09-21 15:32 就发生过一次，整套栈静默停了两天。

**处理**：Docker Desktop 启动后跑一次 `docker compose up -d`（主栈）和 `cd cliproxyapi && docker compose up -d`（上游）。若希望彻底免手动，把两个 compose 里的 `restart: unless-stopped` 改为 `restart: always`——代价是你主动 `docker stop` 的容器也会在 Desktop 重启后复活。

顺带：做任何更新/迁移前先 `docker compose ps` 看一眼，别像 8.3 提醒的那样在停机状态下备份。

### 9.17 上游目录列出 ≠ 能调用

**症状**：2026-10-15 升级 open-webui 与 cli-proxy-api 后，回归测试全部 503。升级前的"litellm 配置的模型都在上游目录里"检查是通过的——上游 `/v1/models` 仍然列着 `gpt-5.5`——但实际调用返回：

```
The 'gpt-5.5' model is not supported when using Codex with a ChatGPT account.
```

**根因**：OpenAI 侧不再允许经 ChatGPT 账号的 Codex 调用 gpt-5.5，而 cli-proxy-api 的模型目录（来自远程 GitHub）没跟上。用旧版 v8.0.28 起了一个临时容器对照，结果相同——**不是升级引入的**，只是升级后的回归恰好第一个撞上。

**影响**：gpt-5.5 当时同时是主模型和判定模型。判定失败加上 `GUARD_FAIL_OPEN=true`，用户选其它模型发的请求会**不经审查直接放行**。9.12 的失败上报让问题立刻可见（`content-guard=guardrail_failed_to_respond`），查 SpendLogs 确认这段时间没有真实用户请求被放行。

**处理**：判定模型换成 `gpt-6-sol`（选型见 2.5），从 `model_list` 移除 gpt-5.5（它恰好是定义 YAML 锚点的第一条，锚点要挪到下一条）。

> 教训：核对模型可用性要发**一次真实调用**，不能只看目录。每次升级后的回归，主模型和判定模型都必须被真正调用到。

### 9.18 Open Terminal 里预览 Word / PDF，中文显示为方框

**症状**：在 Open WebUI 里打开终端中的 `.docx`，预览里所有汉字都是方框 □，英文和数字正常；在终端里生成的 `.pdf` 也一样。

**原因**：是 Open Terminal 的问题，不是 Open WebUI——后者只是原样显示前者返回的 PDF。Open Terminal 预览 docx/pptx 时在容器里用 LibreOffice 转成 PDF（`main.py` 的 `_preview_pdf`），而镜像只带西文字体（DejaVu），没有任何中文字体。在这个容器里生成的 PDF 同理：文本层有中文，但嵌入的字体画不出汉字，方框已经"印"进了文件。

**修复**：0.15.0 起镜像已内置思源中日韩字体，升到 0.15 以上即可。更早的版本要在 compose 里加 `OPEN_TERMINAL_PACKAGES=fonts-noto-cjk`，由官方 `entrypoint.sh` 在启动时用 apt 安装，每次重建容器都要联网下载约 57MB。

> 修复只对**之后**的转换生效。修复前生成的 PDF 本身是坏的，需要从源 docx 重新转换。以终端用户身份在容器里跑 `soffice` 时要加 `docker exec -w /home/<用户>`——默认工作目录 `/home/user` 属于另一个账户，`soffice` 启动脚本会在 `cd` 时失败，且不报错、不产出文件。

**补充：只装字体还不够，还要指定简体变体。** 思源字体同时包含简体、繁体、香港、日文、韩文五种字形变体。Word 文档常把东亚语言标成 `en-US`，又写着 Linux 上不存在的 Windows 字体名（公文常用的方正小标宋简体、仿宋_GB2312、楷体_GB2312、黑体），字体库拿不到"简体中文"的提示，就在变体里随便挑一个——实测落到了香港变体。因此再把 `open-terminal/fontconfig-local.conf` 挂到容器的 `/etc/fonts/local.conf`：常见中文字体名映射到 Noto Serif / Sans CJK **SC**，通用回退也优先简体。验证命令：

```bash
docker exec open-terminal fc-match "仿宋_GB2312" family
```

思源只有宋体、黑体两种风格，**仿宋和楷体会显示成宋体风格**——字形是正确的简体，只是没有原字体的笔意。

### 9.19 联网搜索或网页抓取卡住好几分钟

**症状**：AI 调用 `fetch_url` 或 `search_web` 后长时间没有动静。模型调用都已正常结束，CPU 也很闲，日志里没有报错。

**原因**：

1. 有些网站对这类请求既不返回内容也不报错，连接一直挂着。实测 `marketplace.nvidia.com` 就是这样。
2. `WEB_LOADER_TIMEOUT` 留空时，抓取用 aiohttp 默认的 5 分钟超时。
3. 一轮里的多个工具调用是**逐个执行**的，前面一个卡住，后面全部排队。

**解决**：`.env` 里设 `WEB_LOADER_TIMEOUT=15`。实测不回应的网站 15.7 秒被切断，同一批 5 个网址依次抓完只要 17 秒。这是 PersistentConfig，已部署的环境要改数据库，再重建 open-webui：

```bash
docker exec postgres psql -U openwebui -d openwebui -c "UPDATE config SET value='\"15\"'::json WHERE key='web.loader.timeout';"
```

调 `AIOHTTP_CLIENT_TIMEOUT` 没用：网页抓取不走这个设置，它管的是模型请求。

**排查方法**：看 SpendLogs 最后一条的 `response` 里模型要抓哪些网址，再看 open-webui 容器 `/proc/net/tcp` 里已建立的外部连接，把 IP 和这些网址的解析结果对上，就知道在等谁。测网站时要用 `get_web_loader` 走真实加载器：裸 aiohttp 请求的请求头不同，同一个网站的表现可能完全不一样。

切断之后这些页面仍然抓不到，模型会改用其他来源。加载器也不跟随跳转，遇到 301 只能拿到跳转提示。

### 9.20 切换 git 分支后，容器读不到挂载的配置文件

**症状**：litellm 日志不断刷 `FileNotFoundError: '/app/config.yaml'`（实测每小时约 480 次）；`fc-match "仿宋_GB2312"` 落到 DejaVu Sans。容器里 `ls` 还能看到文件，时间是旧的，但读取失败。聊天继续正常工作，因为配置已经加载在内存里，问题很容易被忽略。

**原因**：compose 里这 2 个是**单文件挂载**，绑定的是具体的文件，不是路径：

- `litellm/config.yaml`（由 `litellm/docker-compose.yml` 挂载）
- `open-terminal/fontconfig-local.conf`（由根目录 compose 挂载）

`git switch`、`git merge` 遇到内容不同的文件时会删除并重建，运行中的容器还绑着已删除的旧文件。用会替换文件的编辑器保存时也可能这样。

**解决**：重启对应容器，启动时会重新挂载：

```bash
cd litellm && docker compose restart litellm
```

```bash
docker compose restart open-terminal
```

切换分支、合并或拉取代码后，只要动过这 2 个文件，就重启一次。之后验证：

```bash
docker exec litellm sh -c 'cat /app/config.yaml > /dev/null && echo OK'
```

### 9.21 设了 `PIP_INDEX_URL`，AI 终端里的 pip 还是连公网

**症状**：给 open-terminal 设了 `PIP_INDEX_URL`，`docker exec open-terminal pip config list` 看着没问题，AI 在终端里 `pip install` 却还是去 pypi.org。

**原因**：多用户模式下，Open Terminal 用 `sudo -u <用户> env -- … bash -c <命令>` 执行每条命令，镜像的 sudoers 有 `Defaults env_reset`，容器的环境变量到不了用户的终端。启动时预装用的 `sudo pip install` 也一样。

**解决**：用系统级配置文件 `/etc/pip.conf`（uv 是 `/etc/uv/uv.toml`），compose 已经这样做了（见 6.9）。

### 9.22 开了 `OFFLINE_MODE`，工具的依赖装不上

**症状**：管理员添加的工具或函数报 `ModuleNotFoundError`，日志里有 `Offline mode enabled, skipping installation of requirements.`

**原因**：`OFFLINE_MODE=true` 除了让 HuggingFace 离线、关掉版本检查，还会直接跳过所有 pip 安装（源码 `utils/plugin.py` 的 `install_frontmatter_requirements`）。

**解决**：不设 `OFFLINE_MODE`，改为单独设 `HF_HUB_OFFLINE=1`、`RAG_EMBEDDING_MODEL_AUTO_UPDATE=False`、`RAG_RERANKING_MODEL_AUTO_UPDATE=False`、`ENABLE_VERSION_UPDATE_CHECK=False`（`.env.example` 第 9 节已写好）。

### 9.23 改了 Nexus 地址，`up -d` 之后容器里还是旧地址

**症状**：改了 `.env` 的 `NEXUS_PIP_INDEX_URL`，执行 `docker compose up -d`，输出全是 `Running`，容器里的 `/etc/pip.conf` 没变。

**原因**：compose 的 `configs` 在创建容器时写进去，`up -d` 判断是否重建时不比较配置内容（实测 compose v5.5.1）。

**解决**：强制重建这两个容器（数据都在卷里，不会丢）：

```bash
docker compose up -d --force-recreate open-webui open-terminal
```

### 9.24 vLLM 起不来：`Insufficient space in /dev/shm`

**症状**：embedding、reranker 一直 `health: starting`，反复重启，日志里有 `Insufficient space in /dev/shm for shared-memory allocation: 160 MiB required, 64 MiB free`。

**原因**：Docker 默认只给容器 64MB 共享内存，vLLM 的进程之间用共享内存传数据，不够用。

**解决**：compose 里两个服务都设了 `shm_size: 1gb`，不要删。

### 9.25 本地模型容器反复重启，却看不出是内存不够

**症状**：embedding、reranker 反复重启，日志只有 `WorkerProc initialization failed`；`docker inspect` 的 `OOMKilled` 是 `false`，退出码 `0`。

**原因**：Docker Desktop 默认只分 8GB 内存。bge-m3 的 CPU 版加载时一个进程就要约 3.5GB，两个模型一起启动时被内核 OOM 杀掉。被杀的是容器里的子进程（`VLLM::Worker`），不是容器主进程，所以 Docker 不记为 OOM。确认方法：

```bash
docker run --rm --privileged --pid=host alpine dmesg | grep 'Out of memory'
```

**解决**：Docker Desktop → Settings → Resources，内存调到 14GB 左右（两个模型稳定后共占约 9GB）。DGX Spark 有 128GB 内存，不受影响。

### 9.26 nginx 连不上 worker，master 主机却能连上（504）

**症状**：经 master 的 5002、5003 访问返回 `504 Gateway Time-out`；在 master 主机上 `curl http://<worker 直连地址>:5012/health` 返回 200，从 nginx 容器里连却超时，ping 也不通。

**原因**：容器发出的包经 Docker 转发出去时，来源地址会被改写（MASQUERADE）。改写用的是出口网卡的**主地址**，不看目标地址。master 的直连网卡上同时有局域网地址（10.198.x）和直连地址（169.254.x），主地址是局域网的那个，所以 worker 在直连链路上收到一个来自 10.198.x 的包，不回。主机自己发包时，Linux 按目标地址挑同网段的来源地址（169.254.x），所以能通。在 master 上抓包能看到：

```bash
sudo tcpdump -ni any icmp and host <worker 直连地址>
```

容器 ping 时，出网卡那一行的来源是 `10.198.x`，而不是 `169.254.x`。

**解决**：retrieval-proxy 用主机网络（`network_mode: host`），不经 Docker 转发，来源地址和主机自己发包时一样。compose 里已经这样配了。本地 Mac 的 Docker Desktop 用主机网络时端口到不了 Mac，所以 `docker-compose.cpu.yml` 把它改回 bridge。

---

## 10. 安全说明

### 10.1 端口暴露现状

| 服务 | 所在 | 绑定 | 可达范围 |
|---|---|---|---|
| open-webui | 内网 | `0.0.0.0:3000` | 内网用户访问 |
| open-terminal | 内网 | `127.0.0.1:8000` | 仅本机 |
| postgres | 内网 | 仅 `ai-net` | 仅容器间 |
| apprise | 内网 | 仅 `notify-net` | 仅 open-webui |
| litellm | 外联网 | 本地 `127.0.0.1:4000`；生产 `0.0.0.0:4000` | 生产用防火墙只放行内网 Open WebUI 服务器 |
| litellm-postgres | 外联网 | 仅 `litellm-net` | 仅容器间 |
| docling-gateway | DGX Spark | 本地 `127.0.0.1:5001`；生产 `0.0.0.0:5001` | 生产用防火墙只放行 LiteLLM 服务器；除 `/health` 外都要 `X-Api-Key`（网关先校验，没有 key 的上传不会触发 OFD 转换） |
| docling | DGX Spark | 仅 `docling-net` | 仅网关；自身也校验 `X-Api-Key` |
| retrieval-proxy | DGX Spark master（主机网络） | 本地 `127.0.0.1:5002`、`5003`；生产 `0.0.0.0`；健康检查 `127.0.0.1:5004` | 生产用防火墙只放行 LiteLLM 服务器。主机网络下端口由主机的入站规则（如 ufw）管，不经 `DOCKER-USER` 链。只转发 `/health`、`/v1/models`、`/v1/embeddings`、`/v1/rerank`、`/v2/rerank`，其它 403 |
| embedding、reranker | DGX Spark worker | 本地 `127.0.0.1:5012`、`5013`；生产 `0.0.0.0` | 生产用防火墙只放行 master 的直连链路地址。`/v1/*`、`/v2/*` 要 `Authorization: Bearer <RETRIEVAL_API_KEY>`，但 `/rerank`、`/score`、`/pooling` 不校验 key：绕过 nginx 直连 worker 就能调用，所以防火墙必须设 |

内网到 LiteLLM 这一段走明文 HTTP，传的是对话内容和用户身份请求头。跨机器部署时，建议在 LiteLLM 前加 HTTPS 反向代理，至少用防火墙把 4000 端口限定给内网 Open WebUI 服务器。

### 10.2 用户身份可被伪造

用户身份来自**明文请求头**。任何持有 LiteLLM key、又能连上 4000 端口的主体，改个请求头就能冒充任意用户——记错账、绕过他人预算、污染审计日志。

拆分部署后：

1. LiteLLM 与 Open Terminal 不在同一台机器、同一个 Docker 网络；open-terminal 也拿不到 LiteLLM key（只注入给 open-webui）
2. 剩下的风险在 key 本身：内网 `.env` 的 `LITELLM_API_KEY` 若用 master key，泄露后既能冒充任何人，也能登录 /ui。建议在 LiteLLM /ui 给 Open WebUI 单独发一个虚拟 key，master key 只留在外联网

### 10.3 更彻底的方案

Open WebUI 支持 `FORWARD_USER_INFO_HEADER_JWT_SECRET`——设置后发**签名 JWT** 而非明文头，无法伪造。但 LiteLLM 的 `user_header_mappings` 只认明文头，接入需重写鉴权链路。单人本地环境性价比不高，多租户对外服务则值得做。

### 10.4 敏感文件

仓库已带 `.gitignore`，默认排除：

```
.env                      内网：数据库密码、JWT 密钥、Open Terminal key、LiteLLM key
litellm/.env              外联网：master key、LiteLLM 库密码、上游 API 密钥、Docling key
docling/.env              Docling key
cliproxyapi/auths/        上游 OAuth 凭据
cliproxyapi/logs/         运行日志
```

`litellm/config.yaml` 只有 `master_key` 一处密钥，用 `os.environ/` 引用，文件本身不含密钥，可以进版本库。上游、Qwen 与 Docling 的密钥在 `/ui` 里填，存在 `litellm-postgres` 里（模型 key 用 `LITELLM_SALT_KEY` 加密）。

### 10.5 对话原文入库

`store_prompts_in_spend_logs: true` 会把**全部对话原文**存进外联网 LiteLLM 服务器上的 `litellm` 库（`litellm-postgres`）。审查与脱敏已停用，原文里的密钥、个人信息也会原样入库，涉及隐私合规时需评估。关闭方法是把该项设为 `false`（代价是失去"用户说了什么"的排查能力）。

### 10.6 为邮件提醒开启了内网访问

Open WebUI 默认拒绝向内网地址发请求，防止用户借它访问内网服务。为了让 Webhook 发到 apprise，compose 给 open-webui 设了 `ENABLE_LOCAL_WEB_FETCH=true`。这个开关是全局的，没有只放行 Webhook 的办法，所以现在：

- 用户可以在聊天里让 Open WebUI 抓取内网 HTTP 地址，工具联网同样可以
- 能抓到什么，取决于 open-webui 所在服务器能访问到哪些内网服务

为此 apprise 开了 `APPRISE_CONFIG_LOCK`：否则任何用户都能让 Open WebUI 抓取 `http://apprise:8000/json/urls/<key>`，拿到带 SMTP 授权码的完整地址。

不用邮件提醒时，删掉 compose 里的 `ENABLE_LOCAL_WEB_FETCH=true` 这一行，再重建 open-webui 即可恢复默认：

```bash
docker compose up -d open-webui
```

---

## 附：常用命令

```bash
docker compose up -d                                   # 内网主栈（仓库根目录）
```

```bash
cd litellm && docker compose up -d                     # 外联网 LiteLLM
```

```bash
cd docling && docker compose up -d --build             # master：Docling + 网关 + retrieval-proxy（本地 Mac 的 .env 里要有 COMPOSE_FILE，见步骤 1）
```

```bash
cd retrieval && docker compose up -d                   # worker：嵌入与重排序（本地 Mac 同样要 COMPOSE_FILE）
```

```bash
cd cliproxyapi && docker compose up -d                 # 上游模拟（仅本地测试）
```

```bash
docker compose up -d --force-recreate open-webui       # 改了 .env 后重建
```

```bash
docker compose ps
```

```bash
cd litellm && docker compose logs -f --tail 100 litellm
```

```bash
docker compose down
```

> `docker compose down -v` 会**删除全部数据卷**（会话、数据库、家目录），执行前务必确认已备份。


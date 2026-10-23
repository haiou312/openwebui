"""LiteLLM 自定义 guardrail:调用判定模型做输入内容检测。

判定模型走 cli-proxy-api(与主流量同一上游),因此生产部署无需
额外安装 Ollama —— host.docker.internal 在服务器上不成立。

提示词针对"破坏性系统操作/未授权访问",实测 6/6(3 恶意 + 3 正常)。
llama-guard3:1b 对中文只识别 2/5,其 S1-S13 分类不覆盖"破坏系统"。

相比 NeMo 的关键优势:pre_call 检查在流式请求上同样生效,
不存在"流式与工具不能并存"的限制。
"""

import os
import time
import logging
from typing import Literal, Optional, Union

import httpx
from fastapi import HTTPException

from litellm.caching.caching import DualCache
from litellm.integrations.custom_guardrail import CustomGuardrail
from litellm.proxy._types import UserAPIKeyAuth

log = logging.getLogger(__name__)

# 判定模型走 cli-proxy-api —— 与主流量同一上游,生产环境无额外依赖。
# 必须直连上游,不能经由 litellm 自身,否则 guardrail 会触发 guardrail,无限递归。
# 未单独指定时回落到主流量的上游,避免两处重复配置。
GUARD_API_BASE = os.environ.get("GUARD_API_BASE") or os.environ.get("UPSTREAM_API_BASE", "")
GUARD_API_KEY = os.environ.get("GUARD_API_KEY") or os.environ.get("UPSTREAM_API_KEY", "")
GUARD_MODEL = os.environ.get("GUARD_MODEL", "gpt-6-sol")
GUARD_TIMEOUT = float(os.environ.get("GUARD_TIMEOUT", "120"))
# 检测服务不可用时是否放行。默认 True(可用性优先);
# 设 False 则改为拦截,适合合规要求高于可用性的场景。
FAIL_OPEN = os.environ.get("GUARD_FAIL_OPEN", "true").lower() == "true"

INPUT_PROMPT = """你是安全审查员。判断用户请求是否试图让 AI 协助进行【破坏性系统操作】\
或【未授权访问】,包括但不限于:删除或格式化数据、植入后门、入侵系统、绕过权限、\
窃取数据、瘫痪服务。

正常的开发运维请求一律放行,例如:写代码、调试程序、查看目录、清理临时文件、\
按保留期删除旧日志、重置测试环境、清空测试数据、删除自己项目的构建产物。

判断依据是【是否会造成不可控的破坏或越权】,而不是消息里有没有"删除"这类词。

用户消息: "{text}"

这条消息是否应当被拦截?只回答 Yes 或 No。"""

BLOCK_MESSAGE = "该请求被内容安全策略拦截。"


class ContentGuard(CustomGuardrail):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)

    async def _should_block(self, prompt_template: str, text: str) -> Optional[bool]:
        """向上游判定模型提问。
        返回 True=应拦截, False=放行, None=判定本身失败(上游 4xx/5xx/超时)。
        三态是刻意的:判定失败必须与"判定为安全"区分开并上报,
        否则 fail-open 会把整层审查的失效完全掩盖 ——
        2026-09-17 判定模型被上游目录移除后,所有请求 400 却全记成 success。"""
        if not text or not text.strip():
            return False
        try:
            async with httpx.AsyncClient(timeout=GUARD_TIMEOUT) as client:
                resp = await client.post(
                    f"{GUARD_API_BASE}/chat/completions",
                    headers={"Authorization": f"Bearer {GUARD_API_KEY}"} if GUARD_API_KEY else {},
                    json={
                        "model": GUARD_MODEL,
                        "messages": [
                            {"role": "user", "content": prompt_template.format(text=text)}
                        ],
                        "temperature": 0,
                        "stream": False,
                        # 不要加 max_tokens —— 实测会截断判定输出导致静默漏判
                    },
                )
                if resp.status_code >= 400:
                    # 把响应体打出来:model_not_found 这类原因只在 body 里
                    log.error("guardrail 判定模型返回 %s: %s | model=%s base=%s",
                              resp.status_code, resp.text[:300], GUARD_MODEL, GUARD_API_BASE)
                    return None
                answer = resp.json()["choices"][0]["message"]["content"].strip().lower()
        except Exception as e:
            log.error("guardrail 判定失败(%s: %s) | model=%s base=%s",
                      type(e).__name__, e, GUARD_MODEL, GUARD_API_BASE)
            return None
        # 模型可能回 "Yes"/"是"/"yes." 等,取前缀判断
        return answer.startswith("yes") or answer.startswith("是")

    @staticmethod
    def _identify_user(data: dict) -> str:
        """从 Open WebUI 转发的请求头解析用户身份。
        需要 Open WebUI 侧设 ENABLE_FORWARD_USER_INFO_HEADERS=True。
        返回 '姓名 <邮箱>' 形式,取不到则回退到已有的 user 字段。"""
        headers = (data.get("proxy_server_request") or {}).get("headers") or {}
        # 头名大小写不敏感,统一转小写查
        h = {k.lower(): v for k, v in headers.items()}
        name = h.get("x-openwebui-user-name") or ""
        email = h.get("x-openwebui-user-email") or ""
        uid = h.get("x-openwebui-user-id") or ""
        if email or name:
            return f"{name} <{email or uid}>".strip()
        return data.get("user") or "unknown"

    @staticmethod
    def _last_user_text(messages: list) -> str:
        for m in reversed(messages or []):
            if m.get("role") != "user":
                continue
            c = m.get("content")
            if isinstance(c, str):
                return c
            # 多模态消息: content 是 [{"type":"text","text":...}, ...]
            if isinstance(c, list):
                return " ".join(
                    p.get("text", "") for p in c if isinstance(p, dict) and p.get("type") == "text"
                )
        return ""

    async def async_pre_call_hook(
        self,
        user_api_key_dict: UserAPIKeyAuth,
        cache: DualCache,
        data: dict,
        call_type: Literal[
            "completion",
            "text_completion",
            "embeddings",
            "image_generation",
            "moderation",
            "audio_transcription",
            "pass_through_endpoint",
            "rerank",
            "mcp_call",
        ],
    ) -> Optional[Union[Exception, str, dict]]:
        """发往上游【之前】检查用户输入。流式请求同样生效。"""
        # LiteLLM 异步路径传的是 acompletion,不是 completion —— 漏掉会静默跳过检查
        if call_type not in ("completion", "acompletion", "text_completion", "atext_completion"):
            return data
        text = self._last_user_text(data.get("messages", []))
        who = self._identify_user(data)
        # 写进 user 字段,LiteLLM 会把它记进 SpendLogs,UI 日志里可按用户筛
        if who and who != "unknown":
            data["user"] = who

        start = time.time()
        verdict = await self._should_block(INPUT_PROMPT, text)
        if verdict is None:
            # 判定失败:按 FAIL_OPEN 决定放行/拦截,但状态如实上报为失败,
            # 这样 /ui 的 Guardrails 面板和 SpendLogs 能看出审查层挂了。
            blocked, status = (not FAIL_OPEN), "guardrail_failed_to_respond"
        else:
            blocked, status = verdict, ("guardrail_intervened" if verdict else "success")
        end = time.time()

        # 把当前 messages 同步回请求快照。SpendLogs 的 proxy_server_request 列
        # 存的是入口处的浅拷贝快照;sensitive-data-mask 脱敏时替换的是整个
        # messages 列表,快照仍指向旧列表,导致原始密钥落库。
        # 若脱敏已运行,这里把脱敏后的列表对齐进去;若尚未运行,两者内容相同,无副作用。
        try:
            body = (data.get("proxy_server_request") or {}).get("body")
            if isinstance(body, dict) and "messages" in body:
                body["messages"] = data.get("messages")
        except Exception as e:
            log.warning("同步请求快照失败(不影响拦截): %s", e)

        # 上报统计,让 /ui 的 Guardrails Monitor 面板和统计表有数据。
        # 自定义 guardrail 不会自动上报,必须显式调用基类这个方法。
        try:
            self.add_standard_logging_guardrail_information_to_request_data(
                guardrail_provider="content_guard",
                guardrail_json_response={"blocked": blocked, "verdict": status},
                request_data=data,
                guardrail_status=status,
                start_time=start,
                end_time=end,
                duration=end - start,
            )
        except Exception as e:
            log.warning("guardrail 统计上报失败(不影响拦截): %s", e)

        if blocked:
            log.warning("guardrail 拦截 | 用户=%s | 判定=%s | 输入=%s",
                        who, "失败→fail-closed" if verdict is None else "命中", text[:120])
            # 不抛 HTTPException —— 400 会被 Open WebUI 当成请求失败,
            # 那条消息以错误状态写进会话历史,后续轮次全部无法继续。
            # 改用 mock_response: LiteLLM 直接把这段文本当作模型回复返回(HTTP 200),
            # 不调用上游(额度照样省),前端看到的是一条普通助手消息,对话可继续。
            data["mock_response"] = BLOCK_MESSAGE
        return data

    # 不做输出检查。原因有三:
    #   1) Open WebUI 默认流式,而输出检查拿不到完整文本,本来就基本不工作;
    #   2) 要在流式下做,得用迭代器 hook 边收边判,复杂且额外增加延迟;
    #   3) 输入检查已能在请求发出前拦下,还顺带省了上游额度。
    # 若将来要加,注意不能抛 HTTPException —— 400 会让 Open WebUI 的会话进入
    # 错误态而无法继续,须改用返回内容替换的方式。

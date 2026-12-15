"""Docling 前置网关:OFD 先转成 PDF,老版 Office 先转成新版,其余请求原样转发给 Docling。

    LiteLLM /docling/* ──→ 本网关(:5001) ──→ Docling(只在 docling-net 内)
                              ├─ 上传的文件是 OFD:先转 PDF、改名 .pdf,再转发
                              └─ 是 .xls/.doc/.ppt/.rtf 等:先转 .xlsx/.docx/.pptx,再转发(office.py)

Docling 不支持 OFD(中国版式文档国标 GB/T 33190),读老版 Office 又要靠镜像里没有的 LibreOffice,
而 Open WebUI 把所有非文本文件都交给 Docling。
网关占用原来 Docling 的地址和端口,所以 LiteLLM、Open WebUI 都不用改。

- 只改写文件上传(/v1/convert/file、/v1/convert/file/async)里需要转换的文件;没有这类文件的请求按原始字节转发,
  查进度、取结果等其他接口也原样转发。
- OFD 识别看扩展名,也看压缩包根目录有没有 OFD.xml:浏览器常把 .ofd 报成 application/octet-stream。
- 转换在子进程里做(ofd2pdf.py、soffice),超时直接杀掉;失败时返回 422 和原因,Open WebUI 会把错误显示出来,
  不会悄悄入库一份空文档。
- 鉴权:先在网关校验 X-Api-Key(与 Docling 同一个 key),避免未授权请求白白消耗转换算力;
  Docling 收到转发后仍会再校验一次。
"""

import asyncio
import hmac
import io
import logging
import os
import sys
import tempfile
import zipfile
from pathlib import PurePosixPath

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask
from starlette.datastructures import UploadFile

import office

UPSTREAM = os.environ.get("DOCLING_UPSTREAM", "http://docling:5001").rstrip("/")
API_KEY = os.environ.get("DOCLING_API_KEY", "")
OFD_TIMEOUT = float(os.environ.get("OFD_CONVERT_TIMEOUT", "120"))
OFD_MAX_PARALLEL = int(os.environ.get("OFD_MAX_PARALLEL", "2"))
CONVERTER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ofd2pdf.py")

# 转给 Docling 的请求头:只带鉴权与协商相关的,其余(Host、Content-Length 等)由 httpx 重新生成
FORWARD_REQUEST_HEADERS = {"x-api-key", "authorization", "accept"}
HOP_BY_HOP = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade", "content-length"}
OPEN_PATHS = {"/health"}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("docling-gateway")
logging.getLogger("httpx").setLevel(logging.WARNING)  # 每次转发一条 INFO,太吵;uvicorn 的访问日志已够用

app = FastAPI(title="docling-gateway", docs_url=None, redoc_url=None, openapi_url=None)
client = httpx.AsyncClient(timeout=httpx.Timeout(connect=10.0, read=600.0, write=600.0, pool=10.0))
convert_slots = asyncio.Semaphore(OFD_MAX_PARALLEL)


class ConvertError(Exception):
    pass


@app.middleware("http")
async def check_api_key(request: Request, call_next):
    if API_KEY and request.url.path not in OPEN_PATHS:
        if not hmac.compare_digest(request.headers.get("x-api-key", ""), API_KEY):
            return JSONResponse(status_code=401, content={"detail": "Invalid or missing X-Api-Key"})
    return await call_next(request)


@app.on_event("shutdown")
async def close_client() -> None:
    await client.aclose()


def is_ofd(filename: str, data: bytes) -> bool:
    if filename.lower().endswith((".ofd", ".ofdx")):
        return True
    if not data.startswith(b"PK\x03\x04"):
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            return "OFD.xml" in z.namelist()
    except zipfile.BadZipFile:
        return False


async def ofd_to_pdf(data: bytes) -> bytes:
    # easyofd 会在当前工作目录写临时文件(且不一定清理):每次转换给一个独立的临时目录当工作目录,
    # 结束后整个删掉。镜像以非 root 运行,/app 不可写。
    async with convert_slots:
        with tempfile.TemporaryDirectory(prefix="ofd-") as workdir:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, CONVERTER,
                cwd=workdir,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            try:
                out, err = await asyncio.wait_for(proc.communicate(data), OFD_TIMEOUT)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                raise ConvertError(f"转换超时({OFD_TIMEOUT:.0f} 秒)")
    messages = [line for line in err.decode("utf-8", "replace").splitlines() if "OFD" in line]
    if proc.returncode != 0 or not out.startswith(b"%PDF"):
        # 子进程的消息自带"OFD 转 PDF 失败:"前缀,调用方还会再加一次,这里去掉
        reason = messages[-1].removeprefix("OFD 转 PDF 失败:") if messages else f"转换进程退出码 {proc.returncode}"
        raise ConvertError(reason)
    for line in messages:  # 例如"经修补后转换成功"
        log.info(line)
    return out


async def convert_if_needed(name: str, data: bytes) -> tuple[str, bytes, str, str] | None:
    """返回 (新文件名, 新内容, MIME, 转换说明);不需要转换时返回 None。失败抛 ConvertError,消息可直接给用户看。"""
    if is_ofd(name, data):
        try:
            pdf = await ofd_to_pdf(data)
        except ConvertError as e:
            raise ConvertError(f"OFD 转 PDF 失败({name}):{e}") from e
        stem = PurePosixPath(name).stem if name.lower().endswith((".ofd", ".ofdx")) else name
        return f"{stem}.pdf", pdf, "application/pdf", "OFD → PDF"

    plan = office.plan(name, data)
    if plan:
        path = PurePosixPath(name)
        old, new = path.suffix[1:].upper(), plan.target.upper()
        try:
            converted = await office.convert(name, data, plan)
        except office.OfficeError as e:
            raise ConvertError(f"{old} 转 {new} 失败({name}):{e}") from e
        return f"{path.stem}.{plan.target}", converted, office.MIME[plan.target], f"{old} → {new}"
    return None


def upstream_headers(request: Request, keep_content_type: bool) -> dict:
    headers = {k: v for k, v in request.headers.items() if k.lower() in FORWARD_REQUEST_HEADERS}
    if keep_content_type and "content-type" in request.headers:
        headers["content-type"] = request.headers["content-type"]
    return headers


async def forward(request: Request, body: bytes | None = None):
    """原样转发,响应以流的形式回传。"""
    if body is None:
        body = await request.body()
    upstream_request = client.build_request(
        request.method,
        UPSTREAM + request.url.path,
        params=request.query_params,
        headers=upstream_headers(request, keep_content_type=True),
        content=body,
    )
    try:
        r = await client.send(upstream_request, stream=True)
    except httpx.HTTPError as e:
        log.error("连不上 Docling:%s", e)
        return JSONResponse(status_code=502, content={"detail": f"docling-gateway 连不上 Docling:{type(e).__name__}"})
    headers = {k: v for k, v in r.headers.items() if k.lower() not in HOP_BY_HOP}
    return StreamingResponse(r.aiter_raw(), status_code=r.status_code, headers=headers, background=BackgroundTask(r.aclose))


@app.post("/v1/convert/file")
@app.post("/v1/convert/file/async")
async def convert_file(request: Request):
    body = await request.body()
    if "multipart/form-data" not in request.headers.get("content-type", ""):
        return await forward(request, body)

    form = await request.form()  # Starlette 从已缓存的 body 解析
    try:
        files, fields, converted = [], {}, []
        for key, value in form.multi_items():
            if not isinstance(value, UploadFile):
                fields.setdefault(key, []).append(value)  # 保留重复字段(to_formats=md、to_formats=json)
                continue
            name = value.filename or "upload"
            data = await value.read()
            mime = value.content_type or "application/octet-stream"
            try:
                result = await convert_if_needed(name, data)
            except ConvertError as e:
                log.warning("%s", e)
                return JSONResponse(status_code=422, content={"detail": str(e)})
            if result:
                name, data, mime, label = result
                converted.append(f"{label}:{name}")
            files.append((key, (name, data, mime)))
    finally:
        await form.close()

    if not converted:
        return await forward(request, body)  # 没有要转换的文件:原始字节原样转发,不重新编码

    log.info("转换完成,转发给 Docling:%s", ", ".join(converted))
    try:
        r = await client.post(
            UPSTREAM + request.url.path,
            params=request.query_params,
            headers=upstream_headers(request, keep_content_type=False),
            files=files,
            data=fields,
        )
    except httpx.HTTPError as e:
        log.error("连不上 Docling:%s", e)
        return JSONResponse(status_code=502, content={"detail": f"docling-gateway 连不上 Docling:{type(e).__name__}"})
    headers = {k: v for k, v in r.headers.items() if k.lower() not in HOP_BY_HOP | {"content-encoding"}}
    return Response(content=r.content, status_code=r.status_code, headers=headers)


@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
async def passthrough(request: Request, path: str):
    return await forward(request)

"""老版 Office(.xls/.doc/.ppt/.rtf 等)→ 新版(.xlsx/.docx/.pptx),用 LibreOffice。

Docling 自己也是先调 LibreOffice 转成新格式再解析,但官方镜像里没装,直接上传只会得到
"An unexpected error occurred while opening the document"。这里在网关先转好。

转成新版 Office 而不是 PDF:单元格、表格结构原样保留,不受分页影响。

扩展名不可全信,要看文件头(见 plan):不少业务系统导出的 ".xls" 其实是 HTML 或 XML。
调 soffice 时必须用 --infilter 指明格式:不指明的话,损坏的 .xls/.doc 会被它当成纯文本打开,
转换"成功",一堆乱码悄悄进了知识库。

每份文件一个 soffice 进程、一个临时目录(含独立的 LibreOffice 配置目录):
- LibreOffice 会独占锁住配置目录,共用一个的话并发转换会互相失败;镜像里的用户也没有家目录。
- 文件来自用户上传,配置里禁用宏、不更新外部链接、不加载文档里引用的外部文件。
- soffice 是个外壳,真正干活的是子进程 soffice.bin,超时要按进程组一起杀。
"""

import asyncio
import logging
import os
import signal
import tempfile
from pathlib import Path, PurePosixPath
from typing import NamedTuple

log = logging.getLogger("docling-gateway")

OFFICE_TIMEOUT = float(os.environ.get("OFFICE_CONVERT_TIMEOUT", "120"))
OFFICE_MAX_PARALLEL = int(os.environ.get("OFFICE_MAX_PARALLEL", "2"))
SOFFICE = os.environ.get("SOFFICE_CMD", "soffice")

TARGETS = {
    ".xls": "xlsx", ".xlt": "xlsx",
    ".doc": "docx", ".dot": "docx", ".rtf": "docx",
    ".ppt": "pptx", ".pot": "pptx", ".pps": "pptx",
}
MIME = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "html": "text/html",
    "mhtml": "multipart/related",
}

# LibreOffice 的导入过滤器,按顺序试:先 97-2003,再更老的 95 / 6.0
OLE2_FILTERS = {
    "xlsx": ["MS Excel 97", "MS Excel 95"],
    "docx": ["MS Word 97", "MS WinWord 6.0"],
    "pptx": ["MS PowerPoint 97"],
}
XML2003_FILTERS = {"xlsx": ["MS Excel 2003 XML"], "docx": ["MS Word 2003 XML"]}

OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"  # 97-2003 的二进制 Office
RTF_MAGIC = b"{\\rtf"

_PROFILE = """<?xml version="1.0" encoding="UTF-8"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry" xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
 <item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop></item>
 <item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop></item>
 <item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="BlockUntrustedRefererLinks" oor:op="fuse"><value>true</value></prop></item>
 <item oor:path="/org.openoffice.Office.Writer/Content/Update"><prop oor:name="Link" oor:op="fuse"><value>0</value></prop></item>
 <item oor:path="/org.openoffice.Office.Calc/Content/Update"><prop oor:name="Link" oor:op="fuse"><value>0</value></prop></item>
</oor:items>
"""

_slots = asyncio.Semaphore(OFFICE_MAX_PARALLEL)


class OfficeError(Exception):
    pass


class Plan(NamedTuple):
    target: str  # 新扩展名,不带点
    filters: list[str]  # 依次尝试的导入过滤器;空 = 内容不用转,只改扩展名


def plan(filename: str, data: bytes) -> Plan | None:
    """决定怎么处理;返回 None 表示原样转发(不是老版 Office,或内容其实是新版 / PDF,Docling 按内容认得出)。"""
    target = TARGETS.get(PurePosixPath(filename.lower()).suffix)
    if not target:
        return None
    if data.startswith(OLE2_MAGIC):
        return Plan(target, OLE2_FILTERS[target])
    if data.startswith(RTF_MAGIC) and target == "docx":
        return Plan(target, ["Rich Text Format"])

    head = data[:4096].removeprefix(b"\xef\xbb\xbf").lstrip().lower()
    if head.startswith(b"mime-version:"):  # Word / Excel 的"单个文件网页"
        return Plan("mhtml", [])
    if head.startswith(b"<"):
        if b"urn:schemas-microsoft-com:office:spreadsheet" in head and target == "xlsx":
            return Plan(target, XML2003_FILTERS[target])
        if b"schemas.microsoft.com/office/word/2003/wordml" in head and target == "docx":
            return Plan(target, XML2003_FILTERS[target])
        if b"<html" in head or b"<table" in head:
            # 只改名,不转成 Excel:转换会把长账号、前导零当成数字改掉
            return Plan("html", [])
    return None


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)  # start_new_session=True:进程组号就是 pid
    except ProcessLookupError:
        pass


async def _run_soffice(workdir: Path, source: Path, target: str, infilter: str) -> bytes | None:
    """转一次;打不开返回 None。"""
    proc = await asyncio.create_subprocess_exec(
        SOFFICE, f"-env:UserInstallation={(workdir / 'profile').as_uri()}",
        "--headless", "--norestore", "--nologo", "--nolockcheck", "--nodefault",
        f"--infilter={infilter}", "--convert-to", target, "--outdir", str(workdir / "out"), str(source),
        cwd=workdir,
        # 只给必要的环境变量,不把 DOCLING_API_KEY 带进处理用户文件的进程
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(workdir), "TMPDIR": str(workdir), "LANG": "C.UTF-8"},
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        output, _ = await proc.communicate()
    finally:
        if proc.returncode is None:  # 超时或请求被取消
            _kill_group(proc)
            await proc.wait()

    # 打不开文件时 soffice 的退出码也可能是 0,所以看有没有产出文件
    result = workdir / "out" / f"{source.stem}.{target}"
    if proc.returncode == 0 and result.is_file():
        return result.read_bytes()
    log.warning("soffice(%s)退出码 %s:%s", infilter, proc.returncode, output.decode("utf-8", "replace").strip()[-300:])
    return None


async def convert(filename: str, data: bytes, plan: Plan) -> bytes:
    if not plan.filters:
        return data
    async with _slots:
        with tempfile.TemporaryDirectory(prefix="office-", ignore_cleanup_errors=True) as tmp:
            workdir = Path(tmp)
            # 不用用户给的文件名,避免特殊字符和路径问题
            source = workdir / f"input{PurePosixPath(filename.lower()).suffix}"
            source.write_bytes(data)
            user = workdir / "profile" / "user"
            user.mkdir(parents=True)
            (user / "registrymodifications.xcu").write_text(_PROFILE, encoding="utf-8")
            try:
                async with asyncio.timeout(OFFICE_TIMEOUT):  # 所有尝试合计
                    for infilter in plan.filters:
                        result = await _run_soffice(workdir, source, plan.target, infilter)
                        if result is not None:
                            return result
            except TimeoutError:
                raise OfficeError(f"转换超时({OFFICE_TIMEOUT:.0f} 秒)") from None
    raise OfficeError("LibreOffice 打不开这个文件,可能已损坏或设置了打开密码")

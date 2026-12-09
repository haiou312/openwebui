"""OFD → PDF:从 stdin 读 OFD 字节,向 stdout 写 PDF 字节。

由 app.py 以子进程调用,每份文件一个进程:easyofd 解析异常、卡死或内存膨胀都只影响这一份,
超时可以直接杀掉。

字体:easyofd 画文字时固定使用名为「宋体」的字体(easyofd.draw.draw_pdf.DrawPDF.draw_chars),
而它只在找到 Windows 的 simsun.ttc 时才注册这个名字;找不到就退回 Helvetica,中文全部丢失,
转出的 PDF 没有可提取的文字层,Docling 什么也读不到。这里把文泉驿正黑(TrueType 轮廓,
reportlab 可以嵌入并生成 ToUnicode 映射)注册成 easyofd 会用到的那些字体名。

容错:easyofd 对不规范的 OFD 很脆弱,实测两类常见情况会直接抛异常:
  1. 图元缺 ID 属性(部分发票生成工具省略,easyofd 写死了 row['@ID'])
  2. 签名信息不完整(easyofd 解析签名时 assert 失败)
所以按"原样 → 补 ID → 补 ID 并去掉签名"依次重试;规范的文件第一次就成功,不做任何改动。
去掉签名只丢印章图片,不影响文字。
"""

import io
import os
import re
import sys
import zipfile

FONT = os.environ.get("OFD_CJK_FONT", "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc")
# 0 = Zen Hei(英文比例宽度)、1 = Zen Hei Mono(英文半角等宽)。用 Mono:OFD 按原字体逐字定位,
# 宋体、Courier 的英文数字都是半角等宽;换成比例宽度的字形后,小数点等窄字符后面会空出一截,
# Docling 会把它当成空格("4197.17" 变成 "4197. 17"),按金额、税号检索就对不上了。
FONT_INDEX = int(os.environ.get("OFD_CJK_FONT_INDEX", "1"))
FONT_NAMES = ["宋体", "SimSun", "KaiTi", "楷体", "SimHei", "黑体", "hei", "仿宋", "FangSong"]

# 缺 ID 的图元起始标签。保留原前缀(如 ofd:)——easyofd 用 xmltodict,键名带前缀,不能改写命名空间。
_NO_ID_OBJECT = re.compile(
    r"<((?:[\w.-]+:)?(?:TextObject|PathObject|ImageObject|CompositeObject))(?=[\s/>])(?![^>]*\sID\s*=)"
)
# OFD.xml 里对签名列表的引用
_SIGNATURES_REF = re.compile(r"<((?:[\w.-]+:)?)Signatures\b[^>]*?(?:/>|>.*?</\1Signatures>)", re.S)


def _sanitize(data: bytes, drop_signatures: bool) -> bytes:
    src = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO()
    next_id = 9_000_000  # 远大于常见 ID,避免与原有 ID 冲突

    def add_id(m: re.Match) -> str:
        nonlocal next_id
        next_id += 1
        return f'<{m.group(1)} ID="{next_id}"'

    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            name = info.filename
            # 找不到 OFD.xml 里的引用时,easyofd 会回落到默认路径 Doc_0/Signs/Signatures.xml,
            # 所以签名文件本身也要去掉
            if drop_signatures and ("/Signs/" in f"/{name}" or name.endswith("Signatures.xml")):
                continue
            body = src.read(info)
            if name.lower().endswith(".xml"):
                try:
                    text = body.decode("utf-8")
                except UnicodeDecodeError:
                    text = None  # 非 UTF-8 的 XML 原样保留
                if text is not None:
                    text = _NO_ID_OBJECT.sub(add_id, text)
                    if drop_signatures and name.rsplit("/", 1)[-1] == "OFD.xml":
                        text = _SIGNATURES_REF.sub("", text)
                    body = text.encode("utf-8")
            dst.writestr(info, body)
    return out.getvalue()


def _convert(data: bytes) -> bytes:
    from easyofd.ofd import OFD

    ofd = OFD()
    ofd.read(data, fmt="binary")
    pdf = ofd.to_pdf()
    if not pdf or not bytes(pdf[:5]).startswith(b"%PDF"):
        raise RuntimeError("easyofd 没有产出 PDF")
    return pdf


def main() -> None:
    data = sys.stdin.buffer.read()

    # easyofd 和它依赖的库会往 stdout 打印日志(含 C 层输出),会混进 PDF 字节。
    # 先把真正的 stdout 留一个副本,转换期间让 fd 1 指向 stderr,最后只把 PDF 写进副本。
    pdf_out = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)

    from loguru import logger

    logger.remove()
    logger.add(sys.stderr, level="ERROR")

    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    import easyofd.ofd  # noqa: F401  先导入:它会尝试注册 Windows 字体(失败无妨),下面再覆盖

    for name in FONT_NAMES:
        pdfmetrics.registerFont(TTFont(name, FONT, subfontIndex=FONT_INDEX))

    attempts = [
        ("原样", lambda: data),
        ("补 ID", lambda: _sanitize(data, drop_signatures=False)),
        ("补 ID + 去签名", lambda: _sanitize(data, drop_signatures=True)),
    ]
    errors = []
    for label, prepare in attempts:
        try:
            pdf = _convert(prepare())
        except Exception as e:  # noqa: BLE001  easyofd 抛什么都有(AssertionError、KeyError、TypeError…)
            errors.append(f"{label}: {type(e).__name__}: {e}")
            continue
        if errors:
            print(f"OFD 经修补后转换成功({label});之前失败:{' | '.join(errors)}", file=sys.stderr)
        pdf_out.write(pdf)
        pdf_out.flush()
        return
    sys.exit("OFD 转 PDF 失败:" + " | ".join(errors))


if __name__ == "__main__":
    main()

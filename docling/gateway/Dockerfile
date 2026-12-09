# docling-gateway:Docling 前置网关,OFD 先转 PDF(easyofd),其余请求原样转发。
# 说明见 app.py、ofd2pdf.py 文件头。
FROM python:3.12.16-slim

# 文泉驿正黑:TrueType 轮廓的中文字体。
# reportlab 只能嵌入 TrueType 轮廓;Noto CJK / 思源是 CFF 轮廓,用不了。
# 字体包里的 Zen Hei Mono(英文半角等宽)替代 OFD 里引用但未嵌入的宋体、楷体、黑体等。
RUN apt-get update \
 && apt-get install -y --no-install-recommends fonts-wqy-zenhei \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --disable-pip-version-check -r requirements.txt

COPY app.py ofd2pdf.py ./

RUN useradd --system --uid 10001 --no-create-home gateway
USER gateway

EXPOSE 5001
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "5001"]

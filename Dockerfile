FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DEEPSIGHT_PUBLIC_DEMO=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY examples ./examples
COPY ROADMAP.md ./ROADMAP.md

EXPOSE 7860

# 同时兼容 Hugging Face Spaces (默认 7860) 与 Render / Railway / 云服务器 ($PORT)
CMD ["sh", "-c", "uvicorn app.api.server:app --host 0.0.0.0 --port ${PORT:-7860} --no-proxy-headers"]

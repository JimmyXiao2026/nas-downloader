# 基础镜像默认走 Docker Hub；国内可覆盖成镜像站地址，例如：
#   --build-arg BASE_IMAGE=docker.m.daocloud.io/library/python:3.11-slim
ARG BASE_IMAGE=python:3.11-slim
FROM ${BASE_IMAGE}

# pip 源，默认阿里云；也可换成 https://pypi.tuna.tsinghua.edu.cn/simple
ARG PIP_INDEX=https://mirrors.aliyun.com/pypi/simple/

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Shanghai \
    DOWNLOAD_DIR=/downloads \
    DATA_DIR=/data \
    PORT=6800

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -i ${PIP_INDEX} -r requirements.txt \
    && rm -rf /root/.cache/pip

COPY app/ /app/

RUN mkdir -p /downloads /data

EXPOSE 6800

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import socket,sys;s=socket.create_connection(('127.0.0.1',6800),4);s.sendall(b'GET /api/config HTTP/1.0\r\n\r\n');sys.exit(0 if s.recv(20) else 1)"

CMD ["python", "-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "6800"]
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt constraints.txt ./
RUN pip install --no-cache-dir -r requirements.txt -c constraints.txt

# Application code stays root-owned so the runtime process cannot modify it.
COPY . .

# Fixed numeric UID/GID so Kubernetes `runAsNonRoot: true` can verify the user.
RUN groupadd -r -g 10001 app && useradd -r -u 10001 -g 10001 -d /nonexistent -s /usr/sbin/nologin app

# Only writable path: generation persistence, health probe and v2 jobs write here.
RUN mkdir -p /app/outputs && chown 10001:10001 /app/outputs && chmod 750 /app/outputs

EXPOSE 8080
ENV PORT 8080

USER 10001:10001

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.getenv(\"PORT\", \"8080\")}/api/v1/health', timeout=3).read()"]

# `exec` makes uvicorn PID 1 so it receives SIGTERM directly and shuts down gracefully.
CMD ["sh", "-c", "exec uvicorn main:app --host 0.0.0.0 --port ${PORT:-8080}"]

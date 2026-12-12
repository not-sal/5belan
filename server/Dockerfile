# 5belan server (web version). linux/amd64, runs as 10001:10001 with a read-only root filesystem.
FROM python:3.13-slim AS build
WORKDIR /build
COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONUTF8=1 \
    BELAN_DATA_ROOT=/data BELAN_LISTEN=0.0.0.0:8080 TZ=Asia/Riyadh
COPY --from=build /install /usr/local
WORKDIR /app
COPY belan_server/ /app/belan_server/
RUN printf '#!/usr/local/bin/python3\nimport runpy, sys\nsys.path.insert(0, "/app")\nrunpy.run_module("belan_server.healthcheck", run_name="__main__")\n' > /app/healthcheck \
 && printf '#!/usr/local/bin/python3\nimport sys\nsys.path.insert(0, "/app")\nfrom belan_server.admin import main\nmain()\n' > /usr/local/bin/belan-admin \
 && chmod 0755 /app/healthcheck /usr/local/bin/belan-admin \
 && python -m compileall -q /app/belan_server \
 && groupadd -g 10001 belan && useradd -u 10001 -g 10001 -M -s /usr/sbin/nologin belan \
 && mkdir -p /data && chown 10001:10001 /data \
 && rm -rf /root/.cache
USER 10001:10001
VOLUME ["/data"]
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --retries=3 CMD ["/app/healthcheck"]
ENTRYPOINT ["python", "-m", "belan_server"]

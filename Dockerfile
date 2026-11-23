FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    LOG_DIR=/var/log/recycler \
    CONTROL_DIR=/var/run/log-recycler \
    LOG_PATH=/var/log/recycler/app.log \
    CURRENT_LOG_NAME=app.log \
    WEB_PORT=8080

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY app /app/app
COPY templates /app/templates
COPY static /app/static
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

# 两个样例写进程 + 一个 Web 进程都在同一容器内，共享同一挂载卷与 /proc
EXPOSE 8080
VOLUME ["/var/log/recycler", "/var/run/log-recycler"]
HEALTHCHECK --interval=10s --timeout=3s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz').status==200 else 1)"

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]

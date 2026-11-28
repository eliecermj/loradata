FROM python:3.14-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_DISABLE_PIP_VERSION_CHECK=1 TZ=Europe/Madrid

WORKDIR /opt/loradata
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir . && python -c "import loradata.web"

EXPOSE 8095
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8095/api/status', timeout=4)"

WORKDIR /config
CMD ["python", "-m", "loradata", "--config", "/config/config.yaml"]

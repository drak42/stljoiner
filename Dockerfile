# stljoiner join service for other programs (stljoiner serve). Build:
#   docker build -t stljoiner .
# Run (the token is required when listening on the container's network):
#   docker run -d -p 4300:4300 -e STLJOINER_TOKEN=change-me stljoiner
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /src
COPY pyproject.toml README.md LICENSE MANIFEST.in ./
COPY src ./src
RUN pip install . && rm -rf /src

RUN useradd --system --uid 10001 --home-dir /nonexistent --shell /usr/sbin/nologin stljoiner
USER stljoiner
WORKDIR /tmp

EXPOSE 4300
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:4300/v1/health', timeout=4)"

CMD ["stljoiner", "serve", "--host", "0.0.0.0", "--port", "4300"]

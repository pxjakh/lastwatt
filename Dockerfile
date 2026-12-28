FROM python:3.13-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --system --uid 10001 --home-dir /data --create-home hub
COPY lastwatt ./lastwatt
COPY web ./web

USER hub
VOLUME /data
ENV HOST=0.0.0.0 PORT=8000 LASTWATT_DB=/data/lastwatt.db PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s \
    CMD ["python", "-c", "import os, urllib.request as u; u.urlopen('http://127.0.0.1:' + os.environ['PORT'] + '/api/health', timeout=2)"]

# The hub refuses to start until a PIN is chosen:  docker run -e LASTWATT_PIN=... -p 8000:8000 lastwatt
CMD ["python", "-m", "lastwatt"]

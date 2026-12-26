FROM ghcr.io/astral-sh/uv:0.9.18 AS uv
FROM python:3.12-slim-bookworm
COPY --from=uv /uv /usr/local/bin/uv
ENV VIRTUAL_ENV=/opt/venv PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 \
    PDF_ROOT=/data/uploads PDF_STATE_DIR=/data/state HOME=/home/pdf
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates gosu libgl1 libglib2.0-0 libgomp1 libxrender1 libxext6 libsm6 \
    && apt-get clean && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 pdf
WORKDIR /app
COPY requirements.txt setup_models.py ./
RUN uv venv --python /usr/local/bin/python /opt/venv \
    && uv pip install --no-cache --python /opt/venv/bin/python -r requirements.txt \
    && python setup_models.py
COPY audit.py extraction.py jobs.py parser_child.py scan.py server.py storage.py web.py start.sh ./
RUN PDF_SERVICE_KEY=0123456789abcdef0123456789abcdef python -c 'import web'
EXPOSE 10000
CMD ["sh", "/app/start.sh"]

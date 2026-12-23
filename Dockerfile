# Runtime dependencies are pinned in requirements.lock. Python 3.12 is the
# project's declared minimum and is a supported stable runtime.
FROM python:3.12.16-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    STREAMLIT_BROWSER_GATHER_USAGE_STATS=false \
    STREAMLIT_SERVER_ADDRESS=0.0.0.0 \
    STREAMLIT_SERVER_PORT=8501 \
    STREAMLIT_SERVER_HEADLESS=true \
    STREAMLIT_SERVER_FILE_WATCHER_TYPE=none \
    SWINGTRADER_DATABASE_PATH=/var/lib/swingtrader/research.sqlite

WORKDIR /opt/swingtrader
RUN groupadd --system --gid 10001 swingtrader \
    && useradd --system --uid 10001 --gid swingtrader --home-dir /home/swingtrader swingtrader \
    && install -d -o swingtrader -g swingtrader /var/lib/swingtrader /home/swingtrader/.streamlit

COPY requirements.lock pyproject.toml ./
RUN python -m pip install --no-cache-dir -r requirements.lock \
    && python -m pip cache purge

COPY src ./src
COPY daily-research.json ./daily-research.json
RUN python -m pip install --no-cache-dir --no-deps --no-build-isolation .

USER 10001:10001
EXPOSE 8501
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8501/_stcore/health', timeout=3).read()" || exit 1

CMD ["streamlit", "run", "src/swing_trader/dashboard/app.py"]

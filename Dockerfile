FROM python:3.13-slim AS build
WORKDIR /opt/skillforum
COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock LICENSE ./
RUN uv sync --frozen --no-dev --no-install-project --no-python-downloads
COPY src/ src/
RUN uv sync --frozen --no-dev --no-editable --no-python-downloads

FROM python:3.13-slim
WORKDIR /opt/skillforum
ENV PATH="/opt/skillforum/.venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SKILLFORUM_DB_PATH=/data/skillforum.db
RUN groupadd --system app && useradd --system --gid app --create-home app \
    && install -d -o app -g app -m 0750 /data
COPY --from=build /opt/skillforum/.venv .venv/
COPY org.toml ./
COPY presets/ presets/
COPY seed/synthetic_skills.json seed/
VOLUME ["/data"]
USER app
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8000/health', timeout=3).close()"]
CMD ["uvicorn", "skillforum.server:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]

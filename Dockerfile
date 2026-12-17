# Both stages use the same pinned Python/Debian base for ABI compatibility.
ARG PYTHON_IMAGE=python:3.11-slim@sha256:db3ff2e1800a8581e2c48a27c3995339d47bdf046da21c7627accd3d51053a93
FROM ${PYTHON_IMAGE} AS dependencies
ENV PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt requirements-scan.txt requirements.lock ./
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt -r requirements-scan.txt -c requirements.lock \
    && /opt/venv/bin/pip check

FROM ${PYTHON_IMAGE} AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    APP_ROOT=/app
WORKDIR /app
RUN addgroup --system app && adduser --system --ingroup app app
COPY --from=dependencies /opt/venv /opt/venv
COPY requirements.txt requirements-scan.txt requirements.lock ./
COPY --chown=app:app tg_media_dedupe_bot ./tg_media_dedupe_bot
COPY --chown=app:app app ./app
COPY --chown=app:app scripts ./scripts
COPY healthcheck.sh /usr/local/bin/healthcheck.sh
RUN sed -i 's/"python",/"\/opt\/venv\/bin\/python",/' /usr/local/bin/healthcheck.sh
COPY scripts/selfcheck.py /usr/local/bin/selfcheck.py
COPY scripts/smoke_tag.py /usr/local/bin/smoke_tag.py
COPY scripts/smoke_tag_rebuild_direction.py /usr/local/bin/smoke_tag_rebuild_direction.py
COPY --chown=app:app web_app.py config.json.example ./
RUN chmod +x /usr/local/bin/healthcheck.sh /usr/local/bin/smoke_tag.py /usr/local/bin/smoke_tag_rebuild_direction.py \
    && mkdir -p /app/data /app/sessions /app/backups \
    && chown app:app /app/data /app/sessions /app/backups
USER app
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 CMD /usr/local/bin/healthcheck.sh
ENTRYPOINT ["/opt/venv/bin/python"]
CMD ["web_app.py"]

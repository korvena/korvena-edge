# Korvena Edge in a container, for servers (cloud or your own). Built by docker-compose.yml
# from this folder: no image to download from us, everything comes from this bundle.
FROM python:3.12-slim
WORKDIR /app
RUN useradd --system --uid 10001 --home-dir /app korvena && mkdir -p /state /logs && chown korvena /state /logs
COPY korvena_edge ./korvena_edge
COPY device ./device
COPY docker-entrypoint.sh /usr/local/bin/korvena-entrypoint
RUN chmod 755 /usr/local/bin/korvena-entrypoint
USER korvena
ENV KORVENA_EDGE_DEVICE=/app/device/device.json \
    KORVENA_EDGE_STATE=/state \
    KORVENA_EDGE_LOG=/logs/calls.jsonl \
    KORVENA_EDGE_HOST=0.0.0.0 \
    KORVENA_EDGE_PORT=8700 \
    OLLAMA_URL=http://ollama:11434 \
    PYTHONUNBUFFERED=1
EXPOSE 8700
VOLUME ["/state", "/logs"]
ENTRYPOINT ["korvena-entrypoint"]

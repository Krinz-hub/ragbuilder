FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml README.md ./
COPY ragbuilder ./ragbuilder

RUN pip install --no-cache-dir . && mkdir -p /data/rags

ENV HOST=0.0.0.0 PORT=8000 RAGS_DIR=/data/rags LLM_BASE=http://host.docker.internal:11434/v1 EMBED_BASE=http://host.docker.internal:11434/v1
EXPOSE 8000

CMD ["ragbuilder", "--host", "0.0.0.0", "--port", "8000"]

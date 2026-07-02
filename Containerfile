FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/home/app

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin app

COPY pr_review_agent.py server.py SPEC.md README.md .env.example ./
COPY examples ./examples

USER app

EXPOSE 8000

CMD ["python3", "server.py", "--host", "0.0.0.0", "--port", "8000"]

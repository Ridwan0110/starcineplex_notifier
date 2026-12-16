FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    STATE_FILE=/app/data/notified_state.json

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY starcineplex_notifier.py .

RUN useradd --create-home --shell /bin/sh appuser \
    && mkdir -p /app/data \
    && chown -R appuser:appuser /app

USER appuser

ENTRYPOINT ["python", "starcineplex_notifier.py"]
CMD ["--watch", "--interval", "300"]

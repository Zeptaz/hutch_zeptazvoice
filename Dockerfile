# Zeptaz Voice: the browser Voice API (app:app) and the telephony worker (telephony.server:app) share this image.
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt && useradd --system --uid 10002 zeptaz && mkdir -p /app/.runtime && chown zeptaz /app/.runtime
COPY app.py ./
COPY adapters ./adapters
COPY core ./core
COPY telephony ./telephony
USER zeptaz
EXPOSE 8088 8091 9092
CMD ["uvicorn", "telephony.server:app", "--host", "0.0.0.0", "--port", "8091"]

FROM python:3.11-slim
WORKDIR /srv/app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --uid 10001 --create-home appuser \
    && mkdir -p /data /srv/app/artifacts \
    && chown -R appuser:appuser /data /srv/app/artifacts
COPY app ./app
USER appuser
ENV DATABASE_URL=sqlite:////data/analytics-v1.db
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"]

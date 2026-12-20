FROM python:3.11-slim
ENV TZ=Asia/Shanghai PYTHONUNBUFFERED=1 \
    GRADIO_ANALYTICS_ENABLED=False GRADIO_SERVER_NAME=0.0.0.0
RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements-local.lock.txt .
RUN pip install --no-cache-dir -r requirements-local.lock.txt
COPY . .
RUN mkdir -p runtime/data runtime/logs
EXPOSE 7860
CMD ["python", "-u", "app.py"]

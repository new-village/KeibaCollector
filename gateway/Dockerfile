FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 FASTMCP_LOG_LEVEL=WARNING
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && pip check
COPY __init__.py server.py gateway/
RUN chmod -R a=rX gateway
USER 65532:65532
ENTRYPOINT ["python", "-m", "gateway.server"]

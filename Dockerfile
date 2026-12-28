FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY keiba_collector/*.py keiba_collector/defaults.toml keiba_collector/
RUN chmod -R a=rX keiba_collector
USER 65532:65532
ENTRYPOINT ["python", "-m", "keiba_collector"]

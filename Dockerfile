FROM python:3.13-slim
WORKDIR /service
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY pyproject.toml ./
COPY app ./app
COPY data/demo_knowledge.json ./data/
RUN pip install --no-cache-dir . && groupadd -g 10001 assistant && useradd -u 10001 -g assistant assistant \
    && chown assistant:assistant /service/data
USER assistant
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--no-proxy-headers", "--no-access-log"]

FROM python:3.12-slim
RUN pip install --no-cache-dir minio==7.2.20 psycopg[binary]==3.3.10 redis==6.4.0
WORKDIR /workspace
COPY deploy/operations/preflight.py /workspace/preflight.py
COPY deploy/operations /workspace/operations
USER 10001:10001
ENTRYPOINT ["python", "/workspace/preflight.py"]

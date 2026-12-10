FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 MCP_TRANSPORT=http PORT=8080
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py ava_auth.py ./
RUN useradd -m app
USER app
CMD ["python", "server.py"]

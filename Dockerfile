FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    ELEVATOR_DB=/data/elevator.db

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY seed_demo.py .

# 启动前幂等灌库，再启动服务
CMD ["sh", "-c", "python seed_demo.py && uvicorn app.main:app --host 0.0.0.0 --port 8000"]

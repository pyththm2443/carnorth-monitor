FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    TZ=Asia/Hong_Kong

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

COPY requirements-http.txt .
RUN python -m pip install --no-cache-dir -r requirements-http.txt

COPY carnorth_monitor.py config.json ./

RUN mkdir -p /app/data /app/logs/failures

CMD ["python", "-X", "utf8", "-u", "carnorth_monitor.py", "--watch", "--engine", "http", "--state", "/app/data/state.json"]

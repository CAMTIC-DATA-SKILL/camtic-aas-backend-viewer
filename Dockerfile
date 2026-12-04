FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Seoul

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY config.py .
COPY app ./app
COPY core ./core
COPY utils ./utils
COPY workers ./workers

RUN useradd --uid 1000 --create-home --shell /usr/sbin/nologin viewer \
    && chown -R viewer:viewer /app
USER viewer

CMD ["python", "-m", "app"]

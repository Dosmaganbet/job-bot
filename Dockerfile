FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Almaty

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY jobbot ./jobbot
COPY main.py login.py ./
COPY samples ./samples

# Не запускаем от root. UID 1000 совпадает с пользователем ubuntu на сервере,
# поэтому папки data/ и logs/ с сервера доступны контейнеру.
RUN useradd -u 1000 -m bot && mkdir -p data logs && chown -R bot:bot /app
USER bot

CMD ["python", "main.py"]

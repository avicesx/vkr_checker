FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UPLOAD_STORAGE_DIR=/app/data/uploads \
    DOCX_CONVERT_BACKEND=local \
    DOCX_CONVERT_TIMEOUT=120

# LibreOffice Writer конвертирует legacy .doc/.odt в .docx прямо в образе:
# воркеру не нужен docker.sock и отдельный контейнер. -nogui не тянет X11,
# шрифты нужны, чтобы разметка и страницы совпадали с оригиналом. Проверка
# soffice на этапе сборки не даёт получить рабочий API с неработающей
# конвертацией.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libreoffice-writer-nogui \
        fonts-dejavu-core \
        fonts-liberation \
    && rm -rf /var/lib/apt/lists/* \
    && test -x /usr/bin/soffice

WORKDIR /app

COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt

COPY . .

RUN groupadd --system app \
    && useradd --system --gid app --home-dir /app app \
    && mkdir -p /app/data/uploads \
    && chown -R app:app /app/data

USER app

EXPOSE 8000

CMD ["uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8000"]

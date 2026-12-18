FROM python:3.11-slim

WORKDIR /app

# Шрифт с кириллицей для PDF-этикеток (labels.py).
RUN apt-get update && apt-get install -y --no-install-recommends fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py incotex_lk.py cas_client.py labels.py index.html ./
COPY label_templates ./label_templates

EXPOSE 5000

# incotex_lk делает по запросу на КАЖДЫЙ новый товар при первом (холодном)
# заполнении кэша — держим таймаут воркера с запасом.
CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "2", "--timeout", "120", "app:app"]

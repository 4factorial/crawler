FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates tesseract-ocr tesseract-ocr-kor tesseract-ocr-eng && rm -rf /var/lib/apt/lists/* && useradd --create-home --uid 10001 crawler
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY crawler.py parsers.py postgres_store.py crawl_job.py ./
RUN mkdir /app/data && chown crawler:crawler /app/data
USER crawler
CMD ["python", "crawl_job.py"]

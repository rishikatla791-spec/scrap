FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
WORKDIR /app

COPY requirements.txt .
# `scrapling install` = playwright chromium + its system libraries (into PLAYWRIGHT_BROWSERS_PATH)
RUN pip install -r requirements.txt \
 && scrapling install \
 && chmod -R a+rX /ms-playwright

COPY app ./app
COPY migrations ./migrations

RUN useradd --create-home engine && mkdir -p /app/data && chown -R engine /app
USER engine

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8080/health').status==200 else 1)"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1", "--timeout-keep-alive", "75"]

FROM python:3.12-slim AS builder
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev && rm -rf /var/lib/apt/lists/*
WORKDIR /build
COPY backend/requirements.txt ./
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt
COPY backend/app/_numen_native.c ./
RUN PY_INC=$(python3 -c "import sysconfig; print(sysconfig.get_path('include'))") && \
    gcc -O3 -shared -fPIC -I"$PY_INC" _numen_native.c -o _numen_native.so

FROM python:3.12-slim
WORKDIR /app
COPY --from=builder /install /usr/local
COPY backend/app ./app
COPY --from=builder /build/_numen_native.so ./app/_numen_native.so
ENV NUMEN_DB_PATH=/data/numen.db
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health')" || exit 1
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

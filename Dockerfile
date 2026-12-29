# syntax=docker/dockerfile:1

# ---------- Stage 1: build the React single-page app ----------
FROM node:22-slim AS web
WORKDIR /app/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# ---------- Stage 2: Flask API + built SPA served from one origin ----------
FROM python:3.12-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000
WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY backend ./backend
COPY schema_mysql.sql README.md ./
COPY --from=web /app/frontend/dist ./frontend/dist

RUN useradd --create-home --uid 10001 roam \
 && mkdir -p backend/instance \
 && chown -R roam:roam /app
USER roam

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
  CMD python -c "import os,urllib.request; p=os.environ.get('PORT','8000'); p=p if p.isdigit() else '8000'; urllib.request.urlopen('http://127.0.0.1:'+p+'/api/health', timeout=4)"

# One worker keeps the SQLite demo database and the in-process rate limiter coherent;
# Gunicorn threads still serve concurrent requests. Use MySQL to scale out.
# Guard the port: a dashboard PORT left blank or set to literal text (e.g. "$PORT")
# must fall back to 8000 instead of crashing Gunicorn with
# "Error: '' is not a valid port number" (Render 502). A real numeric PORT
# injected by Render is used as-is.
CMD ["sh", "-c", "port=${PORT:-8000}; case \"$port\" in *[!0-9]*|'') port=8000 ;; esac; exec gunicorn --bind 0.0.0.0:$port --workers 1 --threads 4 --worker-tmp-dir /dev/shm --access-logfile - --error-logfile - 'backend.app:create_app()'"]

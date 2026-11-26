FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /opt/app
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt 'gunicorn>=23,<24'

COPY portal.py audio.py review.py matching.py ./
COPY templates/portal ./templates/portal
COPY templates/review.html ./templates/
COPY static/theme.css static/portal.css static/review.css static/review.js static/playlists.js static/jibs-upload.js static/wav-upload.js ./static/
COPY static/favicon.ico ./static/
COPY static/project-status.js ./static/
EXPOSE 8080
CMD ["gunicorn", "--bind=0.0.0.0:8080", "--worker-class=gthread", "--threads=4", "portal:create_app()"]

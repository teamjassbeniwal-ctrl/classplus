FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    wget \
    unzip \
    ffmpeg \
    aria2 \
    && rm -rf /var/lib/apt/lists/*

# N_m3u8DL-RE (m3u8 / mpd stream downloader)
RUN wget -q https://github.com/nilaoda/N_m3u8DL-RE/releases/download/v0.3.0-beta/N_m3u8DL-RE_v0.3.0-beta_linux-x64_20241203.tar.gz \
        -O /tmp/nm3u8.tar.gz \
    && tar -xzf /tmp/nm3u8.tar.gz -C /usr/local/bin/ \
    && chmod +x /usr/local/bin/N_m3u8DL-RE \
    && rm /tmp/nm3u8.tar.gz

# yt-dlp (already in requirements.txt, but ensure system-wide)
RUN pip install --no-cache-dir --upgrade yt-dlp

# Sanity check
RUN which N_m3u8DL-RE && which ffmpeg && which aria2c && which yt-dlp

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

COPY . .

RUN mkdir -p downloads

EXPOSE 8080

CMD ["python", "main.py"]

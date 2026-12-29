FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py .
COPY fonts ./fonts
# Vazirmatn Bold and Parastoo (both OFL) fetched at build time so the
# repo stays text-only.
ADD https://cdn.jsdelivr.net/gh/rastikerdar/vazirmatn@v33.003/fonts/ttf/Vazirmatn-Bold.ttf /app/fonts/Vazirmatn-Bold.ttf
ADD https://cdn.jsdelivr.net/gh/google/fonts@main/ofl/parastoo/Parastoo%5Bwght%5D.ttf /app/fonts/Parastoo.ttf
# Set BOT_TOKEN in the host's environment-variable panel, never in code.
CMD ["python3", "-u", "bot.py"]

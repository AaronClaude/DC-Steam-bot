FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py web_app.py sales.json .env.example ./
COPY web ./web

ENV HOST=0.0.0.0
ENV PORT=8080
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
# Optional: mount a persistent cloud volume at /data and set DATA_DIR=/data
# ENV DATA_DIR=/data
EXPOSE 8080

CMD ["python", "web_app.py"]

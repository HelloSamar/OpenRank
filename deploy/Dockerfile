# The admin quiz bot in a container:  docker compose -f deploy/docker-compose.yml up -d
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# Telegram polling needs no open port. The data files (scores.json ...) live in the mounted folder.
CMD ["python", "admin_quiz.py"]

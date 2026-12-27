FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1
WORKDIR /app
RUN pip install --no-cache-dir "python-telegram-bot[job-queue]>=22.7" playwright
RUN playwright install --with-deps chromium
COPY bot.py .
CMD ["python", "bot.py"]

# Packs your assistant and LaneSure's data into one container for Google Cloud Run, AWS or any container host.
FROM python:3.12-slim
# Print logs straight away (so `docker logs` shows them) and skip writing .pyc files.
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
# Tesseract reads scanned pages. Remove it if you use a vision model instead.
RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr && rm -rf /var/lib/apt/lists/*
WORKDIR /srv
COPY app/requirements.txt app/requirements.txt
RUN pip install --no-cache-dir -r app/requirements.txt
COPY . .
# Set your keys and LLM_CHAIN as secrets or environment variables on your host (docker run --env-file app/.env),
# never in this file. app/.env is excluded from the image by .dockerignore.
ENV LLM_CHAIN="https://api.groq.com/openai/v1|openai/gpt-oss-20b|GROQ_API_KEY,https://api.groq.com/openai/v1|openai/gpt-oss-120b|GROQ_API_KEY,https://openrouter.ai/api/v1|z-ai/glm-5.3:free|OPENROUTER_API_KEY,https://openrouter.ai/api/v1|nvidia/nemotron-3-ultra-550b-a55b:free|OPENROUTER_API_KEY,https://api.groq.com/openai/v1|qwen/qwen3.8-27b|GROQ_API_KEY,https://openrouter.ai/api/v1|google/gemma-4-31b-it:free|OPENROUTER_API_KEY"
# Customers who register on the chat page are stored here, apart from LaneSure's read-only claims database.
# Mount a volume on /srv/runtime (docker run -v lanesure-users:/srv/runtime ...) so they survive a restart.
ENV USERS_DB=/srv/runtime/app_users.db
RUN mkdir -p /srv/runtime
# The app listens on $PORT (8000 by default; Cloud Run sets its own).
EXPOSE 8000
CMD ["python", "app/app.py"]

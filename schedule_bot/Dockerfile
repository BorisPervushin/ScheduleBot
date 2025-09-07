FROM python:3.11-slim

# Set work directory
WORKDIR /app

# Install dependencies
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY . .

# Expose default port for the FastAPI admin panel (optional)
EXPOSE 8000

# The default command runs the Telegram bot.  To run the admin web panel,
# use the command `uvicorn admin_web:app --host 0.0.0.0 --port 8000`.
CMD ["python", "bot.py"]
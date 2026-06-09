FROM mcr.microsoft.com/playwright/python:v1.44.0-jammy

# Configure Python environment
ENV PYTHONUNBUFFERED=1 \
    DEBIAN_FRONTEND=noninteractive \
    PORT=8000

# Set working directory
WORKDIR /app

# Install dependencies and pre-fetch Camoufox Firefox binary
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && python -m camoufox fetch

# Copy app files
COPY main.py benchmark_browsers.py .

# Expose target port
EXPOSE 8000

# Execute server using uvicorn
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]

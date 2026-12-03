# IGWA Police Case Diary Production Dockerfile
# Optimized for Debian Linux with Headless Chromium and Devanagari HarfBuzz Fonts

FROM python:3.11-slim

# Set environment variables
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOST=0.0.0.0 \
    PORT=8000

# Install Chromium and authentic Indic/Devanagari fonts for pixel-perfect PDF rendering
RUN apt-get update && apt-get install -y --no-install-recommends \
    chromium \
    fonts-noto-core \
    fonts-deva \
    fonts-freefont-ttf \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Set working directory
WORKDIR /app

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application files
COPY . .

# Ensure output directory exists
RUN mkdir -p /app/output

# Expose default port
EXPOSE 8000

# Start server
CMD ["python", "run_server.py"]

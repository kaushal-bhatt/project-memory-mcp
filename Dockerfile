FROM python:3.11-slim

WORKDIR /app

# Install system dependencies for sentence-transformers (optional)
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    g++ \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements and install dependencies
COPY scripts/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --trusted-host pypi.org --trusted-host pypi.python.org --trusted-host files.pythonhosted.org -r requirements.txt || \
    pip install --no-cache-dir --trusted-host pypi.org --trusted-host pypi.python.org --trusted-host files.pythonhosted.org 'mcp[cli]>=1.2.0,<2' uvicorn  # Fallback to core deps only

# Copy all scripts
COPY scripts/ /app/scripts/

# Create data output directory at runtime (not build time)
RUN mkdir -p /data

# Expose MCP server port
EXPOSE 8080

# Set default environment variables
ENV MEMORY_DATA_DIR=/data \
    PROJECT_ROOT=/project

# Default: run the MCP server
CMD ["python", "/app/scripts/mcp_server.py"]

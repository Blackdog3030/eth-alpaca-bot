FROM python:3.11-slim

# Create a non-root user and a virtualenv
RUN useradd -m -u 1000 appuser \
 && python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Install deps as the non-root user into the venv
COPY requirements.txt .
RUN chown -R appuser:appuser /app /opt/venv
USER appuser
RUN python -m pip install --upgrade pip \
 && pip install --no-cache-dir -r requirements.txt

# Copy code and create state file
COPY --chown=appuser:appuser main.py .
RUN touch state.json

CMD ["python", "main.py"]

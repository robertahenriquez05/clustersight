FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY sim.py .
ENV PYTHONUNBUFFERED=1 PROMETHEUS_DISABLE_CREATED_SERIES=True
CMD ["python", "sim.py"]

FROM python:3.13-alpine
RUN pip install --no-cache-dir paho-mqtt==2.1.0 pyyaml==6.0.2
ENV PYTHONUNBUFFERED=1
WORKDIR /app
COPY app/ /app/
CMD ["python3", "/app/main.py"]

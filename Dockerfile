FROM python:3.10-slim
WORKDIR /app
COPY requirements.txt /app/
RUN pip install --no-cache-dir -r requirements.txt
COPY logger.py /app/
COPY port_manager.py /app/
COPY templates/ /app/templates/
ENV TZ=UTC
EXPOSE 8080
CMD ["python", "/app/logger.py", "--auto-port", "--web-port", "8080", "--device-id", "3", "--interval", "1.0", "--timeout", "1.5", "--roll-min", "5"]

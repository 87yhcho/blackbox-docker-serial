FROM python:3.10-slim
WORKDIR /app
COPY logger.py /app/
COPY port_manager.py /app/
RUN pip install --no-cache-dir pyserial
ENV TZ=UTC
CMD ["python", "/app/logger.py"]

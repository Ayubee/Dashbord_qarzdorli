FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py ./
COPY web ./web
ENV DATA_DIR=/data PORT=8090
VOLUME ["/data"]
EXPOSE 8090
CMD ["python", "-u", "server.py"]

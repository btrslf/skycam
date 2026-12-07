FROM alexxit/go2rtc:latest

RUN apk add --no-cache python3

WORKDIR /app
COPY skycam_bridge.py /app/skycam_bridge.py
RUN chmod +x /app/skycam_bridge.py

ENV PYTHONUNBUFFERED=1
ENTRYPOINT ["python3", "/app/skycam_bridge.py"]

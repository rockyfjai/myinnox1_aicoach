FROM python:3.12-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends adb && rm -rf /var/lib/apt/lists/*
COPY server.py collector.py autopilot.py telemetry_engine.py ./
COPY tests ./tests
RUN python -m unittest discover -s tests -v
COPY static ./static
EXPOSE 8787
CMD ["python", "server.py"]

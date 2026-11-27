# Not built or run in development; provided for deployment.
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml ./
COPY channelwatch ./channelwatch
RUN pip install --no-cache-dir .
VOLUME ["/data"]
CMD ["python", "-m", "channelwatch.run", "monitor", "--dir", "/data/live", "--db", "/data/state.db"]

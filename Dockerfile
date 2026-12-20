FROM python:3.11-slim

# tzdata: ZoneInfo('Australia/Sydney'); git + openssh-client: the worker's gitsync step;
# tini: PID 1 that reaps orphans (the worker kills step process groups).
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata git openssh-client tini \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt deploy/constraints.txt ./
RUN pip install --no-cache-dir -r requirements.txt -c constraints.txt
COPY . .

ENV PYTHONUNBUFFERED=1

# No CMD: each Railway service sets its own start command.
ENTRYPOINT ["tini", "--"]

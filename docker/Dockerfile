# The image every task runs in. The agent has no network at run time, so
# anything it may need has to be installed here.
FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends gcc libc6-dev make \
 && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir pytest==8.3.4 hypothesis==6.122.3

# Agent code runs as this user, never as root.
RUN useradd --uid 1000 --create-home agent

ENV PYTHONDONTWRITEBYTECODE=1
WORKDIR /workspace

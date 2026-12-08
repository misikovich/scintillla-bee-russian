FROM python:3.13-slim

WORKDIR /app

COPY requirements.txt ./

# Keep pip's wheel/download cache in BuildKit (outside the image layer) so dependency updates don't re-download everything
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --disable-pip-version-check --compile -r requirements.txt

# Set after pip install so site-packages stays precompiled to .pyc for fast imports while /app:ro skips failed writes
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Copy from least- to most-frequently changed so edits to bee.py/config.yaml reuse earlier layers
COPY sounds/ ./sounds/
COPY llmcord.py fallback.py satellite.py imagegen.py viewer.py voice.py viewer.html ./
COPY bee.py config.yaml ./

# PID 1 in Linux ignores uncaught SIGTERM (waiting 10 s for SIGKILL); llmcord.py catches SIGINT cleanly via asyncio.run()
STOPSIGNAL SIGINT

CMD ["python", "llmcord.py"]

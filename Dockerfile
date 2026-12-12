# Apify Actor image. Public base image: https://hub.docker.com/r/apify/actor-python
FROM apify/actor-python:3.12

# Install dependencies first so Docker layer caching works across code changes.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Actor source.
COPY . ./

ENV PYTHONPATH=/usr/src/app/src \
    PYTHONUNBUFFERED=1

# Runs the Actor (or the stdio MCP server when MCP_MODE=1).
CMD ["python", "-m", "steam_review_pulse.actor_main"]

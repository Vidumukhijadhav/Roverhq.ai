FROM public.ecr.aws/docker/library/python:3.12-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
      bash ca-certificates curl git tar build-essential \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir "boto3>=1.35.20" \
    && useradd --create-home --uid 1000 --shell /bin/bash runner \
    && mkdir -p /home/runner/work \
    && chown -R runner:runner /home/runner

COPY agent.py /opt/worker.py
RUN chmod 755 /opt/worker.py

ENTRYPOINT ["python", "/opt/worker.py"]

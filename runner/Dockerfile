# The job environment: what untrusted and trusted build scripts actually run in. No agent, no AWS SDK,
# no credentials. The host agent starts it with --user 20000, all capabilities dropped, read-only rootfs.
FROM public.ecr.aws/docker/library/python:3.12-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
      bash ca-certificates curl git tar build-essential \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 20000 --shell /bin/bash runner \
    && mkdir -p /home/runner/work && chown -R runner:runner /home/runner

USER 20000:20000
WORKDIR /home/runner/work

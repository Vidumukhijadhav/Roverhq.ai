FROM ubuntu:22.04
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
      python3 iproute2 ca-certificates curl git tar bash coreutils build-essential \
    && rm -rf /var/lib/apt/lists/*
RUN useradd -m -u 1000 -s /bin/bash runner && mkdir -p /home/runner/work && chown -R runner:runner /home/runner
COPY agent.py /opt/agent.py
COPY init.sh /init.sh
RUN chmod 755 /init.sh /opt/agent.py

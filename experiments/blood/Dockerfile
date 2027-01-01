FROM ubuntu:24.04
RUN apt-get update -qq && apt-get install -y -qq clang lld curl ca-certificates git python3 >/dev/null
COPY install.sh /tmp/install.sh
RUN useradd -m -u 1000 b 2>/dev/null || true
USER 1000
ENV HOME=/home/ubuntu
RUN sh /tmp/install.sh --version 0.0.28
ENV PATH=/home/ubuntu/.blood/bin:/usr/bin:/bin
WORKDIR /w

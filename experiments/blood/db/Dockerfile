# The Blood image of ../Dockerfile (tag `sqlery-blood`) plus the static C libraries.
FROM sqlery-blood
USER root
RUN apt-get update -qq && apt-get install -y -qq make bison flex perl bzip2 binutils linux-libc-dev python3-venv file >/dev/null
COPY native /src/native
RUN /src/native/build.sh /tmp/build /usr/local && rm -rf /tmp/build
USER 1000
RUN mkdir -p /home/ubuntu/.cache

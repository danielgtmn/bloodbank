# Bloodbank together with what tests/hardening.py needs. The script builds this itself.
FROM debian:trixie-slim
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl clang lld git libc6-dev python3
COPY tools/install-blood.sh /tmp/
RUN /tmp/install-blood.sh /opt/blood
ENV PATH=/opt/blood:$PATH
WORKDIR /src
COPY package.blood package.lock ./
RUN blood pkg fetch
COPY src src
RUN blood build -o /bbank

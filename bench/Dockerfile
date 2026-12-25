# Builds Bloodbank for Linux arm64. Run from the project folder:
#   docker build -t bloodbank -f bench/Dockerfile .
FROM debian:trixie-slim AS build
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl clang lld git libc6-dev
ARG BLOOD=0.0.23
RUN mkdir /opt/blood && cd /tmp \
 && base=https://github.com/anomalyco/blood/releases/download/v$BLOOD file=blood-$BLOOD-linux-arm64.tar.gz \
 && curl -fsSLO $base/$file && curl -fsSLO $base/SHA256SUMS.txt \
 && grep "  $file\$" SHA256SUMS.txt | sha256sum -c - \
 && tar -xzf $file -C /opt/blood && rm $file
ENV PATH=/opt/blood:$PATH
WORKDIR /src
COPY package.blood package.lock ./
RUN blood pkg fetch
COPY src src
RUN blood build -o /bbank

FROM debian:trixie-slim
COPY --from=build /bbank /usr/local/bin/bbank
VOLUME /data
ENTRYPOINT ["bbank", "--data", "/data", "--public"]

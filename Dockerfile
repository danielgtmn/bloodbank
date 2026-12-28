# Bloodbank for Linux on arm64 and x86-64. How to use the image: README.md
FROM debian:trixie-slim AS build
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl clang lld git libc6-dev
COPY tools/install-blood.sh /tmp/
RUN /tmp/install-blood.sh /opt/blood
ENV PATH=/opt/blood:$PATH
WORKDIR /src
COPY package.blood package.lock ./
RUN blood pkg fetch
COPY src src
RUN blood build -o /bbank

FROM debian:trixie-slim
# tini passes signals on. As the first process of a container, a backup would otherwise ignore Ctrl-C.
RUN apt-get update && apt-get install -y --no-install-recommends tini && rm -rf /var/lib/apt/lists/* \
 && useradd --system --uid 10001 --user-group --no-create-home bloodbank \
 && install -d -o bloodbank -g bloodbank -m 700 /data
COPY --from=build /bbank /usr/local/bin/bbank
USER 10001:10001
VOLUME /data
EXPOSE 7070
HEALTHCHECK --interval=10s --timeout=3s --start-period=60s --start-interval=1s CMD ["bash", "-c", "exec 3<>/dev/tcp/127.0.0.1/7070 && printf 'GET /health HTTP/1.1\\r\\nHost: localhost\\r\\nConnection: close\\r\\n\\r\\n' >&3 && read -r _ status _ <&3 && [ \"$status\" = 200 ]"]
ENTRYPOINT ["tini", "--", "bbank", "--data", "/data", "--public"]
ARG VERSION=dev REVISION=
LABEL org.opencontainers.image.title="Bloodbank" \
      org.opencontainers.image.description="A distributed document database written in Blood. An experiment, not for production data." \
      org.opencontainers.image.source="https://github.com/danielgtmn/bloodbank" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.version="$VERSION" \
      org.opencontainers.image.revision="$REVISION"

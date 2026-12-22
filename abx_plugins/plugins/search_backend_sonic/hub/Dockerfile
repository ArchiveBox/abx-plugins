# syntax=docker/dockerfile:1
FROM rust:1-slim-bookworm AS build
RUN apt-get update && apt-get install -y --no-install-recommends clang git make g++ && rustup component add rustfmt
WORKDIR /src
ADD --checksum=sha256:9cf63d9500286aeb77739e0ba441f0aeaf8fbaf8697fe93b2a7c4488285adc7f https://codeload.github.com/valeriansaliou/sonic/tar.gz/refs/tags/v1.10.2 /tmp/sonic.tar.gz
RUN tar -xzf /tmp/sonic.tar.gz --strip-components=1
# Drop this patch when upstream ships LISTO (valeriansaliou/sonic#445).
ADD --checksum=sha256:048d419331919c967c23ee00f76ece6caebfd9f0f6237714c7e17bc769a43a38 https://github.com/pirate/sonic/commit/8745fa32c81c6160257c1ab6e673df83fa0b3847.patch /tmp/listo.patch
RUN git apply --include='core/*' --include='server/*' /tmp/listo.patch
COPY iid.patch /tmp/iid.patch
RUN git apply /tmp/iid.patch
RUN cargo build --locked --release -p sonic-server --bin sonic && strip target/release/sonic
# The standalone image keeps ArchiveBox's password variable and volume layout.
COPY etc/sonic.cfg /tmp/sonic.cfg
RUN sed -e 's|^auth_password = .*|auth_password = "${env.SEARCH_BACKEND_PASSWORD}"|' \
        -e 's|/data/store/|/var/lib/sonic/store/|g' -e '/^# sonic-config /d' /tmp/sonic.cfg > /etc/sonic.cfg

FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends libstdc++6 && rm -rf /var/lib/apt/lists/*
COPY --from=build /src/target/release/sonic /usr/local/bin/sonic
COPY --from=build /etc/sonic.cfg /etc/sonic.cfg
EXPOSE 1491
CMD ["/usr/local/bin/sonic", "-c", "/etc/sonic.cfg"]

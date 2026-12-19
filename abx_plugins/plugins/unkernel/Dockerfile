# Build-time only: crawls boot the resulting EROFS directly in Chrome.
FROM debian:trixie-slim AS erofs
RUN apt-get update && apt-get install -y --no-install-recommends erofs-utils
COPY debian.erofs /debian.erofs
RUN fsck.erofs --extract=/debian /debian.erofs

FROM scratch AS guest
COPY --from=erofs /debian /
COPY wheels/ /tmp/wheels/
COPY install.py /tmp/install.py
COPY provision.sh /tmp/provision.sh
ARG UNKERNEL_PLUGINS
RUN ["/bin/bash", "/tmp/provision.sh"]

FROM erofs AS image
COPY --from=guest / /guest
RUN rm /guest/tmp/provision.sh && mkfs.erofs --quiet -L kwroot -zzstd,level=6 -C131072 /abx-plugins.erofs /guest

FROM scratch
COPY --from=image /abx-plugins.erofs /

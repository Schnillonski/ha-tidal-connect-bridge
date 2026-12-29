# Stage 1: the community Tidal Connect image (32-bit armhf, Raspbian stretch).
# Only used as a file source; nothing from it runs during the build. Pinned, so that every build
# gets the same program (this is "latest" since 2023-02-10).
ARG TIDAL_IMAGE=edgecrush3r/tidal-connect@sha256:4c4cf9508d947306f3ce2d7c8766392197fa19f046a5a88e79428b8974c2dbcc
FROM --platform=linux/arm/v7 ${TIDAL_IMAGE} AS tidal

# Stage 2: the emulator for machines that can't run 32-bit ARM programs. Only the one for ARM is
# used; the package brings those for all other processors too (hundreds of MB).
FROM debian:bookworm-slim AS qemu
RUN apt-get update && apt-get install -y --no-install-recommends qemu-user-static

# Stage 3: native environment (dbus, avahi, the Python bridge).
FROM debian:bookworm-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      avahi-daemon avahi-utils dbus ca-certificates python3 procps \
 && rm -rf /var/lib/apt/lists/*
COPY --from=qemu /usr/bin/qemu-arm-static /usr/bin/

# The armhf root filesystem lives under /armhf; the Tidal program is started
# through the armhf loader with an explicit library path (no chroot needed).
COPY --from=tidal / /armhf/
RUN [ -e /usr/share/alsa ] || ln -s /armhf/usr/share/alsa /usr/share/alsa

COPY run.sh manager.py page.html /
RUN chmod +x /run.sh

CMD ["/run.sh"]

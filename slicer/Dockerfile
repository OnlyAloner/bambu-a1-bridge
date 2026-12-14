# Bambu Studio CLI для нарезки под A1: распакованный AppImage + библиотеки GUI (CLI без них не стартует)
FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive LC_ALL=C
RUN apt-get update && apt-get install -y --no-install-recommends \
      libwebkit2gtk-4.1-0 libgtk-3-0 libgl1 libegl1 libglu1-mesa libgstreamer1.0-0 libgstreamer-plugins-base1.0-0 \
      libsecret-1-0 libosmesa6 locales ca-certificates xvfb xauth \
    && rm -rf /var/lib/apt/lists/*
COPY dl/squashfs-root /opt/bambu
ENV LD_LIBRARY_PATH=/opt/bambu/bin
RUN useradd -m -u 1000 slicer || true
USER 1000
WORKDIR /work
ENV XDG_RUNTIME_DIR=/tmp HOME=/tmp
COPY run.sh /opt/run.sh
ENTRYPOINT ["/opt/run.sh"]

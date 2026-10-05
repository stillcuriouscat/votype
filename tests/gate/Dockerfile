# Pre-deploy gate image: a whole Ubuntu 24.04 desktop machine in a container.
#
# systemd runs as PID 1 so the Candidate .deb is installed with a real `apt install` and its
# packaged systemd user unit is started by a real user manager (user@UID.service via linger).
# The user session is Xvfb + gnome-shell --x11 (with the ubuntu-appindicators extension) +
# gsd-media-keys, the container's own D-Bus session bus, dconf and at-spi, and Kitty as the
# typing target. Midscene (@midscene/computer) drives the virtual screen. No audio server runs
# here: paplay and pw-record are clients of the host's sockets (mounted by scripts/deploy), so the
# host microphone is open only while a Recording runs.
#
# Built by scripts/deploy with the build context tests/ ; everything comes from the Ubuntu
# archive except the Midscene packages, which come from the npm registry (official @midscene
# scope, versions pinned by tests/gui/bun.lock).
FROM ubuntu:24.04@sha256:a853f94d226358a79c740cfc7bce0c289748f3fe3488d921d038ccd752c61b60

ARG GATE_UID=1000
ARG BUN_VERSION=1.4.2
ENV DEBIAN_FRONTEND=noninteractive LANG=C.UTF-8

# Package lists stay in the image: the gate's `apt install ./candidate.deb` runs offline, so
# every Depends of packaging/control.in is preinstalled here. Downloaded .debs live in a BuildKit
# cache mount shared by every build on this host: a changed package list downloads only what is new.
RUN --mount=type=cache,id=votype-apt-ubuntu-archives,target=/var/cache/apt,sharing=locked \
    rm -f /etc/apt/apt.conf.d/docker-clean \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
        systemd systemd-sysv dbus dbus-user-session libpam-systemd \
        xvfb xauth gnome-shell gnome-shell-extension-appindicator gnome-settings-daemon \
        gjs librsvg2-common at-spi2-core dconf-cli libgl1-mesa-dri fonts-dejavu-core fonts-wqy-microhei \
        kitty xdotool xclip x11-utils x11-xserver-utils imagemagick libnotify-bin \
        pipewire-bin pulseaudio-utils \
        python3 python3-pexpect python3-gi gir1.2-gtk-3.0 gir1.2-ayatanaappindicator3-0.1 libopencc1.1 libopencc-data \
        nodejs npm socat curl ca-certificates \
    && npm install -g "bun@${BUN_VERSION}" \
    && npm cache clean --force

# Boot only what the gate needs; never start an audio server (gnome-shell pulls PipeWire in).
RUN systemctl mask getty.target console-getty.service systemd-udevd.service systemd-udev-trigger.service \
        systemd-modules-load.service sys-kernel-debug.mount sys-kernel-tracing.mount \
    && systemctl --global mask pipewire.socket pipewire.service pipewire-pulse.socket pipewire-pulse.service \
        wireplumber.service filter-chain.service pulseaudio.socket pulseaudio.service \
    && useradd --create-home --uid "${GATE_UID}" --shell /bin/bash tester \
    && mkdir -p /var/lib/systemd/linger && touch /var/lib/systemd/linger/tester

COPY gate/image/ /
# The Polishing endpoint key is bind-mounted read-only at /run/secrets/polish_api_key at run time;
# votype and Midscene read it through their default path.
RUN dconf update \
    && systemctl enable gate-loopback@8040 gate-loopback@8050 gate-loopback@8317 \
    && install -d -o tester -g tester /home/tester/.config /home/tester/.config/cli-proxy-api \
    && ln -s /run/secrets/polish_api_key /home/tester/.config/cli-proxy-api/client_api_key

# Midscene for the GUI checks, pinned by the lockfile.
COPY gui/package.json gui/bun.lock /opt/gate-gui/
RUN --mount=type=cache,id=votype-bun,target=/root/.bun/install/cache \
    cd /opt/gate-gui && bun install --frozen-lockfile --production \
    && test -f node_modules/@midscene/computer/package.json \
    && chmod -R a+rX /opt/gate-gui

STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]

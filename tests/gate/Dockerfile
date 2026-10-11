# Pre-release check image: a whole Ubuntu 24.04 desktop machine in a container.
#
# systemd runs as PID 1 and the desktop user installs packages the way the user does, with
# `sudo dpkg -i` (sudo without a password here), so the .deb's maintainer scripts reach a real
# user manager (user@UID.service via linger). The user session is Xvfb + gnome-shell --x11 (with
# the ubuntu-appindicators extension) + gsd-media-keys, the container's own D-Bus session bus,
# dconf and at-spi; Kitty, Google Chrome and a GTK window are the typing targets. Midscene
# (@midscene/computer) drives the virtual screen. No audio server runs here: paplay and
# pw-record are clients of the host's sockets (mounted by scripts/pre-release-check), so the host
# microphone is open only while a Recording runs. The one exception is a private PipeWire
# (pipewire, wireplumber, a pw-loopback virtual microphone) that tests/gate/desktop_gate.py starts as
# plain processes for the recorder-failure and paste steps; pipewire-alsa is the arecord fallback's.
#
# Built by scripts/pre-release-check with the build context tests/ ; everything comes from the
# Ubuntu archive except Google Chrome (Google's signed apt repository) and the Midscene packages
# (the selected npm registry, official @midscene scope, versions pinned by tests/gui/bun.lock).
FROM ubuntu:24.04@sha256:a853f94d226358a79c740cfc7bce0c289748f3fe3488d921d038ccd752c61b60

ARG BUN_VERSION=1.4.2
ARG NPM_REGISTRY=https://registry.npmmirror.com
ENV DEBIAN_FRONTEND=noninteractive LANG=C.UTF-8

# The container runs offline and `dpkg -i` resolves nothing, so every Depends of
# packaging/control.in is preinstalled here, with the .deb's maintainer-script helpers
# (init-system-helpers), the user's install command (sudo) and lintian. Package lists stay in the
# image. Downloaded .debs live in a BuildKit cache mount shared by every build on this host: a
# changed package list downloads only what is new.
RUN --mount=type=cache,id=votype-apt-ubuntu-archives,target=/var/cache/apt,sharing=locked \
    rm -f /etc/apt/apt.conf.d/docker-clean \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
        systemd systemd-sysv dbus dbus-user-session libpam-systemd \
        xvfb xauth gnome-shell gnome-shell-extension-appindicator gnome-settings-daemon \
        gjs librsvg2-common at-spi2-core dconf-cli libgl1-mesa-dri fonts-dejavu-core fonts-wqy-microhei \
        kitty xdotool xclip x11-utils x11-xserver-utils imagemagick libnotify-bin \
        pipewire pipewire-bin wireplumber pipewire-alsa pulseaudio-utils \
        python3 python3-pexpect python3-gi gir1.2-gtk-3.0 gir1.2-ayatanaappindicator3-0.1 libopencc1.1 libopencc-data \
        libglib2.0-bin init-system-helpers sudo lintian \
        nodejs npm socat curl ca-certificates \
    && npm install -g --registry="${NPM_REGISTRY}" "bun@${BUN_VERSION}" \
    && npm cache clean --force

# Google Chrome, a typing target (dictation into Chrome failed on 2026-10-02), from Google's
# signed apt repository; it needs the curl and CA certificates installed above. Same cache mount.
RUN --mount=type=cache,id=votype-apt-ubuntu-archives,target=/var/cache/apt,sharing=locked \
    install -d -m 0755 /etc/apt/keyrings \
    && curl -fsSL https://dl.google.com/linux/linux_signing_key.pub -o /etc/apt/keyrings/google-chrome.asc \
    && echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/google-chrome.asc] https://dl.google.com/linux/chrome/deb/ stable main" \
        > /etc/apt/sources.list.d/google-chrome.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends google-chrome-stable

# Boot only what the gate needs; never start an audio server (gnome-shell pulls PipeWire in).
# The desktop user has a uid of its own (61003, not the host user's): per-uid kernel limits such
# as inotify instances are counted per uid across all containers and the host, so a busy host
# desktop would otherwise stop the container's user manager. The host audio sockets accept any uid.
# The base image's /usr/sbin/policy-rc.d (exit 101) stops packages from starting services; a real
# desktop has none, and the .deb's maintainer scripts must restart the daemon as they would there.
RUN systemctl mask getty.target console-getty.service systemd-udevd.service systemd-udev-trigger.service \
        systemd-modules-load.service sys-kernel-debug.mount sys-kernel-tracing.mount \
    && systemctl --global mask pipewire.socket pipewire.service pipewire-pulse.socket pipewire-pulse.service \
        wireplumber.service filter-chain.service pulseaudio.socket pulseaudio.service \
    && useradd --create-home --uid 61003 --shell /bin/bash tester \
    && echo "tester ALL=(ALL) NOPASSWD: ALL" > /etc/sudoers.d/gate-tester \
    && chmod 0440 /etc/sudoers.d/gate-tester \
    && mkdir -p /var/lib/systemd/linger && touch /var/lib/systemd/linger/tester \
    && rm -f /usr/sbin/policy-rc.d

COPY gate/image/ /
# scripts/pre-release-check writes the Polishing endpoint key to /run/secrets/polish_api_key
# (tester's, mode 0600) at run time; votype and Midscene read it through their default path.
# Google Chrome is the desktop's default browser (/etc/xdg/mimeapps.list) and, like the user's,
# has been started before: "First Run" in its profile skips the terms dialog of a first start,
# which would otherwise hide the settings page that the tray opens.
RUN dconf update \
    && systemctl enable gate-loopback@8040 gate-loopback@8050 gate-loopback@8317 \
    && install -d -o tester -g tester /home/tester/.config /home/tester/.config/cli-proxy-api \
    && ln -s /run/secrets/polish_api_key /home/tester/.config/cli-proxy-api/client_api_key \
    && install -d -o tester -g tester /home/tester/.config/google-chrome \
    && install -o tester -g tester -m 0644 /dev/null "/home/tester/.config/google-chrome/First Run"

# Midscene for the GUI checks, pinned by the lockfile.
COPY gui/package.json gui/bun.lock /opt/gate-gui/
RUN --mount=type=cache,id=votype-bun,target=/root/.bun/install/cache \
    cd /opt/gate-gui && bun install --frozen-lockfile --production --registry="${NPM_REGISTRY}" \
    && test -f node_modules/@midscene/computer/package.json \
    && chmod -R a+rX /opt/gate-gui

STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]

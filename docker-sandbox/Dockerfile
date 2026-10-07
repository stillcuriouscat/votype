# Test sandbox image: minimal Python + pytest, run as a non-root user.
# Nothing from the host home directory is ever copied in.

# A stand-in libopencc.so.1.1 (fake-opencc.c) for the converter tests (tests/thin/test_polish_off.py):
# compiled here, only the library goes into the image.
FROM python:3.12-slim AS fake-libs
RUN --mount=type=cache,id=votype-apt-debian-archives,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,id=votype-apt-debian-lists,target=/var/lib/apt/lists,sharing=locked \
    rm -f /etc/apt/apt.conf.d/docker-clean \
    && apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev
COPY fake-opencc.c /src/fake-opencc.c
RUN mkdir -p /out/fake-opencc \
    && gcc -shared -fPIC -O2 -Wall -Werror -Wl,-soname,libopencc.so.1.1 \
        -o /out/fake-opencc/libopencc.so.1.1 /src/fake-opencc.c

FROM python:3.12-slim

# A private X desktop for the typing tests (tests/thin/test_paste_typing.py): Xvfb, a window
# manager, xclip/xdotool/xprop as votype uses them, a GTK text box (system Python + PyGObject),
# a terminal that is not Kitty (xfce4-terminal: VTE, pastes with ctrl+shift+v), and Kitty
# (rendered by Mesa's software OpenGL) for `kitty @ send-text`.
# gsettings and GNOME's media-keys schema for the hotkey tests (tests/thin/test_hotkey.py). libopencc for the
# real Traditional-to-Simplified converter (votype/chinese.py), as the .deb depends on it.
# Chromium for the settings page scenarios (tests/features/), driven headless by Playwright.
# dpkg-dev for dpkg-checkbuilddeps, which scripts/run-candidate.sh uses to check a .deb's Depends.
# The real desktop tools for the black-box tests (tests/real_session.py): PipeWire + WirePlumber
# with a virtual microphone for the real pw-record, alsa-utils + pipewire-alsa for the arecord fallback,
# notify-send and the dunst notification server, strace for syscall fault injection (and for the execve
# trace of the pre-release check's pactl calls), pipewire-pulse + pulseaudio-utils so the pre-release
# check's speaker logic runs the real pactl on a PipeWire null sink (tests/thin/test_gate_checks.py), and the tray's
# AyatanaAppIndicator3 typelib so `votype daemon` with its tray runs under the system Python (python3-gi),
# the interpreter the .deb uses and the sandbox's VOTYPE_CMD (run-tests.sh).
# Downloaded packages and package lists live in BuildKit cache mounts shared by every build on
# this host, so changing the package list re-downloads only the new packages, not all of them.
RUN --mount=type=cache,id=votype-apt-debian-archives,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,id=votype-apt-debian-lists,target=/var/lib/apt/lists,sharing=locked \
    rm -f /etc/apt/apt.conf.d/docker-clean \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
        xvfb xauth metacity dbus dbus-x11 xclip xdotool x11-utils \
        python3 python3-gi gir1.2-gtk-3.0 fonts-dejavu-core xfce4-terminal \
        kitty libgl1-mesa-dri libglib2.0-bin gnome-settings-daemon-common libopencc1.1 libopencc-data chromium \
        pipewire pipewire-bin wireplumber pipewire-alsa alsa-utils libnotify-bin dunst strace \
        gir1.2-ayatanaappindicator3-0.1 dpkg-dev pipewire-pulse pulseaudio-utils

RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin sandbox

COPY requirements.txt /tmp/requirements.txt
RUN --mount=type=cache,id=votype-pip,target=/root/.cache/pip \
    pip install --disable-pip-version-check -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

COPY --from=fake-libs /out/ /opt/votype-test/

USER sandbox
WORKDIR /workspace
CMD ["python", "-m", "pytest"]

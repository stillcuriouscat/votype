# Test sandbox image: minimal Python + pytest, run as a non-root user.
# Nothing from the host home directory is ever copied in.
FROM python:3.12-slim

# A private X desktop for the typing tests (tests/thin/test_paste_typing.py): Xvfb, a window
# manager, xclip/xdotool/xprop as votype uses them, a GTK text box (system Python + PyGObject),
# and Kitty (rendered by Mesa's software OpenGL) for `kitty @ send-text`.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        xvfb xauth metacity dbus dbus-x11 xclip xdotool x11-utils \
        python3 python3-gi gir1.2-gtk-3.0 fonts-dejavu-core \
        kitty libgl1-mesa-dri \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin sandbox

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --disable-pip-version-check -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

USER sandbox
WORKDIR /workspace
CMD ["python", "-m", "pytest"]

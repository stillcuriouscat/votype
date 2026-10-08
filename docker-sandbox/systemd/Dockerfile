# The test sandbox image (docker-sandbox/Dockerfile) as a whole machine: systemd runs as PID 1, the
# test user `sandbox` (uid 10001) gets a real systemd user manager (user@10001.service), and a second
# real user `other` (uid 10002) exists for the "another user" checks.
#
# Built by docker-sandbox/lib.sh (systemd_sandbox_image) on top of the sandbox image of the same checkout, so
# it adds only the few systemd packages (Debian archive, through the same BuildKit cache mounts).
ARG SANDBOX_IMAGE
FROM ${SANDBOX_IMAGE}

USER root
RUN --mount=type=cache,id=votype-apt-debian-archives,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,id=votype-apt-debian-lists,target=/var/lib/apt/lists,sharing=locked \
    apt-get update \
    && apt-get install -y --no-install-recommends systemd systemd-sysv dbus-user-session libpam-systemd

# Boot only what the tests need. The user manager runs no audio server, notification server or
# desktop service of its own: the tests start their own (tests/real_session.py), with their own
# XDG_RUNTIME_DIR, and a unit started behind their back would change what `alone` tests observe.
RUN systemctl mask getty.target console-getty.service systemd-udevd.service systemd-udev-trigger.service \
        systemd-modules-load.service sys-kernel-debug.mount sys-kernel-tracing.mount sys-kernel-config.mount \
        sys-fs-fuse-connections.mount systemd-random-seed.service systemd-update-utmp.service \
        systemd-tmpfiles-clean.timer apt-daily.timer apt-daily-upgrade.timer dpkg-db-backup.timer e2scrub_all.timer \
        fstrim.timer \
    && systemctl --global mask pipewire.socket pipewire.service pipewire-pulse.socket pipewire-pulse.service \
        wireplumber.service filter-chain.service dunst.service \
    && useradd --uid 10002 --no-create-home --shell /usr/sbin/nologin other

COPY image/ /
# The test user's manager starts at boot (as linger would; /var/lib/systemd is a tmpfs at run time),
# and the second user's command socket listens.
RUN systemctl add-wants multi-user.target user@10001.service \
    && systemctl enable votype-other-user.socket

# PID 1 (as in the gate container, scripts/pre-release-check) needs two privileges for its first step
# only, and gives both up before systemd starts:
#   1. Docker mounts the container's own cgroup2 read-only, and systemd must create its cgroups there.
#      Remounting it read-write needs CAP_SYS_ADMIN and a mount that AppArmor's docker-default profile
#      forbids, so the container starts with SYS_ADMIN and unconfined (Docker 24 has no option for a
#      writable cgroup; Docker 25 added --security-opt writable-cgroups).
#   2. Then back under docker-default (AppArmor), and SYS_ADMIN out of the bounding set, so neither
#      systemd nor anything it starts can get it again (setpriv needs CAP_SETPCAP for that).
STOPSIGNAL SIGRTMIN+3
CMD ["/bin/sh", "-c", "set -eu; mount -o remount,rw /sys/fs/cgroup; \
if [ \"$(cat /sys/module/apparmor/parameters/enabled 2>/dev/null || true)\" = Y ]; then \
printf 'exec docker-default' > /proc/self/attr/apparmor/exec 2>/dev/null \
|| printf 'exec docker-default' > /proc/self/attr/exec; fi; \
exec setpriv --bounding-set -sys_admin /sbin/init"]

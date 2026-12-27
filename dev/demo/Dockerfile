# Arch with a stand-in for the AUR, to record vetaur in. See record.py.
# The base-devel image of 22 December 2026. The keyring goes first, or newer signing keys are unknown.
FROM archlinux@sha256:754e5935939a70ad97ee24578ecab61bd0d04575d9d6ad0a4063bda57c825d36
RUN pacman -Sy --noconfirm --needed archlinux-keyring \
    && pacman -Su --noconfirm --needed git python openssl \
    && useradd --create-home demo \
    && echo 'demo ALL=(ALL) NOPASSWD: ALL' >/etc/sudoers.d/demo
# A certificate for the stand-in, so that paru, Git and vetaur use it unchanged.
RUN openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj "/CN=aur.archlinux.org" \
        -addext "subjectAltName=DNS:aur.archlinux.org" -keyout /etc/aur.key -out /etc/aur.crt \
    && trust anchor /etc/aur.crt
COPY inside /opt/demo
RUN ln -s /opt/demo/claude /usr/bin/claude

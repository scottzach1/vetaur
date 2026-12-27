# Arch with a stand-in for the AUR, to record vetaur in. See record.py.
FROM archlinux:base-devel
RUN pacman -Syu --noconfirm --needed git python openssl && useradd --create-home demo \
    && echo 'demo ALL=(ALL) NOPASSWD: ALL' >/etc/sudoers.d/demo
# A certificate for the stand-in, so that paru, Git and vetaur use it unchanged.
RUN openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj "/CN=aur.archlinux.org" \
        -addext "subjectAltName=DNS:aur.archlinux.org" -keyout /etc/aur.key -out /etc/aur.crt \
    && trust anchor /etc/aur.crt
COPY inside /opt/demo
RUN ln -s /opt/demo/claude /usr/bin/claude

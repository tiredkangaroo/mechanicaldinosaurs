#!/bin/sh
# Connects this VM to its Mechanical Dinosaurs shared folder, now and at every boot.
set -eu

URL='@URL@'
DIR='/mnt/shared'

# In a function, so the shell has read the whole script before it runs: installing a
# package could otherwise swallow the rest of it when it is piped into sh.
main() {
if [ "$(id -u)" != 0 ]; then
    echo "Run this with sudo." >&2
    exit 1
fi

if ! command -v mount.davfs >/dev/null 2>&1; then
    echo "Installing davfs2..."
    if command -v apt-get >/dev/null 2>&1; then
        export DEBIAN_FRONTEND=noninteractive
        apt-get update -qq
        apt-get install -y davfs2
    elif command -v dnf >/dev/null 2>&1; then
        dnf install -y davfs2
    elif command -v zypper >/dev/null 2>&1; then
        zypper --non-interactive install davfs2
    elif command -v apk >/dev/null 2>&1; then
        apk add davfs2
    elif command -v pacman >/dev/null 2>&1; then
        pacman -S --noconfirm davfs2
    else
        echo "Install davfs2 with your package manager, then run this again." >&2
        exit 1
    fi
fi

mkdir -p "$DIR"

# The folder needs no password; the address is the secret. Notice changes made in the
# console within seconds, and send changes made here right away.
CONF=/etc/davfs2/davfs2.conf
touch "$CONF"
if ! grep -qxF "[$DIR]" "$CONF"; then
    cat >>"$CONF" <<EOF

[$DIR]
ask_auth 0
dir_refresh 5
file_refresh 1
delay_upload 0
EOF
fi

# Files belong to the person who ran sudo, and can be run inside this VM.
OWNER="uid=${SUDO_UID:-0},gid=${SUDO_GID:-0}"
FSTAB=$(mktemp)
grep -v "[[:space:]]$DIR[[:space:]]" /etc/fstab >"$FSTAB" || true
echo "$URL $DIR davfs rw,exec,$OWNER,file_mode=755,dir_mode=755,_netdev,nofail 0 0" >>"$FSTAB"
cat "$FSTAB" >/etc/fstab
rm -f "$FSTAB"

if grep -q " $DIR " /proc/mounts; then
    umount "$DIR"
fi
mount "$DIR"
echo "The shared folder is ready at $DIR"
}

main </dev/null

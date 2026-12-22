#!/bin/bash
# Runs once as root in the VM that a desktop image is made from: installs the desktop,
# makes it log in by itself, and shuts the VM down.
# usage: desktop.sh <report URL>
report_url=$1

report() { curl -fsS --max-time 10 --data-binary "$1" "$report_url" >/dev/null; }
trap 'report "state failed
message installing the desktop failed: $BASH_COMMAND"; exit 1' ERR

cloud-init status --wait >/dev/null || true

if command -v apt-get >/dev/null; then
    export DEBIAN_FRONTEND=noninteractive
    apt=(apt-get -y -o DPkg::Lock::Timeout=900 -o Acquire::Retries=5)
    "${apt[@]}" update
    "${apt[@]}" upgrade
    # names differ between releases: install the ones this one has
    packages=()
    for package in xfce4 xfce4-terminal thunar thunar-archive-plugin xarchiver unzip mousepad ristretto \
        xserver-xorg xinit lightdm lightdm-gtk-greeter dbus-x11 xdg-utils xdg-user-dirs at-spi2-core \
        policykit-1-gnome mate-polkit gvfs fonts-dejavu fonts-noto-color-emoji pavucontrol libfuse2t64 libfuse2 \
        firefox-esr firefox; do
        case $package in firefox) [[ " ${packages[*]} " == *" firefox-esr "* ]] && continue ;; esac
        if [ -n "$(apt-cache policy "$package" | grep 'Candidate: [^(]')" ]; then packages+=("$package"); fi
    done
    "${apt[@]}" install --no-install-recommends "${packages[@]}"
    "${apt[@]}" clean
else
    dnf -y --refresh upgrade
    dnf -y install @xfce-desktop lightdm lightdm-gtk-greeter xfce4-terminal thunar mousepad unzip xarchiver firefox
    dnf clean all
fi

mkdir -p /etc/lightdm/lightdm.conf.d
cat >/etc/lightdm/lightdm.conf.d/50-md.conf <<'CONF'
[Seat:*]
autologin-user=md
autologin-user-timeout=0
autologin-session=xfce
user-session=xfce
CONF
systemctl enable lightdm.service || true # Debian enables it through a different link
systemctl set-default graphical.target

# never lock or blank: nobody has a password to get back in with
mkdir -p /etc/X11/xorg.conf.d
cat >/etc/X11/xorg.conf.d/50-md.conf <<'CONF'
Section "ServerFlags"
    Option "BlankTime" "0"
    Option "StandbyTime" "0"
    Option "SuspendTime" "0"
    Option "OffTime" "0"
EndSection
CONF

# the first login opens the downloads
install -d -o md -g md /home/md/Downloads /home/md/.config /home/md/.config/autostart
cat >/home/md/.config/autostart/md-downloads.desktop <<'CONF'
[Desktop Entry]
Type=Application
Name=Show downloads
Exec=sh -c 'rm -f "$HOME/.config/autostart/md-downloads.desktop"; exec thunar "$HOME/Downloads"'
CONF
chown md:md /home/md/.config/autostart/md-downloads.desktop

# each VM made from this image sets itself up as a new one
cloud-init clean --logs --machine-id
rm -f /etc/ssh/ssh_host_*
sync
trap - ERR
# the image isn't used unless this arrives, so keep trying
until report "state ready"; do sleep 5; done
systemctl poweroff

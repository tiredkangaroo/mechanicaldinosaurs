#!/bin/bash
# Runs once as root in a new VM: downloads the files it was launched with and says so.
# usage: launch.sh <report URL>
report_url=$1
here=/usr/local/lib/md
downloads=/home/md/Downloads
results=$(mktemp)

report() {
    { echo "state $1"; cat "$results"; } |
        curl -fsS --max-time 10 --retry 5 --retry-delay 2 --retry-connrefused --data-binary @- "$report_url" >/dev/null
}

systemctl daemon-reload
systemctl restart getty@tty1.service

report downloading
install -d -o md -g md "$downloads"
index=0
while IFS=$'\t' read -r url name; do # the name in the URL, decoded
    part=$(runuser -u md -- mktemp -d "$downloads/.part-XXXXXX")
    # the server can give another name
    save_as=(--remote-name --remote-header-name)
    [ -n "$name" ] || save_as=(--output download)
    if problem=$(cd "$part" && runuser -u md -- curl -fsSL --globoff --proto '=http,https' --proto-redir '=http,https' \
        --retry 5 --retry-delay 3 --retry-connrefused --connect-timeout 30 --speed-limit 1 --speed-time 60 "${save_as[@]}" -- "$url" 2>&1); then
        saved=$(ls -A "$part" | head -n 1)
        file=$saved
        path=${url%%[?#]*}
        if [ "$file" = "${path##*/}" ]; then file=$name; fi
        target=$file
        for ((n = 2; ; n++)); do
            [ -e "$downloads/$target" ] || break
            target="$n-$file"
        done
        mv -- "$part/$saved" "$downloads/$target"
        echo "file $index ok $target" >>"$results"
    else
        echo "file $index failed $(tail -n 1 <<<"$problem")" >>"$results"
    fi
    rm -rf -- "$part"
    index=$((index + 1))
    report downloading
done <"$here/urls"
report ready
rm -f "$results"

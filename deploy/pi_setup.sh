#!/bin/sh
set -eu

config_dir="${XDG_CONFIG_HOME:-$HOME/.config}/cc26-voice-robot"
source_dir=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
umask 077

case "${1:-}" in
    csr)
        install -d -m 700 "$config_dir"
        if [ ! -s "$config_dir/device.key" ]; then
            openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -out "$config_dir/device.key"
        fi
        openssl req -new -key "$config_dir/device.key" -subj /CN=cc26-voice-robot-pi -out "$config_dir/device.csr"
        printf '%s\n' "$config_dir/device.csr"
        ;;
    install)
        if [ "$#" -ne 2 ]; then
            printf '%s\n' 'Usage: sh deploy/pi_setup.sh install DEVICE_OUTPUT_DIRECTORY' >&2
            exit 2
        fi
        incoming=$2
        key_public=$(openssl pkey -in "$config_dir/device.key" -pubout)
        cert_public=$(openssl x509 -in "$incoming/device.crt" -pubkey -noout)
        if [ "$key_public" != "$cert_public" ]; then
            printf '%s\n' 'The supplied certificate does not match this Pi device key.' >&2
            exit 1
        fi
        install -m 600 "$incoming/device.crt" "$config_dir/device.crt"
        install -m 600 "$incoming/aws-bridge-config.json" "$config_dir/aws-bridge-config.json"
        install -m 600 "$source_dir/voice-robot/pi_aws_bridge.py" "$config_dir/pi_aws_bridge.py"
        unit_root="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
        install -d "$unit_root"
        cat > "$unit_root/cc26-voice-robot-aws.service" <<UNIT
[Unit]
Description=Authenticated bridge to the AWS conversation robot

[Service]
ExecStart=/usr/bin/python3 "$config_dir/pi_aws_bridge.py" --config "$config_dir/aws-bridge-config.json" --port 18997
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
UNIT
        systemctl --user daemon-reload
        systemctl --user enable cc26-voice-robot-aws.service
        systemctl --user restart cc26-voice-robot-aws.service
        printf '%s\n' 'Open http://localhost:18997/aws-voice/fast in Chromium on the Pi.'
        ;;
    *)
        printf '%s\n' 'Usage: sh deploy/pi_setup.sh csr | install DEVICE_OUTPUT_DIRECTORY' >&2
        exit 2
        ;;
esac

#!/bin/sh
# Render pjsip.conf from the template with values from the environment, then run Asterisk.
set -eu
: "${SIP_6001_PASSWORD:?set SIP_6001_PASSWORD}"
: "${SIP_6002_PASSWORD:?set SIP_6002_PASSWORD}"
: "${SBC_HOST:=127.0.0.2}"
: "${VOICE_WORKERS:?set VOICE_WORKERS (comma-separated Voice telephony worker hosts)}"
export SIP_6001_PASSWORD SIP_6002_PASSWORD SBC_HOST VOICE_WORKERS
sed -e "s|\${SIP_6001_PASSWORD}|$SIP_6001_PASSWORD|g" \
    -e "s|\${SIP_6002_PASSWORD}|$SIP_6002_PASSWORD|g" \
    -e "s|\${SBC_HOST}|$SBC_HOST|g" \
    /etc/asterisk/pjsip.conf.template > /etc/asterisk/pjsip.conf
exec asterisk -f -U asterisk -G asterisk

# Asterisk 20 LTS (20.15+: chan_audiosocket forwards keypad DTMF) from Alpine packages.
FROM alpine:3.23
RUN apk add --no-cache asterisk asterisk-curl asterisk-sounds-en asterisk-sounds-moh tini \
 && rm -rf /etc/asterisk/* \
 && mkdir -p /var/run/asterisk /var/log/asterisk /var/spool/asterisk \
 && chown -R asterisk:asterisk /var/run/asterisk /var/log/asterisk /var/spool/asterisk /var/lib/asterisk /etc/asterisk
COPY config/ /etc/asterisk/
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh && chown -R asterisk:asterisk /etc/asterisk
EXPOSE 5060/udp 10000-10099/udp
HEALTHCHECK --interval=15s --timeout=5s CMD asterisk -rx "core show uptime" >/dev/null || exit 1
ENTRYPOINT ["/sbin/tini", "--", "/usr/local/bin/docker-entrypoint.sh"]

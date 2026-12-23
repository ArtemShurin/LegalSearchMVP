#!/bin/sh
set -eu
cd "$(dirname "$0")"
umask 077
ip=${1:?Server IPv4 required}
docker compose version
if [ ! -e .env ]; then
    printf 'ADMIN_KEY=%s\nREAD_KEY=%s\n' "$(openssl rand -hex 32)" "$(openssl rand -hex 32)" > .env
fi
mkdir -p tls
if [ ! -e tls/server.crt ]; then
    openssl req -new -x509 -newkey rsa:3072 -nodes -days 365 -subj "/CN=$ip" \
      -addext "subjectAltName=IP:$ip" -keyout tls/server.key -out tls/server.crt
fi
docker compose up -d

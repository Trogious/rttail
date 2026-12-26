#!/bin/sh -
PYTHON=python3
CLIENT=./client.py
# RTT_CA_FILE:     the server must present a certificate signed by this CA
# RTT_SERVER_NAME: if set, that certificate must also be issued for this name
export \
RTT_HOST='0.0.0.0' \
RTT_PORT=13013 \
RTT_CERT_FILE='./client.pem' \
RTT_CERT_KEY='./client.key' \
RTT_CA_FILE='./ca.pem' \
RTT_SERVER_NAME='' \
RTT_CHDIR='.' \
RTT_LATEST_FILE='./latest.txt' \
RTT_SOCKET_TIMEOUT=60 \
RTT_DOWNLOAD_CMD='txd.sh'
if [ $# -eq 1 -a x"$1" = x"-n" ]; then
  $PYTHON $CLIENT "$@" &
else
  $PYTHON $CLIENT "$@"
fi

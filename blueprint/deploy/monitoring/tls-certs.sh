#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Make a throwaway CA and a Collector server certificate for trying compose.tls.yaml.
# Not for production: issue real certificates from your own PKI.

set -euo pipefail
if [[ $# -ne 1 ]]; then
    echo "usage: $0 DIRECTORY" >&2
    exit 2
fi
mkdir -p "$1"
cd "$1"

curve=(-newkey ec -pkeyopt ec_paramgen_curve:P-256)
days=30
openssl req -x509 -new -nodes "${curve[@]}" -days "$days" \
    -keyout ca.key -out ca.crt -subj "/CN=Attribution monitoring test CA" \
    -addext "basicConstraints=critical,CA:TRUE" -addext "keyUsage=critical,keyCertSign,cRLSign"
openssl req -new -nodes "${curve[@]}" -keyout server.key -out server.csr -subj "/CN=collector"
# Valid for the Collector on the Compose network and through its localhost-published ports.
openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -set_serial "0x$(openssl rand -hex 16)" -days "$days" \
    -out server.crt -extfile <(printf '%s\n' \
        "basicConstraints=CA:FALSE" \
        "keyUsage=critical,digitalSignature" \
        "extendedKeyUsage=serverAuth" \
        "subjectAltName=DNS:collector,DNS:localhost,IP:127.0.0.1")
# The CA key is not needed again; removing it means nothing else can be signed with this CA.
rm ca.key server.csr
# The Collector runs as another user (UID 10001) and must read its key through the bind mount.
chmod 644 server.key
echo "wrote ca.crt, server.crt and server.key to $(pwd)"

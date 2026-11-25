#!/bin/bash
# Разово: A shoutout.katlex.com → ingress-нода кластера (без проксирования Cloudflare).
# Токен Cloudflare берётся из секрета cert-manager в кластере.
set -euo pipefail
NAME=shoutout.katlex.com ZONE=katlex.com IP=${INGRESS_IP:-89.167.53.125}
TOKEN=$(kubectl --context "${KUBE_CONTEXT:-katlex}" -n cert-manager get secret cloudflare-api-token -o jsonpath='{.data.api-token}' | base64 -d)
API=https://api.cloudflare.com/client/v4
cf() { curl -fsS -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" "$@"; }
ZONE_ID=$(cf "$API/zones?name=$ZONE" | jq -r '.result[0].id')
BODY=$(jq -n --arg n "$NAME" --arg ip "$IP" '{type:"A", name:$n, content:$ip, ttl:300, proxied:false}')
REC_ID=$(cf "$API/zones/$ZONE_ID/dns_records?type=A&name=$NAME" | jq -r '.result[0].id // empty')
if [ -n "$REC_ID" ]; then
  cf -X PUT "$API/zones/$ZONE_ID/dns_records/$REC_ID" -d "$BODY" | jq -r '.result | "обновлено: \(.name) → \(.content)"'
else
  cf -X POST "$API/zones/$ZONE_ID/dns_records" -d "$BODY" | jq -r '.result | "создано: \(.name) → \(.content)"'
fi

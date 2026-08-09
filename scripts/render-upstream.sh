#!/usr/bin/env bash
set -Eeuo pipefail

color="${1:?Usage: render-upstream.sh blue|green}"

case "$color" in
  blue|green)
    ;;
  *)
    echo "Invalid deployment color: $color" >&2
    exit 2
    ;;
esac

mkdir -p nginx/runtime

temporary_file="nginx/runtime/active-upstream.conf.tmp"

cat > "$temporary_file" <<NGINX
upstream amicyt_backend {
    zone amicyt_backend 64k;

    # Docker's embedded DNS resolver.
    resolver 127.0.0.11 valid=10s ipv6=off;

    server app_${color}:8000 resolve;
    keepalive 32;
}

map \$host \$deployment_color {
    default ${color};
}
NGINX

mv "$temporary_file" nginx/runtime/active-upstream.conf
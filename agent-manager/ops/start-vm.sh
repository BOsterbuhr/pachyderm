#!/bin/sh
# Local OpenShell 0.1.10 on Apple silicon. Start in the foreground.
set -eu
umask 077
root=$(cd "${1:?supply a private, absolute runtime directory}" && pwd -P)
case "$root" in
  /|"$HOME"|*[\"\\]*) echo "Unsafe runtime directory" >&2; exit 2;;
esac
[ "$(stat -f '%u:%Lp' "$root")" = "$(id -u):700" ] || {
  echo "Use an owned, mode 700 runtime directory" >&2; exit 2;
}
home="$root/home"
bin="$root/os10/bin"
tls="$home/.local/state/openshell/tls"
config="$home/vm.toml"
[ ! -L "$home" ] && [ ! -L "$config" ] || exit 2
mkdir -p "$home" "$root/logs"
[ "$(stat -f '%u:%Lp' "$home")" = "$(id -u):700" ] || exit 2
export PATH="$bin:$root/bin:/opt/homebrew/opt/e2fsprogs/sbin:/opt/homebrew/opt/e2fsprogs/bin:/usr/bin:/bin"
[ "$("$bin/openshell" --version)" = 'openshell 0.1.10' ]
[ -x "$bin/openshell-driver-vm" ]
private() {
  env -i PATH="$PATH" HOME="$home" OPENSHELL_TELEMETRY_ENABLED=false OPENSHELL_LOCAL_TLS_DIR="$tls" "$@"
}
if [ "${2-}" = register ]; then
  if [ ! -f "$home/.config/openshell/gateways/pam-vm/metadata.json" ]; then
    private openshell gateway add https://127.0.0.1:17671 --local --name pam-vm
  fi
  private openshell -g pam-vm gateway info -o json
  exit
fi
[ "$#" = 1 ] || exit 2
if [ ! -f "$config" ]; then
  if [ ! -d "$tls" ]; then
    private openshell-gateway generate-certs --output-dir "$tls" \
      --server-san host.docker.internal --server-san host.openshell.internal \
      --server-san 127.0.0.1 --server-san localhost
  fi
  state=$(mktemp -d /tmp/pamvm.XXXXXX)
  ( set -C
    cat > "$config" <<TOML
[openshell]
version = 2
[openshell.gateway]
bind_address = "127.0.0.1:17671"
compute_driver = "vm"
guest_tls_ca = "$tls/ca.crt"
[openshell.gateway.gateway_jwt]
signing_key_path = "$tls/jwt/signing.pem"
public_key_path = "$tls/jwt/public.pem"
kid_path = "$tls/jwt/kid"
gateway_id = "openshell"
[openshell.drivers.vm]
state_dir = "$state"
driver_dir = "$bin"
default_image = "docker.io/library/python@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2"
grpc_endpoint = "https://127.0.0.1:17671"
vcpus = 1
mem_mib = 768
overlay_disk_mib = 1024
sandbox_uid = 1500
sandbox_gid = 1500
TOML
  )
fi
private openshell-gateway config preflight -- --config "$config" --compute-driver vm
exec env -i HOME="$home" PATH="$PATH" OPENSHELL_TELEMETRY_ENABLED=false \
  OPENSHELL_LOCAL_TLS_DIR="$tls" openshell-gateway --config "$config" \
  --enable-mtls-auth true --tls-client-ca "$tls/ca.crt" --tls-cert "$tls/server/tls.crt" \
  --tls-key "$tls/server/tls.key" --db-url "sqlite://$home/openshellvm.db?mode=rwc" \
  >> "$root/logs/gateway-vm" 2>&1

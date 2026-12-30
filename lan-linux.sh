#!/bin/sh
# ให้ VM อยู่วง LAN เดียวกับคอม (ต้องต่อสายแลน)   ตั้งค่า: sh lan-linux.sh   ยกเลิก: sh lan-linux.sh remove
set -eu
[ "$(id -u)" = 0 ] || exec sudo sh "$0" "$@"
stop() { echo "$1" >&2; exit 1; }
command -v nmcli >/dev/null || stop "ใช้ได้กับ Linux ที่ใช้ NetworkManager เท่านั้น (Ubuntu Desktop, Mint, Fedora)"
state=/etc/qemu/anyvm-lan.old  # ชื่อการเชื่อมต่อเดิม ใช้ตอนย้อนกลับ
restore() {
    nmcli connection delete anyvm-port >/dev/null 2>&1 || true
    nmcli connection delete anyvm-lan >/dev/null 2>&1 || true
    [ ! -f "$state" ] || nmcli connection up "$(cat "$state")" >/dev/null || true
    rm -f "$state"
    [ ! -f /etc/qemu/bridge.conf ] || sed -i '/^allow anyvm-lan$/d' /etc/qemu/bridge.conf
}
if [ "${1:-}" = remove ]; then restore; echo "กลับไปใช้เน็ตแบบเดิมแล้ว"; exit; fi

card=$(ip -4 route show default | sed -n '1s/.* dev \([^ ]*\).*/\1/p')
[ -n "$card" ] || stop "คอมยังไม่ได้ต่อเน็ต"
[ "$card" != anyvm-lan ] || stop "ตั้งค่าไว้แล้ว"
[ ! -e "/sys/class/net/$card/wireless" ] || stop "คอมใช้ Wi-Fi อยู่ ซึ่งทำวงเดียวกันไม่ได้ ให้ต่อสายแลนก่อน"
old=$(nmcli -g GENERAL.CONNECTION device show "$card")
[ "$(nmcli -g GENERAL.TYPE device show "$card")" = ethernet ] && [ -n "$old" ] || stop "$card ไม่ใช่สายแลนที่ NetworkManager ดูแล"
[ "$(nmcli -g ipv4.method connection show "$old")" = auto ] || stop "คอมตั้ง IP เองไว้ สคริปต์นี้รองรับเฉพาะ IP อัตโนมัติ (DHCP)"

echo "กำลังตั้งค่า เน็ตของคอมจะหลุดชั่วครู่"
mkdir -p /etc/qemu
printf %s "$old" > "$state"
trap 'echo "ไม่สำเร็จ กำลังคืนค่าเดิม" >&2; restore; exit 1' INT TERM HUP EXIT
nmcli connection add type bridge con-name anyvm-lan ifname anyvm-lan bridge.stp no \
    bridge.mac-address "$(cat "/sys/class/net/$card/address")" connection.autoconnect-slaves 1 >/dev/null
nmcli connection add type ethernet con-name anyvm-port ifname "$card" master anyvm-lan connection.autoconnect-priority 10 >/dev/null
nmcli connection up anyvm-port >/dev/null
i=0
until ip -4 route show default | grep -q 'dev anyvm-lan'; do
    i=$((i + 1)); [ $i -le 30 ] || exit 1
    sleep 1
done
grep -qx 'allow anyvm-lan' /etc/qemu/bridge.conf 2>/dev/null || echo 'allow anyvm-lan' >> /etc/qemu/bridge.conf
helper=
for f in /usr/lib/qemu/qemu-bridge-helper /usr/libexec/qemu-bridge-helper; do [ ! -f "$f" ] || helper=$f; done
[ -n "$helper" ] || { echo "ไม่พบ qemu-bridge-helper ติดตั้ง QEMU ก่อน" >&2; exit 1; }
if command -v dpkg-statoverride >/dev/null; then  # ให้สิทธิ์อยู่ต่อหลังอัปเดต QEMU
    dpkg-statoverride --list "$helper" >/dev/null || dpkg-statoverride --update --add root root 4755 "$helper"
fi
chmod 4755 "$helper"
trap - INT TERM HUP EXIT
echo "เสร็จแล้ว ใน AnyVM เลือก ปรับแต่ง > อินเทอร์เน็ต > วงเดียวกับคอม: anyvm-lan"

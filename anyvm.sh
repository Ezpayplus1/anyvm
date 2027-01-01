#!/bin/sh
# เปิด AnyVM บน Linux และติดตั้งสิ่งที่ขาดให้ในครั้งแรก
set -e
cd "$(dirname "$0")"
if ! command -v qemu-system-x86_64 >/dev/null || ! command -v qemu-img >/dev/null; then
    echo "ติดตั้ง QEMU (ต้องใช้รหัสผ่านของเครื่อง)"
    if command -v apt-get >/dev/null; then
        sudo apt-get update
        sudo apt-get install -y python3 qemu-system-x86 qemu-system-arm qemu-utils ovmf qemu-efi-aarch64 swtpm
    elif command -v dnf >/dev/null; then
        sudo dnf install -y python3 qemu-system-x86 qemu-system-aarch64 qemu-img edk2-ovmf edk2-aarch64 swtpm
    elif command -v pacman >/dev/null; then
        sudo pacman -S --needed python qemu-full edk2-ovmf edk2-aarch64 swtpm
    else
        echo "ไม่รู้จักตัวติดตั้งแพ็กเกจของเครื่องนี้ ติดตั้ง QEMU, OVMF และ swtpm เองก่อน"
        exit 1
    fi
fi
if command -v apt-get >/dev/null && [ ! -e /usr/share/OVMF ]; then  # มี QEMU อยู่แล้วแต่ไม่มี UEFI
    sudo apt-get install -y ovmf
fi
if [ -e /dev/kvm ] && [ ! -w /dev/kvm ]; then
    echo "เปิดสิทธิ์ใช้ตัวเร่ง VM (KVM)"
    sudo usermod -aG kvm "$(id -un)"
    exec sg kvm -c "python3 anyvm.py $*"  # ใช้สิทธิ์ใหม่ได้เลยโดยไม่ต้องออกจากระบบ
fi
exec python3 anyvm.py "$@"

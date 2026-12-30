# AnyVM

โปรแกรมสร้างและเปิด VM บนเครื่องของคุณเอง ควบคุมและดูหน้าจอผ่านเบราว์เซอร์ ใช้ QEMU เป็นตัวรัน และใช้ Tart สำหรับ macOS

## Windows

1. เปิดตัวเร่ง VM (ครั้งเดียว): เปิด PowerShell แบบ Administrator รันคำสั่งนี้ แล้วรีสตาร์ตเครื่อง

```powershell
dism /online /enable-feature /featurename:HypervisorPlatform /all
```

2. ดับเบิลคลิก `AnyVM.bat` ครั้งแรกจะติดตั้ง Python และ QEMU ให้ผ่าน winget

ถ้าหน้า VM ขึ้นว่า "ช้า" แปลว่ายังไม่ได้ทำข้อ 1 หรือยังไม่ได้เปิด Virtualization (VT-x / AMD-V) ใน BIOS ของเครื่อง

### จะลง Windows 11 เป็น VM บนเครื่อง Windows 11

QEMU บน Windows ไม่มี TPM และ Secure Boot ที่ Windows 11 ต้องการ ให้รัน AnyVM ใน WSL2 แทน เริ่มจาก PowerShell

```powershell
wsl --install -d Ubuntu
```

แล้วทำตามหัวข้อ Linux ในหน้าต่าง Ubuntu และเปิดลิงก์ที่ได้ในเบราว์เซอร์ของ Windows ตามปกติ ไฟล์ในไดรฟ์ C ใส่เป็น `/mnt/c/...`

## Linux

```bash
sudo apt install qemu-system-x86 qemu-system-arm qemu-utils ovmf qemu-efi-aarch64 swtpm
```

```bash
sudo usermod -aG kvm $USER
```

ออกจากระบบแล้วเข้าใหม่หนึ่งครั้ง (ใน WSL ใช้ `wsl --shutdown` แล้วเปิดใหม่) จากนั้นรัน

```bash
python3 anyvm.py
```

คำสั่งติดตั้งข้างบนสำหรับ Ubuntu/Debian ส่วน Fedora และ Arch ใช้แพ็กเกจ QEMU, OVMF และ swtpm ของตัวเอง

## Mac

```bash
brew install qemu python openai/tools/tart
```

แล้วรัน `python3 anyvm.py` (Tart ใช้เฉพาะ VM macOS และต้องเป็น Mac ชิป M)

## เริ่มใช้

เบราว์เซอร์จะเปิดเอง ถ้าไม่เปิดให้ใช้ลิงก์ที่แสดงในหน้าต่างโปรแกรม ลิงก์มีรหัสเข้าใช้ อย่าส่งให้คนอื่น

1. วางไฟล์ ISO หรืออิมเมจใน `.anyvm/images` ในโฟลเดอร์ผู้ใช้ของคุณ
2. กด **สร้าง VM** เลือก OS และไฟล์ แล้วกด **เปิดเครื่อง** และ **เปิดหน้าจอ**
3. ติดตั้งเสร็จแล้วไม่ต้องเปลี่ยนอะไร VM จะบูตจากดิสก์เอง

กด Ctrl+C เพื่อปิดโปรแกรม โปรแกรมจะสั่งปิด VM ทุกตัวและรอไม่เกิน 60 วินาที แล้วจึงบังคับปิด ถ้าปิดหน้าต่างไปเลย VM จะได้รับคำสั่งปิดเครื่องเช่นกัน

## เข้าใช้จากที่อื่น

โปรแกรมรับการเชื่อมต่อจากในเครื่องเท่านั้น ให้ติดตั้ง [Tailscale](https://tailscale.com/download) ทั้งเครื่องนี้และมือถือหรือคอมอีกเครื่อง แล้วรัน

```bash
tailscale serve --bg 8006
```

เปิดที่อยู่ `https://...ts.net` ที่ได้ แล้วต่อท้ายด้วย `/?token=รหัส` ในครั้งแรก อย่าใช้ `tailscale funnel` หรือเปิดพอร์ตที่เราเตอร์ เพราะจะเปิดให้ทั้งอินเทอร์เน็ตเข้าถึง

## การบูตที่รองรับ

| วิธี | BIOS | UEFI | Secure Boot |
|---|---|---|---|
| ดิสก์ / ISO / USB | ได้ | ได้ | ได้ ถ้า OS มีลายเซ็น |
| PXE จากไฟล์ในเครื่อง | ได้ | ได้ (.efi) | ได้ ถ้าไฟล์มีลายเซ็น |
| PXE จาก URL http | ได้ | ไม่ได้ | ไม่ได้ |
| Linux kernel โดยตรง | ได้ | ได้ | ได้ ถ้ามีลายเซ็น |
| ดิสก์เก็ต | ได้ (โปรไฟล์รุ่นเก่า) | ไม่ได้ | ไม่ได้ |

VM macOS บูตจากดิสก์หรือ Recovery

## ข้อจำกัด

- **macOS** สร้างได้เฉพาะบน Mac ชิป M และ Apple ให้เปิดพร้อมกันได้ไม่เกิน 2 VM ครั้งแรกจะโหลดไฟล์ขนาดใหญ่จาก Apple
- **Windows 11** ต้องการ TPM และ Secure Boot ซึ่งโปรแกรมนี้มีครบเฉพาะเมื่อรันบน Linux หรือ WSL2
- **Windows บน ARM** ต้องโหลดไดรเวอร์เครือข่าย virtio-win เอง
- **RAM บน Windows** VM จะไม่คืน RAM ที่เลิกใช้จนกว่าจะปิดเครื่อง (บน Linux คืนให้เอง)
- **ARM บนเครื่อง Intel/AMD** หรือกลับกัน รันได้แต่ช้ามาก
- ยังไม่มีเสียงและการแชร์ไฟล์กับเครื่องจริง

## ทดสอบโค้ด

```bash
python3 -m unittest
```

`web/novnc` คือ [noVNC](https://github.com/novnc/noVNC) 1.7.0 สัญญาอนุญาต MPL-2.0 ไม่ได้แก้ไข

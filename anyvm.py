#!/usr/bin/env python3
"""AnyVM: สร้างและเปิด VM ทุก OS ผ่านเบราว์เซอร์ โดยใช้ QEMU (และ Tart สำหรับ macOS บน Mac ชิป M)"""
import argparse, base64, bz2, gzip, hashlib, hmac, http.server, json, os, platform, re, secrets, shutil
import signal, socket, struct, subprocess, sys, threading, time, urllib.parse, urllib.request, webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOME = Path(os.environ.get("ANYVM_HOME", Path.home() / ".anyvm"))
HOST_ARCH = {"amd64": "x86_64", "arm64": "aarch64"}.get(platform.machine().lower(), platform.machine().lower())
OSES = ("linux", "windows", "legacy", "macos")
FIRMWARE = ("bios", "uefi", "secure")
BOOT = ("disk", "cdrom", "usb", "floppy", "net", "recovery")
FILES = ("iso", "usb", "floppy", "kernel", "initrd")
# OS ที่โหลดให้เอง: ไฟล์ checksum ทางการ และชื่อไฟล์ในนั้น (มีหลายรุ่นจะเลือกรุ่นล่าสุด)
CATALOG = {
    "ubuntu": ("https://releases.ubuntu.com/26.04/SHA256SUMS", r"ubuntu-[\d.]+-desktop-amd64\.iso"),
    "lubuntu": ("https://cdimage.ubuntu.com/lubuntu/releases/26.04/release/SHA256SUMS", r"lubuntu-[\d.]+-desktop-amd64\.iso"),
    "netboot": ("https://github.com/netbootxyz/netboot.xyz/releases/latest/download/netboot.xyz-sha256-checksums.txt", r"netboot\.xyz\.iso"),
    "tinynas": ("https://github.com/Ezpayplus1/tinynas/releases/latest/download/SHA256SUMS", r"tinynas-[\d.]+\.img\.gz"),  # ดิสก์ที่ติดตั้งมาแล้ว
}
# edk2-i386-vars.fd จาก QEMU 11.1 (ที่เก็บค่า UEFI แบบว่าง) เพราะ QEMU 11.2 ขึ้นไปไม่มีไฟล์นี้มาให้
BLANK_VARS = ("QlpoOTFBWSZTWaqt0BIAAAL3/f3ExAgArUnlwViGQAHORgoXEeA4gEAIAUAAKAugAIQhTUepkeoAAwgGgxGnqNGQ8k8oyCSUjQAADQAAAAAAAhaoNZAoJYEQDOYzb5QC"
              "mwR1si2CueTuzyfJj9zeo9lSLxK+eOKBrhuhWhC+S5kKOtEiZ5eKk0oQmhnK5B9V+rdGSCIgACAQfbnzw59ZAgQB2YEgQB1ZJAIA/JIEAFVgAb+LuSKcKEhVVugJAA==")
running = {}  # name -> {"p": Popen, "kind": "run" | "create", "port", "password", "get"}
lock = threading.RLock()

if sys.platform == "win32":  # ตัวติดตั้ง QEMU บน Windows ไม่เพิ่ม PATH ให้
    os.environ["PATH"] += os.pathsep + r"C:\Program Files\qemu"


class UserError(Exception):
    pass


def need(program, hint):
    path = shutil.which(program)
    if not path:
        raise UserError(f"ไม่พบ {program} ในเครื่อง: {hint}")
    return path


QEMU_HINT = "ติดตั้ง QEMU ก่อน (ดูวิธีใน README.md)"
LOW_SPACE = 2  # GB ที่ว่างในคอม ถ้าน้อยกว่านี้จะเตือน


def networks():
    """ชื่อเครือข่ายที่ VM ต่อเข้าวง LAN เดียวกับคอมได้: bridge บน Linux, การ์ด TAP บน Windows"""
    if sys.platform == "linux":  # virbr/docker/br-<hex> เป็นวงภายในของโปรแกรมอื่น ไม่ใช่ LAN
        return sorted(p.parent.name for p in Path("/sys/class/net").glob("*/bridge")
                      if not re.match(r"virbr|docker|lxc|br-[0-9a-f]{12}$", p.parent.name))
    found = []
    if sys.platform == "win32":
        import winreg
        group = r"SYSTEM\CurrentControlSet\Control\{}\{{4D36E972-E325-11CE-BFC1-08002BE10318}}"

        def read(path, value):
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
                    return winreg.QueryValueEx(key, value)[0]
            except OSError:
                return ""
        for i in range(200):
            card = group.format("Class") + f"\\{i:04}"
            if "tap0901" in read(card, "ComponentId").lower():
                found.append(read(group.format("Network") + "\\" + read(card, "NetCfgInstanceId") + r"\Connection", "Name"))
    return sorted(filter(None, found))


def lan_ip():
    """IP ของคอมในวงที่ใช้อยู่ตอนนี้ ไม่ว่าจะเป็น Wi-Fi หรือสายแลน (ไม่ได้ส่งข้อมูลออกไป)"""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
        except OSError:
            return ""


def parse_ports(text):
    """"22 8080:80" -> [(10022, 22), (8080, 80)] เป็น (พอร์ตของคอม, พอร์ตใน VM)"""
    pairs = []
    for item in re.split(r"[\s,]+", text.strip()) if text.strip() else []:
        found = re.fullmatch(r"(?:(\d{1,5}):)?(\d{1,5})", item)
        if not found:
            raise UserError("พอร์ตต้องเป็นตัวเลข เช่น 22 หรือ 8080:80")
        inside = int(found[2])
        # พอร์ตต่ำกว่า 1024 ต้องใช้สิทธิ์ผู้ดูแล ส่วนเว็บใช้ 8080 เพราะเบราว์เซอร์บล็อกพอร์ต 10080
        outside = int(found[1] or (inside if inside >= 1024 else 8080 if inside == 80 else inside + 10000))
        if not (1 <= inside <= 65535 and 1024 <= outside <= 65535):
            raise UserError("พอร์ตของคอมต้องอยู่ระหว่าง 1024 ถึง 65535")
        pairs.append((outside, inside))
    if len({p[0] for p in pairs}) < len(pairs):
        raise UserError("ใช้พอร์ตของคอมซ้ำกัน")
    return pairs


def new_mac():
    return "52:54:00:" + ":".join(f"{b:02x}" for b in secrets.token_bytes(3))


def check_name(name):
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", name):
        raise UserError("ชื่อใช้ได้เฉพาะ a-z 0-9 และ - ยาวไม่เกิน 31 ตัว")


def validate(raw, had={}):
    """ตรวจค่าจากฟอร์ม แล้วคืนเฉพาะช่องที่รู้จัก had คือดิสก์ข้อมูลที่ VM มีอยู่แล้ว"""
    vm = {k: str(raw.get(k) or "").strip() for k in ("name", "os", "arch", "firmware", "boot", "source", "netboot", "append", "get", "net", "ports", *FILES)}
    check_name(vm["name"])
    for key, allowed in (("os", OSES), ("arch", ("x86_64", "aarch64")), ("firmware", FIRMWARE), ("boot", BOOT)):
        if vm[key] not in allowed:
            raise UserError(f"ค่า {key} ไม่ถูกต้อง")
    if vm["net"] and vm["net"] not in networks():
        raise UserError(f"ไม่พบเครือข่าย {vm['net']} ในเครื่องนี้")
    if vm["net"] and vm["netboot"]:
        raise UserError("ไฟล์บูตเครือข่ายใช้กับเน็ตแบบวงเดียวกับคอมไม่ได้ VM จะใช้เซิร์ฟเวอร์ PXE ในวง LAN แทน")
    vm["ports"] = " ".join(f"{a}:{b}" for a, b in parse_ports(vm["ports"]))
    if vm["get"] and vm["get"] not in CATALOG:
        raise UserError("ไม่รู้จัก OS ที่ให้โหลด")
    for key, low, high in (("cpus", 1, 256), ("ram", 16, 1 << 20), ("disk", 1, 1 << 16)):
        try:
            vm[key] = int(raw.get(key))
        except (TypeError, ValueError):
            raise UserError(f"ค่า {key} ต้องเป็นตัวเลข")
        if not low <= vm[key] <= high:
            raise UserError(f"ค่า {key} ต้องอยู่ระหว่าง {low} ถึง {high}")
    vm["data"] = {}  # ชื่อไฟล์ของดิสก์ข้อมูล -> ขนาดเป็น GB
    rows = raw.get("data")
    for row in rows if isinstance(rows, list) else [{"name": k, "size": v} for k, v in had.items()]:
        try:
            disk, size = str(row.get("name") or ""), int(row["size"])
        except (AttributeError, KeyError, TypeError, ValueError):
            raise UserError("ขนาดดิสก์ข้อมูลต้องเป็นตัวเลข")
        if not 1 <= size <= 1 << 16:
            raise UserError(f"ขนาดดิสก์ข้อมูลต้องอยู่ระหว่าง 1 ถึง {1 << 16} GB")
        if disk and (disk not in had or disk in vm["data"]):
            raise UserError("ไม่พบดิสก์นี้ใน VM ปิดหน้าต่างแล้วลองใหม่")
        n = 1
        while not disk:  # ไม่ใช้ชื่อของดิสก์ที่มีหรือกำลังลบ ไม่งั้นดิสก์ใหม่จะได้ข้อมูลเก่า
            name = f"data{n if n > 1 else ''}"
            if name not in had and name not in vm["data"] and not (HOME / vm["name"] / f"{name}.qcow2").exists():
                disk = name
            n += 1
        vm["data"][disk] = size
    limit = {"windows": 4, "legacy": 2}.get(vm["os"], 8)  # ช่อง SATA/IDE ที่เหลือ
    if len(vm["data"]) > limit:
        raise UserError(f"VM นี้มีดิสก์ข้อมูลได้ไม่เกิน {limit} ลูก")
    for key in ("source", *FILES):
        if vm[key]:
            path = Path(vm[key]).expanduser()
            if not path.is_absolute():
                path = HOME / "images" / path
            if not path.exists():
                raise UserError(f"ไม่พบไฟล์ {path}")
            vm[key] = str(path)
    if vm["netboot"] and not vm["netboot"].startswith(("http://", "https://")):
        path = Path(vm["netboot"]).expanduser()
        path = path if path.is_absolute() else HOME / "images" / path
        if not path.is_file():
            raise UserError(f"ไม่พบไฟล์ {path}")
        vm["netboot"] = str(path)

    if vm["os"] == "macos":
        if sys.platform != "darwin" or HOST_ARCH != "aarch64":
            raise UserError("VM macOS สร้างได้เฉพาะบน Mac ชิป Apple (M1 ขึ้นไป) เพราะ Apple อนุญาตให้รัน macOS บนเครื่อง Apple เท่านั้น")
        if vm["boot"] not in ("disk", "recovery"):
            raise UserError("VM macOS บูตได้จากดิสก์หรือโหมด Recovery")
        if vm["source"]:
            raise UserError("VM macOS ติดตั้งจาก IPSW จึงนำเข้าดิสก์อิมเมจไม่ได้")
        return vm
    if vm["boot"] == "recovery":
        raise UserError("โหมด Recovery มีเฉพาะ macOS")
    if vm["arch"] == "aarch64" and (vm["firmware"] != "uefi" or vm["os"] == "legacy"):
        raise UserError("ARM64 รองรับเฉพาะ UEFI และใช้กับ OS รุ่นเก่าไม่ได้")
    if vm["os"] == "legacy" and vm["firmware"] == "secure":
        raise UserError("OS รุ่นเก่าใช้ Secure Boot ไม่ได้")
    if vm["firmware"] != "bios" and vm["netboot"].startswith("http"):
        raise UserError("PXE แบบ URL ใช้ได้กับ BIOS เท่านั้น สำหรับ UEFI ให้ใส่ไฟล์ .efi ในเครื่อง")
    if vm["floppy"] and vm["os"] != "legacy":
        raise UserError("แผ่นดิสก์เก็ตใช้ได้กับโปรไฟล์ OS รุ่นเก่าเท่านั้น")
    for boot, key in (("cdrom", "iso"), ("usb", "usb"), ("floppy", "floppy")):
        if vm["boot"] == boot and not vm[key]:
            raise UserError(f"เลือกบูตจาก {boot} แต่ยังไม่ได้ใส่ไฟล์")
    return vm


def disk_gb(path, default):
    """ขนาดจริงจากหัวไฟล์ qcow2 เพราะดิสก์ที่นำเข้ามาอาจไม่ตรงกับที่กรอกไว้"""
    try:
        with open(path, "rb") as f:
            return -(-int.from_bytes(f.read(32)[24:], "big") >> 30)
    except OSError:
        return default


def read(path):
    vm = json.loads(path.read_text("utf-8"))
    vm["ports"] = re.sub(r"\b10080:80\b", "8080:80", vm.get("ports", ""))  # รุ่นก่อนตั้งพอร์ตที่เบราว์เซอร์บล็อกไว้
    data = vm.get("data") or {}
    if not isinstance(data, dict):  # รุ่นก่อนเก็บเป็นตัวเลขหรือรายการขนาด
        data = {f"data{n if n > 1 else ''}": size for n, size in enumerate(data if isinstance(data, list) else [data], 1)}
    vm["data"] = {name: disk_gb(path.with_name(name + ".qcow2"), size) for name, size in data.items()}
    vm["disk"] = disk_gb(path.with_name("disk.qcow2"), vm["disk"])
    return vm


def load(name):
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", name) or not (HOME / name / "vm.json").is_file():
        raise UserError("ไม่พบ VM นี้")
    return read(HOME / name / "vm.json")


def save(vm):
    path = HOME / vm["name"] / "vm.json"
    path.with_suffix(".tmp").write_text(json.dumps(vm, ensure_ascii=False, indent=1), "utf-8")
    path.with_suffix(".tmp").replace(path)


def find_firmware(vm, share):
    """หาไฟล์ UEFI (code, vars) จากตำแหน่งที่แต่ละระบบติดตั้งไว้"""
    ovmf, fedora, arch = Path("/usr/share/OVMF"), Path("/usr/share/edk2/ovmf"), Path("/usr/share/edk2/x64")
    if vm["arch"] == "aarch64":
        pairs = [(Path("/usr/share/AAVMF/AAVMF_CODE.fd"), Path("/usr/share/AAVMF/AAVMF_VARS.fd")),
                 (share / "edk2-aarch64-code.fd", share / "edk2-arm-vars.fd"),
                 (share / "edk2-aarch64-code.fd", share / "edk2-aarch64-vars.fd")]
    elif vm["firmware"] == "secure":  # ต้องเป็น vars ที่ลงกุญแจ Microsoft ไว้แล้ว ไม่งั้น Secure Boot ไม่ทำงานจริง
        pairs = [(ovmf / "OVMF_CODE_4M.ms.fd", ovmf / "OVMF_VARS_4M.ms.fd"),
                 (fedora / "OVMF_CODE.secboot.fd", fedora / "OVMF_VARS.secboot.fd")]
    else:
        pairs = [(ovmf / "OVMF_CODE_4M.fd", ovmf / "OVMF_VARS_4M.fd"),
                 (ovmf / "OVMF_CODE.fd", ovmf / "OVMF_VARS.fd"),
                 (fedora / "OVMF_CODE.fd", fedora / "OVMF_VARS.fd"),
                 (arch / "OVMF_CODE.4m.fd", arch / "OVMF_VARS.4m.fd"),
                 (share / "edk2-x86_64-code.fd", share / "edk2-i386-vars.fd")]
    for code, blank_vars in pairs:
        if code.is_file() and blank_vars.is_file():
            return code, blank_vars
    code = share / "edk2-x86_64-code.fd"
    if vm["arch"] == "x86_64" and vm["firmware"] == "uefi" and code.is_file():  # QEMU 11.2 ขึ้นไปบน Windows และ Mac
        return code, None
    if vm["firmware"] == "secure":
        raise UserError("ไม่พบเฟิร์มแวร์ UEFI แบบ Secure Boot (มีบน Linux ที่ติดตั้งแพ็กเกจ ovmf)")
    raise UserError("ไม่พบเฟิร์มแวร์ UEFI " + ("ติดตั้ง QEMU ใหม่จาก qemu.org" if sys.platform == "win32" else "ติดตั้งแพ็กเกจ ovmf หรือ edk2-ovmf (ARM: qemu-efi-aarch64)") + " แล้วลองใหม่")


def qemu_share(exe):
    """โฟลเดอร์ข้อมูลของ QEMU ถ้าไม่อยู่ที่ปกติ (เช่น Scoop, MSYS2) ให้ถาม QEMU เอง"""
    share = Path(exe).parent / "share" if sys.platform == "win32" else Path(exe).resolve().parent.parent / "share/qemu"
    if share.is_dir():
        return share
    listed = subprocess.run([exe, "-L", "help"], capture_output=True, text=True).stdout.splitlines()
    return next((Path(p) for p in listed if (Path(p) / "bios-256k.bin").is_file()), share)


def qemu_args(vm, port, tpm=False):
    d, x86, os_ = HOME / vm["name"], vm["arch"] == "x86_64", vm["os"]
    exe = need("qemu-system-" + vm["arch"], QEMU_HINT)
    q = lambda path: str(path).replace(",", ",,")  # QEMU ใช้ , คั่นตัวเลือก
    kvm = sys.platform == "linux" and HOST_ARCH == vm["arch"] and os.access("/dev/kvm", os.R_OK | os.W_OK)

    machine = ("pc" if os_ == "legacy" else "q35") if x86 else "virt"
    cpu = "max"
    if vm["firmware"] == "secure":
        machine += ",smm=on"
    accel = []
    if HOST_ARCH == vm["arch"]:
        if sys.platform == "linux":
            accel = ["-accel", "kvm"]
        elif sys.platform == "darwin":
            accel = ["-accel", "hvf"]
        elif sys.platform == "win32":
            accel = ["-accel", "whpx"]
    if kvm and os_ == "windows" and x86:  # ลด CPU ตอน Windows อยู่เฉย
        cpu += ",hv-relaxed,hv-vapic,hv-spinlocks=0x1fff,hv-time,hv-vpindex,hv-synic,hv-stimer"
    args = [exe, "-name", vm["name"], "-nodefaults", "-no-user-config", "-machine", machine, *accel, "-accel", "tcg",
            "-cpu", cpu, "-smp", f"cores={vm['cpus']}", "-m", str(vm["ram"]), "-monitor", "stdio",
            "-object", f"secret,id=vnc,file={q(d / 'vnc.txt')}",
            "-vnc", f"127.0.0.1:{port - 5900},password-secret=vnc"]
    if os_ != "linux":
        args += ["-rtc", "base=localtime"]

    if vm["firmware"] != "bios":
        code, blank_vars = find_firmware(vm, qemu_share(exe))
        nvram = d / f"vars-{vm['firmware']}.fd"
        if not nvram.exists():
            if blank_vars:
                shutil.copyfile(blank_vars, nvram)
            else:
                nvram.write_bytes(bz2.decompress(base64.b64decode(BLANK_VARS)))
        args += ["-drive", f"if=pflash,format=raw,readonly=on,file={q(code)}", "-drive", f"if=pflash,format=raw,file={q(nvram)}"]
        if vm["firmware"] == "secure":
            args += ["-global", "driver=cfi.pflash01,property=secure,value=on"]
    if tpm:
        args += ["-chardev", f"socket,id=tpm,path={q(d / 'tpm.sock')}", "-tpmdev", "emulator,id=tpm0,chardev=tpm",
                 "-device", "tpm-crb,tpmdev=tpm0" if x86 else "tpm-tis-device,tpmdev=tpm0"]

    # USB, จอ, เมาส์
    args += ["-device", "piix3-usb-uhci" if os_ == "legacy" else "qemu-xhci", "-device", "usb-tablet"]
    if not x86:
        args += ["-device", "usb-kbd"]
    vga = "VGA" if x86 and os_ != "linux" else "virtio-vga" if x86 else "ramfb" if os_ == "windows" else "virtio-gpu-pci"
    args += ["-device", vga]
    if os_ == "linux":
        args += ["-device", "virtio-rng-pci"]
        if sys.platform != "win32":  # คืน RAM ที่ guest ไม่ใช้ให้เครื่องจริง (QEMU บน Windows ทำไม่ได้และจะเขียน error ไม่หยุด)
            args += ["-device", "virtio-balloon-pci,free-page-reporting=on"]

    # ถ้าผู้ใช้ติดตั้ง OS ลงดิสก์ข้อมูล ดิสก์ระบบจะว่าง (ไม่ถึง 1 MB) ให้บูตดิสก์ข้อมูลที่มีของก่อน เพราะ BIOS ลองแค่ดิสก์ลูกแรก
    used = [k for k in ("disk", *vm["data"]) if (d / f"{k}.qcow2").exists() and (d / f"{k}.qcow2").stat().st_size >= 1 << 20]
    first = "disk" if "disk" in used or not used else used[0]
    order = [first] + [b for b in ("disk", "cdrom", "usb", "floppy", *vm["data"], "net") if b != first]
    if vm["boot"] != "disk":
        order.remove(vm["boot"])
        order.insert(0, vm["boot"])
    index = {b: i for i, b in enumerate(order, 1)}  # 0 สงวนไว้ให้ -kernel

    disk = "virtio-blk-pci" if os_ == "linux" else "ide-hd,bus=ide.0" if x86 else "nvme,serial=anyvm"
    args += ["-drive", f"if=none,id=disk,format=qcow2,discard=unmap,detect-zeroes=unmap,file={q(d / 'disk.qcow2')}",
             "-device", f"{disk},drive=disk,bootindex={index['disk']}"]
    for n, name in enumerate(vm["data"]):
        extra = "virtio-blk-pci" if os_ == "linux" else (f"ide-hd,bus=ide.{n},unit=1" if os_ == "legacy" else f"ide-hd,bus=ide.{n + 2}") if x86 else "nvme"
        args += ["-drive", f"if=none,id={name},format=qcow2,discard=unmap,detect-zeroes=unmap,file={q(d / (name + '.qcow2'))}",
                 "-device", f"{extra},drive={name},serial={name},bootindex={index[name]}"]
    if vm["iso"]:
        args += ["-drive", f"if=none,id=cd,media=cdrom,readonly=on,format=raw,file={q(vm['iso'])}",
                 "-device", f"{'ide-cd,bus=ide.1' if x86 else 'usb-storage'},drive=cd,bootindex={index['cdrom']}"]
    if vm["usb"]:  # snapshot=on: ไม่เขียนทับแฟลชไดรฟ์หรืออิมเมจต้นฉบับ
        args += ["-drive", f"if=none,id=usb,format=raw,snapshot=on,file={q(vm['usb'])}",
                 "-device", f"usb-storage,drive=usb,removable=on,bootindex={index['usb']}"]
    if vm["floppy"]:
        args += ["-drive", f"if=none,id=fd,format=raw,snapshot=on,file={q(vm['floppy'])}",
                 "-device", "floppy,drive=fd", "-global", f"isa-fdc.bootindexA={index['floppy']}"]

    net = "user,id=net"
    if vm.get("net"):
        net = f"tap,id=net,ifname={q(vm['net'])}" if sys.platform == "win32" else f"bridge,id=net,br={q(vm['net'])}"
    elif vm["netboot"].startswith("http"):
        net += f",bootfile={q(vm['netboot'])}"
    elif vm["netboot"]:
        net += f",tftp={q(Path(vm['netboot']).parent)},bootfile={q(Path(vm['netboot']).name)}"
    if not vm.get("net"):
        net += "".join(f",hostfwd=tcp::{a}-:{b}" for a, b in parse_ports(vm.get("ports", "")))
    nic = "rtl8139" if os_ == "legacy" else "e1000e" if os_ == "windows" and x86 else "virtio-net-pci"
    args += ["-netdev", net, "-device", f"{nic},netdev=net,bootindex={index['net']}" + (f",mac={vm['mac']}" if vm.get("mac") else "")]

    if vm["kernel"]:
        args += ["-kernel", vm["kernel"]]
        args += ["-initrd", vm["initrd"]] if vm["initrd"] else []
        args += ["-append", vm["append"]] if vm["append"] else []
    return args


def spawn(argv, log, mode="w"):
    # แยกจากหน้าต่างโปรแกรม เพื่อไม่ให้ Ctrl+C หรือการปิดหน้าต่างฆ่า VM ทันที
    group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {"start_new_session": True}
    with open(log, mode, encoding="utf-8") as out:
        return subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=out, stderr=subprocess.STDOUT, **group)


def alive(name):
    entry = running.get(name)
    return entry if entry and entry["p"].poll() is None else None


def new_dir(name):
    check_name(name)
    if name == "images" or (HOME / name).exists():
        raise UserError("มีชื่อนี้อยู่แล้ว")
    return HOME / name


def create(raw):
    vm = validate(raw)
    vm["mac"] = new_mac()  # ถ้าซ้ำกันในวง LAN เดียวกันจะแย่ง IP กัน
    d = new_dir(vm["name"])
    if vm["os"] == "macos":
        argv = [need("tart", "ติดตั้งด้วย brew install openai/tools/tart"), "create", "anyvm-" + vm["name"],
                "--from-ipsw", vm["iso"] or "latest", "--disk-size", str(vm["disk"])]
    else:
        img, tmp = need("qemu-img", QEMU_HINT), str(d / "disk.tmp")
        argv = [img, "convert", "-O", "qcow2", vm["source"], tmp] if vm["source"] else [img, "create", "-f", "qcow2", tmp, f"{vm['disk']}G"]
    d.mkdir(parents=True)
    save(vm)
    p = spawn(argv, d / "log.txt")
    running[vm["name"]] = {"p": p, "kind": "create"}

    def done():  # ดิสก์ที่แปลงไม่เสร็จจะไม่ถูกนำไปใช้
        if (d / "disk.tmp").exists():
            (d / "disk.tmp").replace(d / "disk.qcow2")
        if raw.get("start"):
            start(vm["name"])
    after(p, d, done)


def after(p, d, done):
    """เรียก done() เมื่องานเบื้องหลังสำเร็จ ข้อผิดพลาดไปอยู่ในบันทึกของ VM"""
    def wait():
        if p.wait() == 0:
            with lock:
                try:
                    done()
                except (UserError, OSError) as e:
                    running[d.name]["failed"] = True
                    with open(d / "log.txt", "a", encoding="utf-8") as log:
                        log.write(f"\n{e}\n")
        else:
            shutil.rmtree(d / "export", ignore_errors=True)  # ไฟล์ส่งออกที่ยังไม่เสร็จ
    threading.Thread(target=wait, daemon=True).start()


def download_path(vm):
    """ISO ใช้ร่วมกันทุก VM ส่วนดิสก์สำเร็จรูปใช้ครั้งเดียว จึงอยู่กับ VM ไม่ปนกับไฟล์ของผู้ใช้ใน images"""
    return HOME / vm["name"] / "download.img" if CATALOG[vm["get"]][1].endswith("gz") else HOME / "images" / (vm["get"] + ".iso")


def fetch(key, dest):
    """โหลด ISO ทางการ ต่อจากเดิมได้ถ้าเน็ตหลุด และตรวจ checksum ก่อนใช้"""
    sums, pattern = CATALOG[key]
    with urllib.request.urlopen(sums, timeout=60) as r:
        found = re.findall(rf"^([0-9a-f]{{64}}) [ *]({pattern})$", r.read().decode(), re.M)
    if not found:
        sys.exit("ไม่พบไฟล์ให้โหลดบนเว็บทางการ")
    digest, name = max(found, key=lambda f: [int(n) for n in re.findall(r"\d+", f[1])])
    part, tries, shown = Path(dest + ".part"), 0, -1
    say("กำลังโหลด", name)
    while True:
        have = part.stat().st_size if part.exists() else 0
        request = urllib.request.Request(sums.rsplit("/", 1)[0] + "/" + name, headers={"Range": f"bytes={have}-"})
        try:
            with urllib.request.urlopen(request, timeout=60) as r:
                if r.status != 206:
                    have = 0
                total = have + int(r.headers["Content-Length"])
                if shutil.disk_usage(part.parent).free < total - have:
                    sys.exit(f"พื้นที่ว่างไม่พอ ต้องการอีก {(total - have) / 1e9:.1f} GB")
                with open(part, "ab" if have else "wb") as out:
                    while data := r.read(1 << 20):
                        out.write(data)
                        have += len(data)
                        tries = 0
                        if have * 100 // total != shown:
                            shown = have * 100 // total
                            say(f"{shown}%")
            if have >= total:
                break
        except urllib.error.HTTPError as e:
            if e.code == 416:  # โหลดครบแล้วตั้งแต่รอบก่อน
                break
            say(e)
        except OSError as e:
            say(e)
        tries += 1
        if tries > 5:
            sys.exit("โหลดไม่สำเร็จ ตรวจอินเทอร์เน็ตแล้วกดเปิดเครื่องเพื่อโหลดต่อ")
        time.sleep(2 * tries)
    say("กำลังตรวจความถูกต้องของไฟล์")
    actual = hashlib.sha256()
    with open(part, "rb") as f:
        while data := f.read(1 << 20):
            actual.update(data)
    if actual.hexdigest() != digest:
        part.unlink()
        sys.exit("ไฟล์ที่โหลดเสียหาย กดเปิดเครื่องเพื่อโหลดใหม่")
    if name.endswith(".gz"):
        raw = Path(dest + ".raw.part")
        with gzip.open(part) as src, open(raw, "wb") as out:
            shutil.copyfileobj(src, out)
        raw.replace(dest)
        part.unlink()
    else:
        part.replace(dest)


def qemu_img(*args):
    done = subprocess.run([need("qemu-img", QEMU_HINT), *map(str, args)], capture_output=True, text=True)
    if done.returncode:
        raise UserError(done.stderr.strip() or "จัดการไฟล์ดิสก์ไม่สำเร็จ")
    return done.stdout


def check_unused(paths):
    """ถ้า AnyVM รอบก่อนถูกบังคับปิด QEMU อาจยังรันอยู่โดยที่ running ไม่รู้ ห้ามลบ ขยาย หรือเปิดไฟล์ที่มันใช้ซ้ำ"""
    img = shutil.which("qemu-img")
    for path in paths:
        try:
            os.replace(path, path)  # Windows ไม่ยอมให้เปลี่ยนชื่อไฟล์ที่ QEMU ใช้อยู่ (แต่ยอมให้เปิดเขียน)
            busy = img and "Failed to get" in subprocess.run([img, "info", str(path)], capture_output=True, text=True).stderr  # Linux: QEMU ล็อกไฟล์ไว้
        except FileNotFoundError:
            continue
        except OSError:
            busy = True
        if busy:
            raise UserError("VM นี้ยังทำงานอยู่จากรอบก่อนที่โปรแกรมถูกปิดไป ให้ปิดระบบใน VM หรือรีสตาร์ทคอมก่อน แล้วลองใหม่")


def edit(name, raw):
    old = load(name)
    if alive(name):
        raise UserError("ปิด VM ก่อนแก้ไข")
    vm = validate({**raw, **{k: old[k] for k in ("name", "os", "arch")}, "disk": old["disk"] if old["os"] == "macos" else raw.get("disk") or old["disk"],
                   "source": "", "get": "" if raw.get("iso") else old.get("get", "")}, old["data"])
    vm["mac"] = old.get("mac") or new_mac()
    gone, asked = old["data"].keys() - vm["data"].keys(), raw.get("remove")
    if gone != set(asked if isinstance(asked, list) else []):  # หน้าที่เปิดค้างไว้ไม่รู้จักดิสก์ที่เพิ่มทีหลัง
        raise UserError("ดิสก์ของ VM นี้เปลี่ยนไปแล้วจากหน้าต่างอื่น ปิดหน้าต่างนี้แล้วเปิดตั้งค่าใหม่")
    now, want = {"disk": old["disk"], **old["data"]}, {"disk": vm["disk"], **vm["data"]}
    resized = [(HOME / name / f"{k}.qcow2", want[k], now[k]) for k in now if k in want and want[k] != now[k]]
    if any(size < before for _, size, before in resized):
        raise UserError("ลดขนาดดิสก์ไม่ได้ เพราะไฟล์ข้างในจะเสีย ให้เพิ่มดิสก์ใหม่ที่เล็กกว่า ย้ายไฟล์ แล้วค่อยลบลูกเดิม")
    for shot in snapshots(name).values():
        if gone & shot["vm"]["data"].keys():
            raise UserError(f"สแนปช็อต {shot['title']} ใช้ดิสก์นี้อยู่ ลบสแนปช็อตก่อน")
    check_unused([HOME / name / f"{k}.qcow2" for k in gone] + [path for path, _, _ in resized])
    for path, size, _ in resized:
        if path.exists():
            qemu_img("resize", "-f", "qcow2", path, f"{size}G")
    save(vm)
    for k in gone:
        (HOME / name / f"{k}.qcow2").unlink(missing_ok=True)


def make_data_disks(vm, d):
    for disk, size in vm["data"].items():
        path = d / f"{disk}.qcow2"
        if path.exists():
            continue
        qemu_img("create", "-f", "qcow2", d / "data.tmp", f"{size}G")
        (d / "data.tmp").replace(path)


def idle(name):
    """(VM, โฟลเดอร์, ชื่อดิสก์ทุกลูก) ของ VM ที่ปิดอยู่และดิสก์พร้อมให้คัดลอกหรือทำสแนปช็อต"""
    vm, d = load(name), HOME / name
    if vm["os"] == "macos":
        raise UserError("VM macOS ยังใช้ฟังก์ชันนี้ไม่ได้")
    if alive(name):
        raise UserError("ปิด VM ก่อน")
    if vm.get("get") or not (d / "disk.qcow2").exists():
        raise UserError("ดิสก์ยังไม่พร้อม เปิดเครื่องให้สำเร็จหนึ่งครั้งก่อน")
    check_unused(d.glob("*.qcow2"))
    make_data_disks(vm, d)
    return vm, d, [*vm["data"], "disk"]


def copy_state(src, dst):
    """ค่า UEFI และ TPM ต้องไปคู่กับดิสก์ ไม่งั้นอาจบูตไม่ขึ้นหรือ BitLocker ถามรหัสกู้คืน"""
    for old in dst.glob("vars-*.fd"):
        old.unlink()
    shutil.rmtree(dst / "tpm", ignore_errors=True)
    for file in src.glob("vars-*.fd"):
        shutil.copyfile(file, dst / file.name)
    if (src / "tpm").is_dir():
        shutil.copytree(src / "tpm", dst / "tpm")


def snapshots(name):
    found = {p.parent.name: json.loads(p.read_text("utf-8")) for p in (HOME / name / "snapshots").glob("*/snapshot.json")}
    return dict(sorted(found.items(), key=lambda s: s[1]["time"]))


def drop_snapshot(d, tag):
    for path in d.glob("*.qcow2"):
        if tag in qemu_img("snapshot", "-l", path):
            qemu_img("snapshot", "-d", tag, path)
    shutil.rmtree(d / "snapshots" / tag)


def snapshot(name, title):
    vm, d, disks = idle(name)
    title = str(title or "").strip()[:60]
    if not title:
        raise UserError("ตั้งชื่อสแนปช็อตก่อน")
    tag = "s" + secrets.token_hex(6)
    saved = d / "snapshots" / tag
    saved.mkdir(parents=True)
    try:
        copy_state(d, saved)
        for k in disks:
            qemu_img("snapshot", "-c", tag, d / f"{k}.qcow2")
        # เขียนท้ายสุด สแนปช็อตที่ทำไม่ครบทุกดิสก์จะได้ไม่ขึ้นในรายการ
        (saved / "snapshot.json").write_text(json.dumps({"title": title, "time": time.time(), "vm": vm}, ensure_ascii=False), "utf-8")
    except (UserError, OSError):
        drop_snapshot(d, tag)
        raise


def find_snapshot(name, tag):
    vm, d, disks = idle(name)
    shot = snapshots(name).get(tag)
    if not shot:
        raise UserError("ไม่พบสแนปช็อตนี้")
    return d, disks, shot


def revert(name, tag):
    d, disks, shot = find_snapshot(name, tag)
    newer = set(disks) - {"disk", *shot["vm"]["data"]}
    if newer:  # ไม่ลบดิสก์ที่เพิ่มทีหลังให้เอง เพราะข้างในอาจมีไฟล์
        raise UserError(f"ดิสก์ {', '.join(sorted(newer))} เพิ่มหลังสแนปช็อตนี้ ลบดิสก์นั้นในตั้งค่าก่อน")
    for k in disks:  # ตรวจให้ครบก่อน จะได้ไม่ย้อนแค่บางดิสก์
        if tag not in qemu_img("snapshot", "-l", d / f"{k}.qcow2"):
            raise UserError(f"ดิสก์ {k} ไม่มีสแนปช็อตนี้ จึงย้อนกลับไม่ได้")
    for k in disks:
        qemu_img("snapshot", "-a", tag, d / f"{k}.qcow2")
    copy_state(d / "snapshots" / tag, d)
    save(shot["vm"])


def copy_disks(src, d, jobs, done):
    """คัดลอกดิสก์ทีละลูกเบื้องหลัง แล้วเรียก done() ระหว่างนั้น VM ต้นทางต้องปิดอยู่ ความคืบหน้าอยู่ที่ VM ในโฟลเดอร์ d"""
    if alive(src):
        raise UserError("VM ต้นทางถูกเปิดระหว่างคัดลอก")
    p = spawn([need("qemu-img", QEMU_HINT), "convert", "-f", "qcow2", *map(str, jobs[0])], d / "log.txt")
    running[src] = {"p": p, "kind": "create", "source": src != d.name}
    running[d.name] = running[src] if src == d.name else {"p": p, "kind": "create"}
    after(p, d, lambda: copy_disks(src, d, jobs[1:], done) if jobs[1:] else done())


def check_space(d, disks):
    size = sum((d / f"{k}.qcow2").stat().st_size for k in disks)
    if shutil.disk_usage(HOME).free < size:
        raise UserError(f"พื้นที่ในคอมไม่พอ ต้องการประมาณ {size / 1e9:.1f} GB")


def clone(name, to):
    vm, d, disks = idle(name)
    new = new_dir(str(to or "").strip())
    check_space(d, disks)
    taken, ports = {a for p in HOME.glob("*/vm.json") for a, _ in parse_ports(read(p)["ports"])}, []
    for outside, inside in parse_ports(vm["ports"]):
        while outside in taken:
            outside += 1
        taken.add(outside)
        ports.append(f"{outside}:{inside}")
    new.mkdir()
    save({**vm, "name": new.name, "mac": new_mac(), "ports": " ".join(ports)})
    copy_state(d, new)

    def done():  # disk ท้ายสุด เพราะ start() ถือว่ามีไฟล์นี้แล้วคือครบ
        for k in disks:
            (new / f"{k}.tmp").replace(new / f"{k}.qcow2")
    copy_disks(name, new, [("-O", "qcow2", d / f"{k}.qcow2", new / f"{k}.tmp") for k in disks], done)


def export(name):
    vm, d, disks = idle(name)
    check_space(d, disks)
    out, stamp = d / "export", time.strftime("%Y%m%d-%H%M%S")
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir()

    def done():
        files = [f.replace(HOME / "images" / f.name) for f in sorted(out.iterdir())]
        out.rmdir()
        running[name]["note"] = "ส่งออกแล้ว: " + ", ".join(map(str, files))
    copy_disks(name, d, [("-O", "vmdk", d / f"{k}.qcow2", out / f"{name}-{stamp}-{k}.vmdk") for k in disks], done)


def free_port():
    taken = {e.get("port") for e in running.values()}  # QEMU ที่เพิ่งเปิดอาจยังไม่ทันจับพอร์ต
    for port in range(5900, 6900):
        if port in taken:
            continue
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                pass
    raise UserError("ไม่มีพอร์ตว่างสำหรับหน้าจอ")


def start(name):
    vm, d = load(name), HOME / name
    if alive(name):
        raise UserError("VM นี้กำลังทำงานอยู่")
    if vm.get("get"):
        got = download_path(vm)
        if not got.exists():
            if any(e.get("get") == got and alive(n) for n, e in running.items()):
                raise UserError("VM อีกตัวกำลังโหลดไฟล์นี้อยู่ รอให้เสร็จแล้วกดเปิดเครื่อง")
            p = spawn([sys.executable, str(HERE / "anyvm.py"), "--fetch", vm["get"], str(got)], d / "log.txt")
            running[name] = {"p": p, "kind": "create", "get": got}
            return after(p, d, lambda: start(name))
        if got.suffix == ".img":  # นำเข้าแทนดิสก์เปล่า ครั้งเดียว
            qemu_img("convert", "-f", "raw", "-O", "qcow2", got, d / "disk.tmp")
            (d / "disk.tmp").replace(d / "disk.qcow2")
            vm["get"] = ""
            save(vm)
            got.unlink()
        else:
            vm["iso"], vm["get"] = str(got), ""
            save(vm)
    if vm["iso"] and not Path(vm["iso"]).exists():
        vm["iso"] = ""  # ลบ ISO ทิ้งหลังติดตั้งแล้วก็ยังเปิด VM ได้
    if vm["os"] == "macos":
        tart, target = need("tart", "ติดตั้งด้วย brew install openai/tools/tart"), "anyvm-" + name
        done = subprocess.run([tart, "set", target, "--cpu", str(vm["cpus"]), "--memory", str(vm["ram"])], capture_output=True, text=True)
        if done.returncode:
            raise UserError(done.stderr.strip() or "ตั้งค่า VM macOS ไม่สำเร็จ")
        argv = [tart, "run", target, "--no-graphics", "--vnc-experimental"] + (["--recovery"] if vm["boot"] == "recovery" else [])
        running[name] = {"p": spawn(argv, d / "log.txt"), "kind": "run"}
        return
    if not (d / "disk.qcow2").exists():
        raise UserError("ดิสก์ยังสร้างไม่เสร็จหรือสร้างไม่สำเร็จ ดูบันทึกของ VM")
    check_unused(d.glob("*.qcow2"))
    make_data_disks(vm, d)
    for outside, _ in [] if vm.get("net") else parse_ports(vm.get("ports", "")):
        with socket.socket() as s:
            if sys.platform != "win32":  # ไม่นับการเชื่อมต่อเก่าที่เพิ่งปิด ไม่งั้นปิดแล้วเปิด VM ทันทีไม่ได้ (บน Windows ตัวเลือกนี้มีความหมายอื่น)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("", outside))
            except OSError:
                raise UserError(f"พอร์ต {outside} ของคอมมีโปรแกรมหรือ VM อื่นใช้อยู่ เปลี่ยนในตั้งค่า เช่น {outside + 1}:พอร์ตใน VM")
    port, password = free_port(), secrets.token_hex(4)
    swtpm = shutil.which("swtpm") if vm["os"] == "windows" and vm["firmware"] != "bios" else None
    argv = qemu_args(vm, port, bool(swtpm))
    (d / "vnc.txt").write_text(password)
    if swtpm:  # Windows 11 ต้องการ TPM 2.0
        (d / "tpm").mkdir(exist_ok=True)
        (d / "tpm.sock").unlink(missing_ok=True)
        tpm = spawn([swtpm, "socket", "--tpm2", "--tpmstate", f"dir={d / 'tpm'}", "--ctrl", f"type=unixio,path={d / 'tpm.sock'}", "--terminate"], d / "tpm.log")
        for _ in range(50):
            if (d / "tpm.sock").exists() or tpm.poll() is not None:
                break
            time.sleep(0.1)
    p = spawn(argv, d / "log.txt")
    running[name] = {"p": p, "kind": "run", "port": port, "password": password}
    if vm["os"] == "windows" and vm["iso"] and (d / "disk.qcow2").stat().st_size < 1 << 20:
        threading.Thread(target=press_any_key, args=(p,), daemon=True).start()


def tell(p, command):
    """สั่ง QEMU บน Windows ตัวอักษรที่ตามติดคำสั่งก่อนหน้าจะหาย จึงนำด้วยช่องว่างให้หายแทน"""
    p.stdin.write(b"    " + command + b"\n")
    p.stdin.flush()


def press_any_key(p):
    """ตอบ "Press any key to boot from CD" ของตัวติดตั้ง Windows แทนผู้ใช้ ในการเปิดครั้งแรก"""
    for _ in range(15):
        time.sleep(1)
        try:
            tell(p, b"sendkey spc")
        except (OSError, ValueError):
            return


def stop(name, force):
    entry = alive(name)
    if not entry:
        return
    if entry["kind"] == "create":
        if not force:
            raise UserError("กำลังสร้างอยู่")
        entry["p"].terminate()
        for n in [n for n, e in running.items() if e["p"] is entry["p"]]:  # โคลนใช้ VM สองตัวพร้อมกัน
            running.pop(n)
    elif load(name)["os"] == "macos":  # tart: SIGUSR2 = ขอให้ guest ปิดตัว, SIGINT = ปิดทันที
        entry["p"].send_signal(signal.SIGINT if force else signal.SIGUSR2)
    else:
        try:
            if entry.pop("paused", None):  # VM ที่หยุดชั่วคราวรับคำสั่งปิดไม่ได้
                tell(entry["p"], b"cont")
            tell(entry["p"], b"quit" if force else b"system_powerdown")
        except OSError:
            pass  # QEMU ปิดไปก่อนแล้ว


def pause(name, on):
    entry = alive(name)
    if not entry or entry["kind"] != "run" or load(name)["os"] == "macos":
        raise UserError("VM นี้หยุดชั่วคราวไม่ได้")
    tell(entry["p"], b"stop" if on else b"cont")
    entry["paused"] = on


def delete(name):
    vm = load(name)
    if alive(name):
        raise UserError("ปิด VM ก่อนลบ")
    check_unused((HOME / name).glob("*.qcow2"))
    if vm["os"] == "macos":
        done = subprocess.run([need("tart", "ต้องใช้ tart เพื่อลบ"), "delete", "anyvm-" + name], capture_output=True, text=True)
        if done.returncode and "does not exist" not in done.stderr:
            raise UserError(done.stderr.strip())
    shutil.rmtree(HOME / name)
    if vm.get("get") and not any(e.get("get") == download_path(vm) and alive(n) for n, e in running.items()):
        Path(f"{download_path(vm)}.part").unlink(missing_ok=True)
    running.pop(name, None)


def screen(name):
    """(พอร์ต, รหัส) ของหน้าจอ หรือ None ถ้ายังไม่พร้อม"""
    entry = alive(name)
    if not entry or entry["kind"] != "run":
        return None
    if "port" not in entry:  # tart เลือกพอร์ตเองแล้วพิมพ์ออกมา
        found = re.search(r"vnc://:([^@\s]+)@127\.0\.0\.1:(\d+)", (HOME / name / "log.txt").read_text("utf-8", "replace"))
        if not found:
            return None
        entry["password"], entry["port"] = found[1], int(found[2])
    return entry["port"], entry["password"]


def windows11():
    """เครื่องนี้จำลอง TPM และ Secure Boot ที่ Windows 11 ต้องการได้ไหม"""
    try:
        return bool(shutil.which("swtpm") and find_firmware({"arch": "x86_64", "firmware": "secure"}, HERE))
    except UserError:
        return False


def listing():
    vms = []
    for path in sorted(HOME.glob("*/vm.json")):
        vm, entry = read(path), alive(path.parent.name)
        log = path.parent / "log.txt"
        vm["state"] = {"create": "creating", "run": "running"}[entry["kind"]] if entry else "stopped"
        vm["log"] = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", log.read_text("utf-8", "replace")[-1500:]) if log.exists() else ""
        ended = None if entry else running.get(path.parent.name)
        vm["paused"] = bool(entry and entry.get("paused"))
        vm["note"] = (ended or {}).get("note")
        vm["snapshots"] = [{"id": tag, "title": s["title"], "time": s["time"]} for tag, s in snapshots(vm["name"]).items()]
        vm["failed"] = bool(ended and not ended.get("source") and (ended.get("failed") or ended["p"].returncode != 0))
        percent = re.findall(r"^(\d+)%", vm["log"], re.M)
        vm["progress"] = int(percent[-1]) if entry and entry["kind"] == "create" and percent else None
        vm["slow"] = vm["state"] == "running" and "failed to initialize" in vm["log"]  # QEMU หาตัวเร่งไม่เจอ
        view = screen(vm["name"])
        if view:
            vm["log"] = vm["log"].replace(view[1], "***")
            vm["screen"] = "novnc/vnc.html?" + urllib.parse.urlencode({"path": "../vnc/" + vm["name"], "autoconnect": 1, "resize": "scale"}) + "#password=" + view[1]
        vms.append(vm)
    images = HOME / "images"
    return {"vms": vms, "images": sorted(p.name for p in images.iterdir() if p.is_file() and p.suffix != ".part"), "imagesDir": str(images),
            "arch": HOST_ARCH, "windows11": windows11(), "networks": networks(), "ip": lan_ip(), "free": free_gb(), "low": free_gb() < LOW_SPACE, "macos": sys.platform == "darwin" and HOST_ARCH == "aarch64"}


def frame(data):
    n = len(data)
    head = bytes([0x82, n]) if n < 126 else struct.pack("!BBH", 0x82, 126, n) if n < 65536 else struct.pack("!BBQ", 0x82, 127, n)
    return head + data


def read_frame(f):
    """อ่านเฟรม WebSocket จากเบราว์เซอร์ คืน (opcode, data)"""
    head = f.read(2)
    if len(head) < 2:
        return 8, b""
    n = head[1] & 127
    if n > 125:
        n = int.from_bytes(f.read(2 if n == 126 else 8), "big")
    if not head[1] & 128 or n > 1 << 24:
        return 8, b""
    mask, data = f.read(4), f.read(n)
    if len(mask) < 4 or len(data) < n:
        return 8, b""
    key = (mask * (n // 4 + 1))[:n]
    return head[0] & 15, (int.from_bytes(data, "big") ^ int.from_bytes(key, "big")).to_bytes(n, "big")


class Handler(http.server.SimpleHTTPRequestHandler):
    extensions_map = {**http.server.SimpleHTTPRequestHandler.extensions_map, ".js": "text/javascript"}
    token = ""

    def __init__(self, *args):
        super().__init__(*args, directory=str(HERE / "web"))

    def log_message(self, *args):
        pass

    def reply(self, status, body, kind="application/json", **headers):
        data = body.encode() if isinstance(body, str) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        for key, value in {"Content-Type": kind + "; charset=utf-8", "Content-Length": str(len(data)), **headers}.items():
            self.send_header(key.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(data)

    def authorized(self):
        cookie = re.search(r"(?:^|;\s*)anyvm=([\w-]+)", self.headers.get("Cookie", ""))
        if cookie and hmac.compare_digest(cookie[1], self.token):
            return True
        self.reply(401, "<!doctype html><meta name=viewport content='width=device-width'><p>เปิดด้วยลิงก์ที่มีรหัส ซึ่งแสดงในหน้าต่างโปรแกรม AnyVM", "text/html")
        return False

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        given = urllib.parse.parse_qs(url.query).get("token", [""])[0]
        if url.path == "/" and given and hmac.compare_digest(given.encode(), self.token.encode()):
            return self.reply(303, "", Location="/", Set_Cookie=f"anyvm={self.token}; HttpOnly; SameSite=Strict; Path=/; Max-Age=31536000")
        if not self.authorized():
            return
        if url.path == "/api/vms":
            with lock:
                data = listing()
            return self.reply(200, data)
        if url.path.startswith("/vnc/"):
            return self.tunnel(url.path[5:])
        super().do_GET()

    def do_HEAD(self):
        if self.authorized():
            super().do_HEAD()

    def do_POST(self):
        if not self.authorized():
            return
        # บังคับ JSON เพื่อให้เว็บอื่นส่งคำสั่งข้ามมาไม่ได้
        if self.headers.get("Content-Type") != "application/json":
            return self.reply(415, {"error": "ต้องเป็น JSON"})
        try:
            size = int(self.headers.get("Content-Length") or 0)
            if not 0 <= size <= 1 << 16:
                raise UserError("ข้อมูลใหญ่เกินไป")
            body = json.loads(self.rfile.read(size) or b"{}")
            if not isinstance(body, dict):
                raise UserError("ข้อมูลไม่ถูกต้อง")
            parts = urllib.parse.urlsplit(self.path).path.split("/")[1:]
            actions = {"start": start, "shutdown": lambda n: stop(n, False), "kill": lambda n: stop(n, True),
                       "delete": delete, "edit": lambda n: edit(n, body),
                       "pause": lambda n: pause(n, True), "resume": lambda n: pause(n, False),
                       "snapshot": lambda n: snapshot(n, body.get("title")), "revert": lambda n: revert(n, str(body.get("id"))),
                       "forget": lambda n: drop_snapshot(find_snapshot(n, str(body.get("id")))[0], body["id"]),
                       "clone": lambda n: clone(n, body.get("to")), "export": export}
            with lock:
                if parts == ["api", "vms"]:
                    create(body)
                elif len(parts) == 4 and parts[:2] == ["api", "vms"] and parts[3] in actions:
                    load(parts[2])
                    actions[parts[3]](parts[2])
                else:
                    return self.reply(404, {"error": "ไม่พบคำสั่ง"})
            self.reply(200, {})
        except UserError as e:
            self.reply(400, {"error": str(e)})
        except (OSError, ValueError) as e:
            self.reply(500, {"error": f"ผิดพลาด: {e}"})

    def do_PUT(self):
        """รับไฟล์อิมเมจจากเบราว์เซอร์ไปไว้ใน images"""
        if not self.authorized():
            return
        name = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path.removeprefix("/api/images/"))
        if not re.fullmatch(r"\w[\w .()+-]{0,150}", name) or name.endswith((".part", ".", " ")):
            return self.reply(400, {"error": "ชื่อไฟล์มีอักขระที่ใช้ไม่ได้ เปลี่ยนชื่อไฟล์ก่อน"})
        dest = HOME / "images" / name
        part = dest.with_name(f"{name}.{secrets.token_hex(4)}.part")
        try:
            left = int(self.headers.get("Content-Length") or 0)
            if dest.exists():
                raise UserError("มีไฟล์ชื่อนี้อยู่แล้ว")
            if shutil.disk_usage(dest.parent).free < left:
                raise UserError("พื้นที่ว่างในเครื่องไม่พอ")
            with open(part, "xb") as out:
                while left > 0 and (data := self.rfile.read(min(left, 1 << 20))):
                    out.write(data)
                    left -= len(data)
            if left:
                raise UserError("อัปโหลดไม่ครบ")
            part.replace(dest)
            self.reply(200, {})
        except UserError as e:
            self.reply(400, {"error": str(e)})
        except (OSError, ValueError) as e:
            self.reply(500, {"error": f"ผิดพลาด: {e}"})
        finally:
            part.unlink(missing_ok=True)

    def tunnel(self, name):
        """ส่งต่อ WebSocket ของ noVNC ไปยังพอร์ต VNC ในเครื่อง"""
        key = self.headers.get("Sec-WebSocket-Key")
        if not key or urllib.parse.urlsplit(self.headers.get("Origin", "")).netloc != self.headers.get("Host"):
            return self.reply(403, {"error": "ปฏิเสธการเชื่อมต่อ"})
        vnc = None
        for _ in range(50):  # VM ที่เพิ่งเปิดอาจยังไม่พร้อมรับการเชื่อมต่อ
            with lock:
                view = screen(name)
            try:
                vnc = socket.create_connection(("127.0.0.1", view[0]), 5) if view else None
            except OSError:
                pass
            if vnc or not alive(name):
                break
            time.sleep(0.2)
        if not vnc:
            return self.reply(404, {"error": "หน้าจอยังไม่พร้อม"})
        vnc.settimeout(None)
        self.protocol_version = "HTTP/1.1"
        self.close_connection = True
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode())
        self.end_headers()
        self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

        def to_browser():
            try:
                while data := vnc.recv(65536):
                    self.connection.sendall(frame(data))
                self.connection.sendall(b"\x88\x00")
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        threading.Thread(target=to_browser, daemon=True).start()
        try:
            while True:
                opcode, data = read_frame(self.rfile)
                if opcode == 8:
                    break
                if opcode in (0, 2):
                    vnc.sendall(data)
        except OSError:
            pass
        finally:
            try:
                vnc.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            vnc.close()


def say(*words):
    try:
        print(*words, flush=True)
    except OSError:
        pass  # หน้าต่างถูกปิดไปแล้ว


def free_gb():
    return shutil.disk_usage(HOME).free >> 30


def resume_after_full(free):
    """QEMU หยุด VM ไว้เมื่อพื้นที่คอมเต็ม พอมีที่ว่างแล้วให้ทำงานต่อ (คำสั่ง cont ไม่มีผลกับ VM ที่ไม่ได้หยุด)"""
    for entry in running.values():
        if "port" not in entry:  # macOS และงานสร้าง VM ไม่ใช่ QEMU
            continue
        if free < LOW_SPACE:
            entry["low"] = True
        elif entry.pop("low", None) and not entry.get("paused"):
            try:
                tell(entry["p"], b"cont")
            except (OSError, ValueError):
                pass  # QEMU ปิดไปแล้ว


def watch_space():
    while True:
        time.sleep(5)
        with lock:
            resume_after_full(free_gb())


def shutdown_all():
    names = [n for n in list(running) if alive(n)]
    if not names:
        return
    try:
        for n in names:  # สั่งปิดก่อนพิมพ์ เพราะถ้าหน้าต่างถูกปิด Windows ให้เวลาแค่ไม่กี่วินาที
            stop(n, running.get(n, {}).get("kind") == "create")
        say("กำลังปิด VM:", ", ".join(names), "(กด Ctrl+C อีกครั้งเพื่อปิดทันที)")
        deadline = time.time() + 60
        while time.time() < deadline and any(alive(n) for n in names):
            time.sleep(0.3)
    except KeyboardInterrupt:
        pass
    for n in names:
        if alive(n):
            say("ปิดทันที:", n)
            stop(n, True)
            try:
                running[n]["p"].wait(10)
            except subprocess.TimeoutExpired:
                running[n]["p"].kill()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--port", type=int, default=8006)
    ap.add_argument("--no-browser", action="store_true", help="ไม่ต้องเปิดเบราว์เซอร์ให้")
    ap.add_argument("--fetch", nargs=2, help=argparse.SUPPRESS)  # โปรแกรมเรียกตัวเองเพื่อโหลด ISO
    opt = ap.parse_args()
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    if opt.fetch:
        return fetch(*opt.fetch)
    (HOME / "images").mkdir(parents=True, exist_ok=True)
    os.chmod(HOME, 0o700)
    token = HOME / "token"
    if not token.exists():
        token.touch(0o600)
        token.write_text(secrets.token_urlsafe(24))
    Handler.token = token.read_text().strip()
    # เปิดเฉพาะในเครื่อง การเข้าจากข้างนอกให้ผ่าน Tailscale (ดู README.md)
    http.server.ThreadingHTTPServer.allow_reuse_address = sys.platform != "win32"  # บน Windows จะยอมให้เปิดพอร์ตซ้ำ
    try:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", opt.port), Handler)
    except OSError as e:
        sys.exit(f"เปิดพอร์ต {opt.port} ไม่ได้ ({e}) โปรแกรมอาจเปิดอยู่แล้ว หรือใช้ --port เลือกพอร์ตอื่น")
    url = f"http://127.0.0.1:{opt.port}/?token={Handler.token}"
    say("AnyVM พร้อมใช้งานที่", url, "\nกด Ctrl+C เพื่อปิด")
    if not opt.no_browser:
        webbrowser.open(url)
    threading.Thread(target=watch_space, daemon=True).start()

    closing = [getattr(signal, s) for s in ("SIGTERM", "SIGHUP", "SIGBREAK") if hasattr(signal, s)]  # SIGHUP/SIGBREAK = ปิดหน้าต่าง

    def on_close(*_):
        for s in closing:
            signal.signal(s, signal.SIG_IGN)
        raise KeyboardInterrupt
    for s in closing:
        signal.signal(s, on_close)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        shutdown_all()


if __name__ == "__main__":
    main()

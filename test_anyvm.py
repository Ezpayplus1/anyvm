"""python3 -m unittest: ไม่ต้องมี QEMU หรือ Mac"""
import gzip, hashlib, http.client, http.server, io, json, os, sys, tempfile, threading, time, unittest
from pathlib import Path
from unittest import mock

os.environ["ANYVM_HOME"] = tempfile.mkdtemp()
import anyvm

(anyvm.HOME / "images").mkdir()
BASE = {"name": "t", "os": "linux", "arch": "x86_64", "firmware": "bios", "boot": "disk", "cpus": 1, "ram": 512, "disk": 1}


class Args(unittest.TestCase):
    def setUp(self):
        self.enter = [mock.patch.object(anyvm, "need", lambda p, h: "/usr/bin/" + p),
                      mock.patch.object(anyvm, "find_firmware", lambda vm, share: (Path("/code.fd"), Path(__file__))),
                      mock.patch.object(anyvm, "qemu_share", lambda exe: Path("/share"))]
        for p in self.enter:
            p.start()
            self.addCleanup(p.stop)
        (anyvm.HOME / "t").mkdir(exist_ok=True)

    def args(self, **kw):
        return " ".join(anyvm.qemu_args(anyvm.validate({**BASE, **kw}), 5901))

    def test_boot_order(self):
        iso = str(Path(__file__))
        self.assertIn("ide-cd,bus=ide.1,drive=cd,bootindex=1", self.args(iso=iso, boot="cdrom"))
        self.assertIn("drive=disk,bootindex=2", self.args(iso=iso, boot="cdrom"))
        self.assertIn("netdev=net,bootindex=1", self.args(boot="net"))

    def test_comma_cannot_inject_options(self):
        path = Path(os.environ["ANYVM_HOME"], "a,readonly=off.iso")
        path.touch()
        self.assertIn("a,,readonly=off.iso", self.args(iso=str(path)))

    def test_secure_boot_and_profiles(self):
        self.assertIn("smm=on", self.args(firmware="secure"))
        self.assertIn("-machine pc ", self.args(os="legacy"))
        self.assertIn("-machine virt ", self.args(arch="aarch64", firmware="uefi"))

    def test_uefi_without_vars_file(self):  # QEMU 11.2 ขึ้นไปไม่มี edk2-i386-vars.fd
        self.enter[1].stop()
        nvram = anyvm.HOME / "t" / "vars-uefi.fd"
        nvram.unlink(missing_ok=True)
        share, code = Path(tempfile.mkdtemp()), "edk2-x86_64-code.fd"
        (share / code).write_bytes(bytes(3653632))
        real, vm = anyvm.find_firmware, {"arch": "x86_64", "firmware": "uefi"}
        with mock.patch.object(anyvm, "Path", lambda p: Path("/none") if str(p).startswith("/usr/share") else Path(p)):
            with self.assertRaises(anyvm.UserError):
                real({**vm, "firmware": "secure"}, share)
            with mock.patch.object(anyvm, "find_firmware", lambda vm, _: real(vm, share)):
                self.assertIn(code, self.args(firmware="uefi"))
        self.assertEqual(hashlib.sha256(nvram.read_bytes()).hexdigest(), "5d2ac383371b408398accee7ec27c8c09ea5b74a0de0ceea6513388b15be5d1e")
        nvram.unlink()
        self.enter[1].start()

    def test_same_network_as_host(self):
        with mock.patch.object(anyvm, "networks", lambda: ["br0"]):
            for system, expected in (("linux", "bridge,id=net,br=br0"), ("win32", "tap,id=net,ifname=br0")):
                with mock.patch.object(anyvm.sys, "platform", system):
                    self.assertIn(expected, self.args(net="br0"))
            for bad in ({"net": "eth0"}, {"net": "br0", "netboot": "http://x/a"}):
                with self.assertRaises(anyvm.UserError):
                    anyvm.validate({**BASE, **bad})
        self.assertIn("-netdev user,id=net", self.args())

    def test_data_disk(self):
        self.assertNotIn("data.qcow2", self.args())
        for os_, device in (("linux", "virtio-blk-pci"), ("windows", "ide-hd,bus=ide.2"), ("legacy", "ide-hd,bus=ide.0,unit=1")):
            self.assertIn(f"{device},drive=data", self.args(os=os_, data=[{"size": "8"}]))
        with self.assertRaises(anyvm.UserError):
            self.args(os="legacy", data=[{"size": 1}] * 3)

    def test_boots_from_data_disk_with_the_os(self):
        d = anyvm.HOME / "t"
        args = lambda **kw: " ".join(anyvm.qemu_args({**anyvm.validate({**BASE, **kw}), "data": {"data": 1, "data2": 1}}, 5901))
        for name in ("disk", "data", "data2"):
            self.addCleanup((d / f"{name}.qcow2").unlink)
            (d / f"{name}.qcow2").write_bytes(b"")
        self.assertIn("drive=disk,bootindex=1", args())  # ว่างทุกลูก: ยังไม่ได้ติดตั้ง
        (d / "data2.qcow2").write_bytes(bytes(1 << 20))
        self.assertIn("serial=data2,bootindex=1", args())
        self.assertIn("serial=data2,bootindex=2", args(boot="net"))
        (d / "disk.qcow2").write_bytes(bytes(1 << 20))
        self.assertIn("drive=disk,bootindex=1", args())

    def test_change_disks(self):
        d, calls = anyvm.HOME / "t", []
        self.addCleanup((d / "vm.json").unlink)
        def disk(name, gb):
            (d / name).write_bytes(bytes(24) + (gb << 30).to_bytes(8, "big"))
            self.addCleanup((d / name).unlink, missing_ok=True)
        for old, expected in ((8, {"data": 8}), ([8, 20], {"data": 8, "data2": 20}), (None, {})):  # ไฟล์จากรุ่นก่อน
            anyvm.save({**anyvm.validate({**BASE}), "data": old})
            self.assertEqual(anyvm.load("t")["data"], expected)
        anyvm.save({**anyvm.validate({**BASE}), "data": [8, 20]})
        for name, gb in (("disk.qcow2", 1), ("data.qcow2", 8), ("data2.qcow2", 20)):
            disk(name, gb)
        run = lambda argv, **kw: argv[1] == "resize" and calls.append(argv[-2:]) or mock.Mock(returncode=0, stderr=busy)
        busy, change = "", {**BASE, "disk": 5, "data": [{"name": "data2", "size": 30}, {"name": "", "size": 7}]}
        with mock.patch.object(anyvm.subprocess, "run", run), mock.patch.object(anyvm.shutil, "which", lambda p: p):
            anyvm.edit("t", {**BASE, "data": ""})  # หน้าเว็บรุ่นเก่าที่เปิดค้างไว้ต้องไม่ลบดิสก์
            self.assertEqual((calls, len(anyvm.load("t")["data"])), ([], 2))
            for bad in ([{"name": "data", "size": 4}], [{"name": "../x", "size": 9}], [{"name": "data", "size": "x"}], [{"name": "data", "size": 8}] * 2):
                with self.assertRaises(anyvm.UserError):
                    anyvm.edit("t", {**BASE, "data": bad})
            with self.assertRaises(anyvm.UserError):  # หน้าที่ค้างไว้ไม่รู้ว่ามี data จึงไม่ได้สั่งลบ
                anyvm.edit("t", change)
            busy = 'Failed to get "write" lock'
            for remove in (lambda: anyvm.edit("t", {**change, "remove": ["data"]}), lambda: anyvm.delete("t")):
                with self.assertRaises(anyvm.UserError):  # QEMU ยังใช้ไฟล์อยู่
                    remove()
            busy = ""
            self.assertEqual((calls, (d / "data.qcow2").exists()), ([], True))
            anyvm.edit("t", {**change, "remove": ["data"]})
        self.assertEqual(calls, [[str(d / "disk.qcow2"), "5G"], [str(d / "data2.qcow2"), "30G"]])
        self.assertFalse((d / "data.qcow2").exists())
        self.assertEqual(list(anyvm.load("t")["data"]), ["data2", "data3"])  # ไม่ใช้ชื่อของลูกที่เพิ่งลบ

    def test_ready_made_disk_is_imported_once(self):
        d, mine, made = anyvm.HOME / "nas", anyvm.HOME / "images" / "tinynas.img", []
        d.mkdir()
        self.addCleanup(anyvm.shutil.rmtree, d)
        self.addCleanup(mine.unlink)
        mine.write_text("mine")
        (d / "disk.qcow2").write_text("blank")
        (d / "download.img").write_text("nas")
        anyvm.save(anyvm.validate({**BASE, "name": "nas", "get": "tinynas"}))

        def convert(*args):
            made.append(args[0])
            Path(args[-1]).write_bytes(Path(args[-2]).read_bytes())
        with mock.patch.object(anyvm, "qemu_img", convert), mock.patch.object(anyvm, "check_unused"), \
                mock.patch.object(anyvm, "spawn", lambda *a: mock.Mock(**{"poll.return_value": 0})), mock.patch.dict(anyvm.running):
            anyvm.start("nas")
            (d / "disk.qcow2").write_text("nas with settings")
            anyvm.start("nas")
        self.assertEqual((made, (d / "disk.qcow2").read_text()), (["convert"], "nas with settings"))
        self.assertEqual((mine.read_text(), (d / "download.img").exists()), ("mine", False))

    def machine(self, name, **kw):
        """VM ที่ปิดอยู่ พร้อมดิสก์และค่า UEFI ปลอม"""
        d = anyvm.HOME / name
        d.mkdir()
        self.addCleanup(anyvm.shutil.rmtree, d, ignore_errors=True)
        anyvm.save({**anyvm.validate({**BASE, "name": name, **kw}), "mac": "old"})
        for k in ("disk", *anyvm.load(name)["data"]):
            (d / f"{k}.qcow2").write_bytes(bytes(24) + (1 << 30).to_bytes(8, "big") + k.encode())
        (d / "vars-uefi.fd").write_text("vars")
        return d

    def test_snapshots(self):
        d, tags = self.machine("s", data=[{"size": 1}]), {}

        def img(*args):  # จำว่าดิสก์ไหนมีสแนปช็อตอะไร
            if broken and args[1] == "-c" and args[-1].name == broken:
                raise anyvm.UserError("disk full")
            have = tags.setdefault(args[-1].name, [])
            if args[1] in ("-c", "-d"):
                (have.append if args[1] == "-c" else have.remove)(args[2])
            calls.append((args[1], args[-1].name))
            return " ".join(have)
        broken, calls = "disk.qcow2", []
        with mock.patch.object(anyvm, "qemu_img", img), mock.patch.object(anyvm, "check_unused"):
            with self.assertRaises(anyvm.UserError):  # ทำได้ไม่ครบทุกดิสก์ ต้องไม่เหลือค้าง
                anyvm.snapshot("s", "x")
            self.assertEqual((anyvm.snapshots("s"), any(tags.values())), ({}, False))
            broken = ""
            anyvm.snapshot("s", "ก่อนแก้")
            tag, = anyvm.snapshots("s")
            (d / "vars-uefi.fd").write_text("changed")
            with self.assertRaises(anyvm.UserError):  # สแนปช็อตยังใช้ดิสก์นี้
                anyvm.edit("s", {**BASE, "data": [], "remove": ["data"]})
            anyvm.edit("s", {**BASE, "ram": 999, "data": [{"name": "data", "size": 1}, {"size": 1}]})
            (d / "data2.qcow2").write_text("files")
            calls.clear()
            with self.assertRaises(anyvm.UserError):  # data2 เพิ่มทีหลัง ห้ามทิ้งเงียบ ๆ
                anyvm.revert("s", tag)
            self.assertNotIn("-a", [c[0] for c in calls])
            anyvm.edit("s", {**BASE, "ram": 999, "data": [{"name": "data", "size": 1}], "remove": ["data2"]})
            anyvm.revert("s", tag)
            self.assertEqual([c[1] for c in calls if c[0] == "-a"], ["data.qcow2", "disk.qcow2"])
            self.assertEqual((anyvm.load("s")["ram"], (d / "vars-uefi.fd").read_text()), (512, "vars"))
            anyvm.drop_snapshot(d, tag)
        self.assertEqual((anyvm.snapshots("s"), any(tags.values())), ({}, False))

    def test_clone_and_export(self):
        d, go = self.machine("c", data=[{"size": 1}], ports="80 22"), threading.Event()
        self.addCleanup(anyvm.shutil.rmtree, anyvm.HOME / "c2", ignore_errors=True)

        def spawn(argv, log):
            p = mock.Mock(code=None)
            p.poll = lambda: p.code

            def wait():
                go.wait(5)
                Path(argv[-1]).write_bytes(Path(argv[-2]).read_bytes())
                p.code = 0
                return 0
            p.wait = wait
            return p

        def finish(name):
            go.set()
            for _ in range(200):
                with anyvm.lock:
                    if not anyvm.alive(name) and not list(anyvm.HOME.glob("c*/*.tmp")) and not (d / "export").exists():
                        return go.clear()
                time.sleep(0.02)
            self.fail("คัดลอกไม่เสร็จ")
        with mock.patch.object(anyvm, "spawn", spawn), mock.patch.object(anyvm, "check_unused"), mock.patch.dict(anyvm.running, clear=True):
            anyvm.clone("c", "c2")
            for busy in (lambda: anyvm.start("c"), lambda: anyvm.delete("c"), lambda: anyvm.start("c2"), lambda: anyvm.clone("c", "../x")):
                with self.assertRaises(anyvm.UserError):
                    busy()
            finish("c2")
            new = anyvm.load("c2")
            self.assertEqual((new["name"], new["ports"]), ("c2", "8081:80 10023:22"))
            self.assertNotEqual(new["mac"], "old")
            for f in ("disk.qcow2", "data.qcow2", "vars-uefi.fd"):
                self.assertEqual((anyvm.HOME / "c2" / f).read_bytes(), (d / f).read_bytes())
            anyvm.export("c")
            finish("c")
            files = sorted((anyvm.HOME / "images").glob("c-*.vmdk"))
            self.assertEqual([f.name.split("-")[-1] for f in files], ["data.vmdk", "disk.vmdk"])
            self.assertIn(str(files[0]), anyvm.running["c"]["note"])
            for f in files:
                f.unlink()

    def test_resume_after_full_disk(self):
        vm, tart = mock.Mock(), mock.Mock()
        with mock.patch.dict(anyvm.running, {"a": {"p": vm, "port": 5900}, "m": {"p": tart}}, clear=True):
            for free in (9, 0, 0, 9, 9):
                anyvm.resume_after_full(free)
            vm.stdin.write.assert_called_once_with(b"    cont\n")
            anyvm.running["a"]["paused"] = True  # ผู้ใช้หยุดไว้เอง ห้ามเปิดต่อให้
            for free in (0, 9):
                anyvm.resume_after_full(free)
        vm.stdin.write.assert_called_once()
        tart.stdin.write.assert_not_called()

    def test_ports(self):
        self.assertIn("user,id=net,hostfwd=tcp::10022-:22,hostfwd=tcp::8080-:80", self.args(ports="22, 8080:80"))
        with mock.patch.object(anyvm, "networks", lambda: ["br0"]):
            self.assertNotIn("hostfwd", self.args(ports="22", net="br0"))
        self.assertIn("tcp::8080-:80", self.args(ports="80"))
        anyvm.save({**anyvm.validate({**BASE}), "ports": "10080:80 10022:22"})  # ไฟล์จากรุ่นก่อน
        self.addCleanup((anyvm.HOME / "t" / "vm.json").unlink)
        self.assertEqual(anyvm.load("t")["ports"], "8080:80 10022:22")
        for bad in ("x", "80:22", "70000", "0", "22 10022:80", "22-:23,smb=/"):
            with self.assertRaises(anyvm.UserError, msg=bad):
                self.args(ports=bad)

    def test_windows_host(self):
        with mock.patch.object(anyvm.sys, "platform", "win32"), mock.patch.object(anyvm, "HOST_ARCH", "x86_64"):
            args = self.args()
        self.assertIn("-accel whpx -accel tcg", args)
        self.assertNotIn("free-page-reporting", args)

    def test_rejects(self):
        for bad in ({"name": "../x"}, {"name": "A"}, {"cpus": "x"}, {"ram": 1}, {"iso": "/nope"}, {"boot": "cdrom"},
                    {"os": "legacy", "firmware": "secure"}, {"arch": "aarch64"}, {"netboot": "ftp://x"}, {"firmware": "uefi", "netboot": "http://x/a.efi"}):
            with self.assertRaises(anyvm.UserError, msg=bad):
                anyvm.validate({**BASE, **bad})


@unittest.skipIf(sys.platform == "win32", "ใช้ shell script จำลอง tart")
class MacOS(unittest.TestCase):
    def test_blocked_off_apple(self):
        with mock.patch.object(anyvm.sys, "platform", "linux"), self.assertRaises(anyvm.UserError):
            anyvm.validate({**BASE, "os": "macos"})

    def test_lifecycle_with_fake_tart(self):
        fake = Path(os.environ["ANYVM_HOME"], "tart")
        fake.write_text('#!/bin/sh\necho "$@" >> "$0.calls"\n[ "$1" = run ] || exit 0\n'
                        'trap "exit 0" USR2\necho "VNC server is running at vnc://:a-b-c-d@127.0.0.1:6123"\n'
                        'while :; do sleep 0.05; done\n')
        fake.chmod(0o755)
        with mock.patch.object(anyvm.sys, "platform", "darwin"), mock.patch.object(anyvm, "HOST_ARCH", "aarch64"), \
                mock.patch.object(anyvm, "need", lambda p, h: str(fake)):
            anyvm.create({**BASE, "name": "mac", "os": "macos", "disk": 60, "ram": 4096})
            anyvm.running["mac"]["p"].wait(5)
            anyvm.start("mac")
            for _ in range(100):
                if anyvm.screen("mac"):
                    break
                time.sleep(0.05)
            self.assertEqual(anyvm.screen("mac"), (6123, "a-b-c-d"))
            self.assertNotIn("a-b-c-d", anyvm.listing()["vms"][0]["log"])
            anyvm.stop("mac", False)
            anyvm.running["mac"]["p"].wait(5)
            anyvm.delete("mac")
        calls = Path(str(fake) + ".calls").read_text()
        self.assertIn("create anyvm-mac --from-ipsw latest --disk-size 60", calls)
        self.assertIn("run anyvm-mac --no-graphics --vnc-experimental", calls)
        self.assertIn("delete anyvm-mac", calls)


class Web(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        anyvm.Handler.token = "secret"
        cls.server = anyvm.http.server.ThreadingHTTPServer(("127.0.0.1", 0), anyvm.Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def ask(self, method, path, body=None, **headers):
        c = http.client.HTTPConnection(*self.server.server_address)
        c.request(method, path, body, {k.replace("_", "-"): v for k, v in headers.items()})
        r = c.getresponse()
        r.read()
        c.close()
        return r

    def test_auth(self):
        for path in ("/", "/api/vms", "/novnc/vnc.html", "/vnc/t", "/?token=wrong"):
            self.assertEqual(self.ask("GET", path).status, 401, path)
        self.assertEqual(self.ask("POST", "/api/vms", "{}").status, 401)
        r = self.ask("GET", "/?token=secret")
        self.assertEqual(r.status, 303)
        self.assertEqual(self.ask("GET", "/api/vms", Cookie=r.getheader("Set-Cookie").split(";")[0]).status, 200)

    def test_upload(self):
        ok = {"Cookie": "anyvm=secret"}
        self.assertEqual(self.ask("PUT", "/api/images/a.iso", b"x").status, 401)
        self.assertEqual(self.ask("PUT", "/api/images/a%20b.iso", b"data", **ok).status, 200)
        self.assertEqual((anyvm.HOME / "images" / "a b.iso").read_bytes(), b"data")
        for bad in ("a%20b.iso", "..%2Ftoken", ".hidden", "x.part", "C%3A.iso", ""):
            self.assertEqual(self.ask("PUT", "/api/images/" + bad, b"y", **ok).status, 400, bad)
        self.assertEqual((anyvm.HOME / "images" / "a b.iso").read_bytes(), b"data")

    def test_cross_site(self):
        ok = {"Cookie": "anyvm=secret"}
        self.assertEqual(self.ask("POST", "/api/vms", json.dumps(BASE), Content_Type="text/plain", **ok).status, 415)
        self.assertEqual(self.ask("GET", "/vnc/t", Sec_WebSocket_Key="x", Origin="http://evil.example", **ok).status, 403)
        self.assertEqual(self.ask("GET", "/../anyvm.py", **ok).status, 404)


class Fetch(unittest.TestCase):
    DATA = os.urandom(3 << 20)

    def run_fetch(self, digest, ext="iso"):
        test = self

        class Flaky(http.server.BaseHTTPRequestHandler):
            """ส่งครึ่งแรกแล้วตัดสาย ครั้งต่อไปต้องขอต่อจากเดิม"""
            def do_GET(self):
                if self.path.endswith("SUMS"):
                    body = f"{'0' * 64} *os-1.9.{ext}\n{digest} *os-1.10.{ext}\n".encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    return self.wfile.write(body)
                begin = int(self.headers["Range"][6:-1])
                test.asked.append((self.path, begin))
                self.send_response(206)
                self.send_header("Content-Length", str(len(test.DATA) - begin))
                self.end_headers()
                self.wfile.write(test.DATA[begin:] if begin else test.DATA[:2 << 20])

            def log_message(self, *args):
                pass
        self.asked = []
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Flaky)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        dest = str(anyvm.HOME / "images" / "os.iso")
        with mock.patch.dict(anyvm.CATALOG, {"os": (f"http://127.0.0.1:{server.server_port}/SUMS", r"os-[\d.]+\." + ext)}), \
                mock.patch.object(anyvm.time, "sleep"), mock.patch.object(anyvm, "say"), \
                mock.patch.dict(os.environ, {"no_proxy": "127.0.0.1"}):
            anyvm.fetch("os", dest)
        return Path(dest)

    def test_resume_and_newest(self):
        dest = self.run_fetch(hashlib.sha256(self.DATA).hexdigest())
        self.assertEqual(dest.read_bytes(), self.DATA)
        self.assertEqual(self.asked, [("/os-1.10.iso", 0), ("/os-1.10.iso", 2 << 20)])
        dest.unlink()

    def test_packed_disk_is_unpacked(self):
        self.DATA = gzip.compress(DISK := os.urandom(3 << 20))
        dest = self.run_fetch(hashlib.sha256(self.DATA).hexdigest(), "img.gz")
        self.assertEqual(dest.read_bytes(), DISK)
        dest.unlink()
        self.assertEqual([p.name for p in (anyvm.HOME / "images").glob("os.iso*")], [])

    def test_corrupt_file_is_removed(self):
        with self.assertRaises(SystemExit):
            self.run_fetch("1" * 64)
        self.assertEqual([p.name for p in (anyvm.HOME / "images").glob("os.iso*")], [])


class Frames(unittest.TestCase):
    def test_round_trip(self):
        mask = b"\x01\x02\x03\x04"
        for n in (0, 5, 126, 70000):
            data = os.urandom(n)
            head = anyvm.frame(data)[:-n or None]
            masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            raw = bytes([head[0], head[1] | 128]) + head[2:] + mask + masked
            self.assertEqual(anyvm.read_frame(io.BytesIO(raw)), (2, data))
            self.assertEqual(anyvm.read_frame(io.BytesIO(raw[:-1]))[0], 8)


if __name__ == "__main__":
    unittest.main()

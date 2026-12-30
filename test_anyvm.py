"""python3 -m unittest: ไม่ต้องมี QEMU หรือ Mac"""
import http.client, io, json, os, sys, tempfile, threading, time, unittest
from pathlib import Path
from unittest import mock

os.environ["ANYVM_HOME"] = tempfile.mkdtemp()
import anyvm

(anyvm.HOME / "images").mkdir()
BASE = {"name": "t", "os": "linux", "arch": "x86_64", "firmware": "bios", "boot": "disk", "cpus": 1, "ram": 512, "disk": 1}


class Args(unittest.TestCase):
    def setUp(self):
        self.enter = [mock.patch.object(anyvm, "need", lambda p, h: "/usr/bin/" + p),
                      mock.patch.object(anyvm, "find_firmware", lambda vm, share: (Path("/code.fd"), Path(__file__)))]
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

    def test_cross_site(self):
        ok = {"Cookie": "anyvm=secret"}
        self.assertEqual(self.ask("POST", "/api/vms", json.dumps(BASE), Content_Type="text/plain", **ok).status, 415)
        self.assertEqual(self.ask("GET", "/vnc/t", Sec_WebSocket_Key="x", Origin="http://evil.example", **ok).status, 403)
        self.assertEqual(self.ask("GET", "/../anyvm.py", **ok).status, 404)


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

"""Native package contents, release discovery, and safe target setup."""
import importlib.util
import json
import gzip
import http.server
import io
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("openwrt_package", ROOT / "scripts/openwrt_package.py")
p = importlib.util.module_from_spec(spec)
spec.loader.exec_module(p)
SH = shutil.which("sh") or str(Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git/usr/bin/sh.exe")


class PackageTests(unittest.TestCase):
    def test_previous_package_is_the_highest_existing_published_revision(self):
        filename=p.PACKAGE+'_125-r3_openwrt-24.10_all.ipk'
        releases=[{'tag_name':'v125-r9','assets':[]},
                  {'tag_name':'v125-r8','draft':True,'assets':[{'name':filename}]},
                  {'tag_name':'v125-r7','prerelease':True,'assets':[{'name':filename}]},
                  {'tag_name':'v125-r3','assets':[{'name':filename}]},
                  {'tag_name':'v125-r2','assets':[]}]
        with mock.patch.object(p.urllib.request,'urlopen',return_value=io.BytesIO(json.dumps(releases).encode())):
            self.assertEqual(p.previous_published_package('125','9','24.10','.ipk'),('v125-r3',filename))

    def test_missing_predecessor_cannot_silently_skip_upgrade_validation(self):
        with mock.patch.object(p.urllib.request,'urlopen',return_value=io.BytesIO(b'[]')):
            with self.assertRaisesRegex(ValueError,'No published predecessor'):
                p.previous_published_package('125','9','24.10','.ipk')

    def test_first_new_version_upgrades_from_previous_published_version(self):
        old=p.PACKAGE+'_125-r9_openwrt-24.10_all.ipk'
        releases=[{'tag_name':'v126-r10','assets':[]},
                  {'tag_name':'v127','assets':[{'name':p.PACKAGE+'_127-r1_openwrt-24.10_all.ipk'}]},
                  {'tag_name':'v125-r9','assets':[{'name':old}]},
                  {'tag_name':'v124-r99','assets':[{'name':p.PACKAGE+'_124-r99_openwrt-24.10_all.ipk'}]}]
        with mock.patch.object(p.urllib.request,'urlopen',return_value=io.BytesIO(json.dumps(releases).encode())):
            self.assertEqual(p.previous_published_package('126','10','24.10','.ipk'),('v125-r9',old))

    def test_reuse_requires_own_repository_and_every_successful_sdk_job(self):
        repo={'full_name':'kzolotarev95/luci-app-owrt-remote'}
        run={'repository':repo,'head_repository':repo,'path':'.github/workflows/openwrt-packages.yml','status':'completed','head_sha':'a'*40}
        builds=[{'version':'24.10.8','id':'x86_64'}]
        jobs=[{'name':'SDK 24.10.8 / x86_64','conclusion':'success'}]
        self.assertEqual(p.verify_build_run(run,jobs,builds),'a'*40)
        for invalid in [[],[{**jobs[0],'conclusion':'failure'}],jobs*2]:
            with self.assertRaises(ValueError):p.verify_build_run(run,invalid,builds)
        with self.assertRaises(ValueError):p.verify_build_run({**run,'head_repository':{'full_name':'other/fork'}},jobs,builds)

    def test_transient_sdk_metadata_error_retries_the_same_source(self):
        url='https://downloads.openwrt.org/releases/'
        error=p.urllib.error.HTTPError(url,503,'Backend unavailable',{},None)
        with mock.patch.object(p.urllib.request,'urlopen',side_effect=[error,io.BytesIO(b'index')]) as request, \
                mock.patch.object(p.time,'sleep'):
            self.assertEqual(p.get_text(url),'index')
        self.assertEqual(request.call_count,2)
        self.assertTrue(all(call.args[0].full_url==url for call in request.call_args_list))

    def test_permanent_sdk_metadata_error_is_not_retried(self):
        url='https://downloads.openwrt.org/releases/'
        error=p.urllib.error.HTTPError(url,404,'Not Found',{},None)
        with mock.patch.object(p.urllib.request,'urlopen',side_effect=error) as request, \
                mock.patch.object(p.time,'sleep') as wait:
            with self.assertRaises(p.urllib.error.HTTPError):p.get_text(url)
        self.assertEqual(request.call_count,1);wait.assert_not_called()

    def test_unavailable_sums_uses_exact_official_index_sdk_digest(self):
        base='https://downloads.openwrt.org/releases/23.05.6/targets/mvebu/cortexa53/'
        name='openwrt-sdk-23.05.6-mvebu-cortexa53_gcc-12.3.0_musl.Linux-x86_64.tar.xz'
        digest='a'*64
        index=f'<tr><td><a href="{name}">{name}</a></td><td class="sh">{digest}</td></tr>'
        error=p.urllib.error.HTTPError(base+'sha256sums',503,'Backend unavailable',{},None)
        with mock.patch.object(p,'get_text',side_effect=[index,error]):
            self.assertEqual(p.sdk_metadata(base),(name,digest))
        with mock.patch.object(p,'get_text',side_effect=[index+index.replace(digest,'b'*64),error]):
            with self.assertRaisesRegex(ValueError,'ambiguous'):p.sdk_metadata(base)
        with mock.patch.object(p,'get_text',side_effect=[index.replace(digest,'-'),error]):
            with self.assertRaisesRegex(ValueError,'missing'):p.sdk_metadata(base)

    def test_bad_checksum_file_does_not_fall_back_to_index(self):
        index='<a href="openwrt-sdk-test.Linux-x86_64.tar.xz">SDK</a>'
        with mock.patch.object(p,'get_text',side_effect=[index,'invalid checksum file']):
            with self.assertRaises(ValueError):p.sdk_metadata('https://downloads.openwrt.org/releases/')

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="owrt-package-tests-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env = dict(os.environ)
        if os.name == "nt":
            self.env["PATH"] = str(Path(SH).parent) + os.pathsep + self.env["PATH"]

    def test_prepared_sdk_package_is_self_contained_and_same_overlay(self):
        directory = p.prepare(self.root / "staging")
        for name, (data, mode) in p.payload().items():
            path = directory / "root" / name
            self.assertEqual(path.read_bytes(), data, name)
            self.assertNotIn(b"\r\n", data, name)
            if os.name != "nt":
                self.assertEqual(path.stat().st_mode & 0o777, mode, name)
        self.assertEqual((directory / "Makefile").read_bytes(), (p.RECIPE / "Makefile").read_bytes())
        self.assertFalse((directory / "root/etc/owrt-remote/web.key").exists())

    def test_veil_sdk_staging_normalizes_windows_init_script(self):
        recipe = self.root / "recipe"
        relative = Path("files/etc/init.d/owrt-veil")
        init = recipe / relative
        init.parent.mkdir(parents=True)
        init.write_bytes(b"#!/bin/sh /etc/rc.common\r\nSTART=95\r\n")
        with mock.patch.object(p, "VEIL_RECIPE", recipe):
            staged = p.prepare_veil(self.root / "sdk")
        self.assertEqual((staged / relative).read_bytes(), b"#!/bin/sh /etc/rc.common\nSTART=95\n")
        self.assertIn(b"\r\n", init.read_bytes())

    def test_staging_never_deletes_nonempty_directory(self):
        keep = self.root / "keep"
        keep.write_text("do not delete")
        with self.assertRaises(ValueError):
            p.prepare(self.root)
        self.assertEqual(keep.read_text(), "do not delete")

    def test_local_ipk_is_native_and_contains_valid_payload_and_dependencies(self):
        for tool in ('stat','base64','sha256sum','head','readlink','mktemp'):
            self.assertIn('coreutils-'+tool,p.dependencies())
        package = p.pack_ipk(self.root / "test.ipk")
        result = p.verify_package(package)
        self.assertTrue(result["verified"])
        self.assertGreater(result["bytes"], 10000)
        with tarfile.open(package, "r:gz") as outer:
            inner = outer.extractfile("./data.tar.gz").read()
        with tarfile.open(fileobj=io.BytesIO(inner), mode="r:gz") as archive:
            # opkg does not create arbitrary missing parent directories when
            # extracting a file; a package needs explicit directory entries.
            self.assertTrue(archive.getmember("./usr/lib/owrt-remote").isdir())
        content = p.ipk_contents(package)
        self.assertEqual(content["data"]["etc/config/owrtremote"][1:], (0o600, 0, 0))
        for name in p.EXECUTABLES:
            self.assertEqual(content["data"][name][1], 0o755, name)
        self.assertIn(b"package.sh configure", content["control"]["postinst-pkg"][0])

    def test_package_bytes_are_reproducible(self):
        self.assertEqual(p.pack_ipk(self.root / "one.ipk").read_bytes(), p.pack_ipk(self.root / "two.ipk").read_bytes())

    def test_package_rejects_missing_files_or_changed_modes(self):
        files = {name: (data, mode, 0, 0) for name, (data, mode) in p.payload().items()}
        files.pop("usr/sbin/owrt-remote")
        with self.assertRaisesRegex(ValueError, "missing"):
            p.validate_payload(files)
        files["usr/sbin/owrt-remote"] = (b"bad replacement", 0o644, 0, 0)
        with self.assertRaisesRegex(ValueError, "mismatch"):
            p.validate_payload(files)

    def test_source_version_matches_router_titles(self):
        version, release = p.versions()
        for name in ("www/cgi-bin/owrt-remote", "www/luci-static/resources/view/owrt_remote.js"):
            text = (ROOT / "files" / name).read_text(encoding="utf-8")
            self.assertIn("OWRT Hub v" + version, text)
        menu = json.loads((ROOT / 'files/usr/share/luci/menu.d/luci-app-owrt-remote.json').read_text(encoding='utf-8'))
        self.assertEqual(menu['admin/services/owrt-remote']['title'], 'OWRT Hub')
        hub_source = (ROOT / 'vps/owrt-remote-hub.py').read_text(encoding='utf-8')
        self.assertEqual(re.search(r'^HUB_PACKAGE_RELEASE = ([0-9]+)$', hub_source, re.M)[1], release)
        self.assertEqual(re.search(r'appBannerVersion[^>]*>v([0-9]+)', hub_source)[1], version)

    def test_package_revision_has_its_own_tag_without_renaming_the_panel(self):
        for values, expected in [(('122','1'),'v122'), (('122','2'),'v122-r2'), (('123','1'),'v123')]:
            with self.subTest(values=values), mock.patch.object(p,'versions',return_value=values):
                self.assertEqual(p.release_tag(), expected)

    def test_previous_package_uses_official_api_digest_without_checksum_asset(self):
        filename = 'luci-app-owrt-remote_122-r1_openwrt-25.12_noarch.apk'
        url = 'https://github.com/kzolotarev95/luci-app-owrt-remote/releases/download/v122/' + filename
        asset = {'name':filename,'browser_download_url':url,'digest':'sha256:'+'a'*64,'size':83000}
        data = p.json.dumps({'assets':[asset]}).encode()
        with mock.patch.object(p.urllib.request,'urlopen',return_value=io.BytesIO(data)):
            self.assertEqual(p.release_asset('v122',filename),(url,'a'*64))
        for change in ({'digest':None},{'browser_download_url':'https://other.example/package.apk'}):
            invalid = dict(asset,**change)
            with mock.patch.object(p.urllib.request,'urlopen',return_value=io.BytesIO(p.json.dumps({'assets':[invalid]}).encode())):
                with self.assertRaises(ValueError):p.release_asset('v122',filename)

    def test_package_scripts_defer_procd_lifecycle_to_openwrt_for_apk_and_ipk(self):
        script = p.package_hook("postinst")
        self.assertNotIn("configure ]", script)
        self.assertIn("IPKG_INSTROOT", script)
        self.assertNotIn("/etc/init.d/owrt-remote restart", script)
        for script in p.native_wrappers().values():
            result = subprocess.run([SH, "-n"], input=script, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    def target_setup(self, existing=False, rpcd_fails=False):
        target = self.root / "target"
        target.mkdir()
        for folder in ("etc/config", "etc/owrt-remote", "etc/init.d", "tmp/luci-modulecache", "usr/lib/owrt-remote"):
            (target / folder).mkdir(parents=True, exist_ok=True)
        config = target / "etc/config/owrtremote"
        config.write_text("config remote 'main'\n option router_name 'Keep name'\n option hub_token 'test-secret'\n")
        key = target / "etc/owrt-remote/web.key"
        if existing:
            key.write_text("existing-private-key\n")
        rpcd = target / "etc/init.d/rpcd"
        rpcd.write_text("#!/bin/sh\nexit " + ("9" if rpcd_fails else "0") + "\n", newline="\n")
        rpcd.chmod(0o755)
        (target / "usr/lib/owrt-remote/retire-logs.sh").write_bytes((p.ROOT / "files/usr/lib/owrt-remote/retire-logs.sh").read_bytes())
        helper = (p.RECIPE / "root/usr/lib/owrt-remote/package.sh").read_text()
        # Redirect target paths in the harness. The production hook never
        # honors arbitrary ROOT/host variables supplied to a package manager.
        # One pass is essential on Linux: a temporary target itself starts
        # with /tmp/, so sequential replacements would rewrite inserted paths.
        helper = re.sub(r"/(?:etc|tmp|usr)/", lambda match: target.as_posix() + match.group(0), helper)
        result = subprocess.run([SH, "-s", "--", "configure"], input=helper, capture_output=True, text=True, env={**self.env,"OWRT_REMOTE_RETIRE_ROOT":("/"+target.drive[0].lower()+target.as_posix()[2:] if os.name=="nt" else target.as_posix())})
        return result, key, config

    def test_target_setup_creates_private_key_and_preserves_uci(self):
        result, key, config = self.target_setup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(key.read_text(), r"^[0-9a-f]{64}\n$")
        self.assertIn("test-secret", config.read_text())
        self.assertNotIn("test-secret", result.stdout + result.stderr)
        self.assertNotIn(key.read_text().strip(), result.stdout + result.stderr)

    def test_target_setup_keeps_existing_panel_key(self):
        result, key, _ = self.target_setup(existing=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(key.read_text(), "existing-private-key\n")

    def test_target_setup_reports_rpcd_failure(self):
        result, _, _ = self.target_setup(rpcd_fails=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("rpcd reload failed", result.stderr)

    def test_sdk_discovery_handles_xz_and_zstd_without_guessed_filename(self):
        for ext in ("xz", "zst"):
            name = f"openwrt-sdk-24.10.8-x86-64_gcc-13.3.0_musl.Linux-x86_64.tar.{ext}"
            self.assertEqual(p.sdk_name(f'<a href="{name}">SDK</a>'), name)
        with self.assertRaises(ValueError):
            p.sdk_name('<a href="../../malicious.tar.zst">wrong</a>')

    def test_checksum_requires_exact_sdk_and_valid_digest(self):
        digest = "a" * 64
        self.assertEqual(p.checksum(digest + " *sdk.tar.xz\n", "sdk.tar.xz"), digest)
        for text in ("bad *sdk.tar.xz\n", digest + " *other-sdk.tar.xz\n", ""):
            with self.assertRaises(ValueError):
                p.checksum(text, "sdk.tar.xz")

    def test_latest_release_is_numeric_and_ignores_prereleases(self):
        html = ''.join(f'<a href="{v}/">link</a>' for v in ("24.10.9", "24.10.10", "24.10.11-rc1", "25.12.6"))
        self.assertEqual(p.latest_release("24.10", html), "24.10.10")

    def test_matrix_has_all_requested_architectures_and_one_publication_per_series(self):
        builds = p.matrix(baseline=True)["include"]
        self.assertEqual(len(builds), 30)
        self.assertEqual(sum(bool(x.get("publish")) for x in builds), 3)
        self.assertEqual({x["format"] for x in builds}, {"ipk", "apk"})
        self.assertTrue({"mips64", "mipsel_24kc", "aarch64_generic", "x86_64"} <= {x["id"] for x in builds})

    def test_corrupt_sdk_download_never_replaces_existing_cache(self):
        destination = self.root / "sdk.tar.xz"
        destination.write_bytes(b"previous download")
        with mock.patch.object(p.urllib.request, "urlopen", side_effect=lambda *a, **k: io.BytesIO(b"corrupt")), mock.patch.object(p.time, "sleep"):
            with self.assertRaisesRegex(ValueError, "SHA256 mismatch"):
                p.download("https://downloads.openwrt.org/example", destination, "a" * 64)
        self.assertEqual(destination.read_bytes(), b"previous download")
        self.assertFalse(destination.with_name(destination.name + ".partial").exists())

    def test_verified_sdk_cache_needs_no_network(self):
        destination = self.root / "sdk.tar.xz"
        destination.write_bytes(b"verified SDK archive")
        with mock.patch.object(p.urllib.request, "urlopen") as network:
            p.download("https://downloads.openwrt.org/example", destination, p.sha256(destination))
        network.assert_not_called()

    def test_invalid_sdk_cache_is_replaced_only_by_verified_download(self):
        destination = self.root / "sdk.tar.xz"
        destination.write_bytes(b"invalid cache")
        expected = self.root / "expected.tar.xz"
        expected.write_bytes(b"verified SDK archive")
        with mock.patch.object(p.urllib.request, "urlopen", return_value=io.BytesIO(expected.read_bytes())) as network:
            p.download("https://downloads.openwrt.org/example", destination, p.sha256(expected))
        network.assert_called_once()
        self.assertEqual(destination.read_bytes(), expected.read_bytes())
        self.assertFalse(destination.with_name(destination.name + ".partial").exists())

    def test_interrupted_sdk_download_resumes_only_with_matching_content_range(self):
        class Interrupted(io.BytesIO):
            status = 200
            headers = {"Content-Length": "12"}

            def read(self, size=-1):
                data = super().read(size)
                if not data:
                    raise TimeoutError("network interrupted")
                return data

        class Remaining(io.BytesIO):
            status = 206
            headers = {"Content-Range": "bytes 5-11/12"}

        destination = self.root / "sdk.tar.xz"
        destination.write_bytes(b"working old archive")
        expected = self.root / "expected"
        expected.write_bytes(b"first second")
        seen = []

        def network(request, **kwargs):
            self.assertEqual(destination.read_bytes(), b"working old archive")
            seen.append(request.get_header("Range"))
            return Interrupted(b"first") if len(seen) == 1 else Remaining(b" second")

        with mock.patch.object(p.urllib.request, "urlopen", side_effect=network), mock.patch.object(p.time, "sleep"):
            p.download("https://downloads.openwrt.org/example", destination, p.sha256(expected))
        self.assertEqual(seen, [None, "bytes=5-"])
        self.assertEqual(destination.read_bytes(), expected.read_bytes())

    def test_download_ignoring_range_restarts_without_appending(self):
        destination = self.root / "sdk.tar.xz"
        destination.with_name(destination.name + ".partial").write_bytes(b"first")
        expected = self.root / "expected"
        expected.write_bytes(b"first second")
        with mock.patch.object(p.urllib.request, "urlopen", return_value=io.BytesIO(expected.read_bytes())) as network:
            p.download("https://downloads.openwrt.org/example", destination, p.sha256(expected))
        self.assertEqual(network.call_args.args[0].get_header("Range"), "bytes=5-")
        self.assertEqual(destination.read_bytes(), expected.read_bytes())

    def test_download_rejects_mismatched_range_without_replacing_working_file(self):
        class WrongRange(io.BytesIO):
            status = 206
            headers = {"Content-Range": "bytes 4-11/12"}

        destination = self.root / "sdk.tar.xz"
        destination.write_bytes(b"working old archive")
        destination.with_name(destination.name + ".partial").write_bytes(b"first")
        with mock.patch.object(p.urllib.request, "urlopen", side_effect=lambda *a, **k: WrongRange(b" second")), mock.patch.object(p.time, "sleep"):
            with self.assertRaises(ValueError):
                p.download("https://downloads.openwrt.org/example", destination, "a" * 64)
        self.assertEqual(destination.read_bytes(), b"working old archive")
        self.assertFalse(destination.with_name(destination.name + ".partial").exists())

    def test_sdk_download_recovers_after_real_http_connection_closes_early(self):
        body = b"first second"
        destination, expected = self.root / "sdk.tar.xz", self.root / "expected"
        destination.write_bytes(b"working old archive")
        expected.write_bytes(body)
        requests, working_copies = [], []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                requests.append(self.headers.get("Range"))
                working_copies.append(destination.read_bytes())
                if len(requests) == 1:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body[:5])
                    self.close_connection = True
                else:
                    self.send_response(206)
                    self.send_header("Content-Range", "bytes 5-11/12")
                    self.send_header("Content-Length", "7")
                    self.end_headers()
                    self.wfile.write(body[5:])

        with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                with mock.patch.object(p.time, "sleep"):
                    p.download(f"http://127.0.0.1:{server.server_port}/sdk.tar.xz", destination, p.sha256(expected))
            finally:
                server.shutdown()
                worker.join(timeout=5)
        self.assertEqual(requests, [None, "bytes=5-"])
        self.assertEqual(working_copies, [b"working old archive"] * 2)
        self.assertEqual(destination.read_bytes(), body)

    def test_openwrt_disk_image_accepts_fwtool_footer_and_rejects_truncation(self):
        source, destination = self.root / "image.gz", self.root / "image.raw"
        body = b"OpenWrt disk sectors" * 10000
        source.write_bytes(gzip.compress(body) + b'# fwtool image metadata')
        p.unpack_image(source, destination)
        self.assertEqual(destination.read_bytes(), body)
        source.write_bytes(gzip.compress(body)[:-5])
        with self.assertRaisesRegex(ValueError, "truncated"):
            p.unpack_image(source, destination)


if __name__ == "__main__":
    unittest.main()

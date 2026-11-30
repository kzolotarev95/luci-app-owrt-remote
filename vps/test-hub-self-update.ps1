param(
    [Parameter(Mandatory = $true)][ValidateNotNullOrEmpty()][string]$Vps,
    [ValidateSet('Verify','Prepare','Retest','Status','Restore')][string]$Action = 'Verify',
    [switch]$PrepareOnly
)
$ErrorActionPreference = 'Stop'
if ($Action -notin @('Verify','Status')) {
    throw 'Unsigned test builds and arbitrary backup restoration are retired. Run tests/test_security_revision.py locally, or use -Action Verify to inspect the installed signed release.'
}
$RemoteTool = @'
import importlib.util
import hashlib
import json
from pathlib import Path
import urllib.request

def verify_installed(root=Path('/opt/owrt-remote'), state=Path('/var/lib/owrt-remote/panel-update')):
    spec = importlib.util.spec_from_file_location('installed_release_verifier', root / 'hub_release.py')
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    info = verifier.verify((state / 'release.json').read_bytes(), (state / 'release.sig').read_bytes(), root / 'update-public-key.pem')
    verifier.verify_files(info, {name: (root / name).read_bytes() for name in verifier.FILES})
    trust = json.loads((state / 'trusted-release.json').read_text())
    if (trust['sequence'] != info['sequence']
            or trust['manifest_sha256'] != hashlib.sha256((state / 'release.json').read_bytes()).hexdigest()):
        raise ValueError('Installed release does not match the trusted sequence or manifest')
    with urllib.request.urlopen('http://127.0.0.1:8088/health?panel-update=1', timeout=5) as response:
        health = json.loads(response.read(4096))
    if not health.get('ok') or health.get('revision') != info['files']['owrt-remote-hub.py']['sha256']:
        raise ValueError('Running Hub does not match the verified installed release')
    print('SIGNED_HUB_INSTALLED_OK sequence=' + str(info['sequence']))

if __name__ == '__main__':
    verify_installed()
'@
if ($PrepareOnly) {
    Write-Output $RemoteTool
    exit 0
}
$RemoteTool | ssh $Vps 'python3 -'
if ($LASTEXITCODE -ne 0) { throw 'Installed signed release was not confirmed. No files were changed.' }

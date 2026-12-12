"""Build the narrowly patched MFAAvalonia core from hash-pinned upstream source."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import shutil
import urllib.request
import zipfile
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
REVISION = '4f11c8122de4f43eafc818a368c9956e3b06249c'  # v2.16.1
SOURCE_SHA256 = '087ff4dde522feebaf20e6946392d9f2179d8507aebf12bb2c2f5371885c5e50'


def verify_runtime_pin(project, version):
    references = ET.parse(project).getroot().iter('PackageReference')
    native_versions = [ref.attrib.get('Version') for ref in references
                       if ref.attrib.get('Include') == 'Maa.Framework.Runtimes']
    if native_versions != [version]:
        raise ValueError(f'UI native MaaFramework pin {native_versions} differs from release {version}')


def build_ui():
    cache = ROOT / 'deps/release-cache'
    cache.mkdir(parents=True, exist_ok=True)
    archive = cache / 'mfaa-source.zip'
    if not archive.exists():
        urllib.request.urlretrieve(
            f'https://codeload.github.com/MaaXYZ/MFAAvalonia/zip/{REVISION}', archive)
    if hashlib.sha256(archive.read_bytes()).hexdigest() != SOURCE_SHA256:
        raise ValueError('MFAAvalonia source checksum mismatch')
    # Re-extract pristine source each time, so patches never accumulate.
    with zipfile.ZipFile(archive) as source:
        source.extractall(cache / 'ui-source')
    source_dir = cache / 'ui-source' / f'MFAAvalonia-{REVISION}'
    for patch in sorted((ROOT / 'tools/patches').glob('mfaa-*.patch')):
        # Normalize patch bytes even when a Windows editor has used CRLF.
        patch_bytes = patch.read_text(encoding='utf-8').encode('utf-8')
        subprocess.run(['git', 'apply', '--check', '-'], input=patch_bytes, cwd=source_dir, check=True)
        subprocess.run(['git', 'apply', '-'], input=patch_bytes, cwd=source_dir, check=True)
    version = json.loads((ROOT / 'tools/release-inputs.json').read_text(encoding='utf-8'))['maafw']['version']
    verify_runtime_pin(source_dir / 'MFAAvalonia/MFAAvalonia.csproj', version)
    output = cache / 'ui-build'
    shutil.copy2(ROOT / 'tools/MaaBanGUpdate.cs', source_dir / 'MFAAvalonia/Helper/MaaBanGUpdate.cs')
    shutil.copy2(ROOT / 'tools/MaaBanGDownload.cs', source_dir / 'MFAAvalonia/Helper/MaaBanGDownload.cs')
    shutil.copy2(ROOT / 'tools/MaaBanGSongCatalog.cs', source_dir / 'MFAAvalonia/Helper/MaaBanGSongCatalog.cs')
    for filename in ('MaaBanGBestdori.cs', 'MaaBanGBestdoriRunner.cs', 'MaaBanGWakeup.cs', 'MaaBanGPathPicker.cs', 'MaaBanGExit.cs'):
        shutil.copy2(ROOT / 'tools' / filename, source_dir / 'MFAAvalonia/Helper' / filename)
    dotnet = os.environ.get('MAABANG_DOTNET', 'dotnet')
    subprocess.run([dotnet, 'build', str(source_dir / 'MFAAvalonia/MFAAvalonia.csproj'),
                    '-c', 'Release', '-r', 'win-x64', '-o', str(output),
                    '-p:InformationalVersion=2.16.1-maabang'], check=True)
    core = output / 'MFAAvalonia.Core.dll'
    if not core.is_file():
        raise FileNotFoundError(core)
    return core


if __name__ == '__main__':
    print(build_ui())

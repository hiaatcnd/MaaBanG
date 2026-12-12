"""Verify the MFAAvalonia resumable parallel download patch and wakeup cwd isolation."""
from pathlib import Path
import subprocess
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
PACKAGE_PATCH = ROOT / 'tools/patches/mfaa-package-update.patch'
DOWNLOAD_PATCH = ROOT / 'tools/patches/mfaa-resumable-download.patch'
DOWNLOAD_HELPER = ROOT / 'tools/MaaBanGDownload.cs'
WAKEUP_HELPER = ROOT / 'tools/MaaBanGWakeup.cs'
BUILD_UI = ROOT / 'tools/build_ui.py'
INSTALL_PY = ROOT / 'tools/install.py'
ARCHIVE_PATH = ROOT / 'deps/release-cache/mfaa-source.zip'
REVISION = '4f11c8122de4f43eafc818a368c9956e3b06249c'


class ResumableDownloadPatchTests(unittest.TestCase):
    def _apply_patches_to_version_checker(self) -> str:
        self.assertTrue(DOWNLOAD_PATCH.is_file(), f'missing patch: {DOWNLOAD_PATCH}')
        if not ARCHIVE_PATH.is_file():
            self.skipTest('MFAAvalonia upstream source archive is not present in this environment')
        with tempfile.TemporaryDirectory() as tmp:
            with zipfile.ZipFile(ARCHIVE_PATH) as zf:
                for member in (
                    f'MFAAvalonia-{REVISION}/MFAAvalonia/Helper/VersionChecker.cs',
                    f'MFAAvalonia-{REVISION}/MFAAvalonia/ViewModels/UsersControls/Settings/VersionUpdateSettingsUserControlModel.cs',
                    f'MFAAvalonia-{REVISION}/MFAAvalonia/Helper/Instances.cs',
                    f'MFAAvalonia-{REVISION}/MFAAvalonia/Views/UserControls/Settings/VersionUpdateSettingsUserControl.axaml',
                ):
                    zf.extract(member, tmp)
            src = Path(tmp) / f'MFAAvalonia-{REVISION}'
            for patch_path in (PACKAGE_PATCH, DOWNLOAD_PATCH):
                patch_bytes = patch_path.read_text(encoding='utf-8').encode('utf-8')
                subprocess.run(['git', 'apply', '--check', '-'], input=patch_bytes, cwd=src, check=True)
                subprocess.run(['git', 'apply', '-'], input=patch_bytes, cwd=src, check=True)
            return (src / 'MFAAvalonia/Helper/VersionChecker.cs').read_text(encoding='utf-8')

    def test_download_helper_wired_in_build_and_install(self):
        self.assertTrue(DOWNLOAD_HELPER.is_file())
        self.assertIn('MaaBanGDownload.cs', BUILD_UI.read_text(encoding='utf-8'))
        self.assertIn('MaaBanGDownload.cs', INSTALL_PY.read_text(encoding='utf-8'))

    def test_wakeup_lifecycle_host_uses_user_data_root_as_cwd(self):
        text = WAKEUP_HELPER.read_text(encoding='utf-8')
        self.assertIn('WorkingDirectory = AppPaths.UserDataRoot', text)
        self.assertNotIn('WorkingDirectory = AppPaths.DataRoot', text)

    def test_download_helper_invariants(self):
        text = DOWNLOAD_HELPER.read_text(encoding='utf-8')
        self.assertIn('using var refreshLock = new SemaphoreSlim(1, 1);', text)
        self.assertIn('Environment.TickCount64', text)
        self.assertIn('await refreshLock.WaitAsync(ct);', text)
        self.assertIn('await ProbeWithRetryAsync(httpClient, originalUrl, ct);', text)
        self.assertIn('contentRange.To != chunkEnd', text)
        self.assertIn('保存断点续传进度失败（不影响当前下载）', text)

    def test_patch_file_invariants(self):
        patch = DOWNLOAD_PATCH.read_text(encoding='utf-8')
        self.assertIn('--- a/MFAAvalonia/Helper/VersionChecker.cs', patch)
        self.assertIn('+++ b/MFAAvalonia/Helper/VersionChecker.cs', patch)
        self.assertIn('MaaBanGDownload.DownloadFileAsync(', patch)
        self.assertIn('var reuseVerifiedDownload =', patch)
        self.assertIn('下载未完成，准备续传重试', patch)

    def test_patch_applies_on_top_of_package_update_patch(self):
        text = self._apply_patches_to_version_checker()
        self.assertIn('MaaBanGDownload.DownloadFileAsync(', text)
        self.assertIn('var reuseVerifiedDownload =', text)
        self.assertIn('下载未完成，准备续传重试', text)


if __name__ == '__main__':
    unittest.main()

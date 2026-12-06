"""Verify the MFAAvalonia AgentHelper disposal leak patch."""
from pathlib import Path
import subprocess
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
PATCH_PATH = ROOT / 'tools/patches/mfaa-agent-dispose-leak.patch'
ARCHIVE_PATH = ROOT / 'deps/release-cache/mfaa-source.zip'
REVISION = '4f11c8122de4f43eafc818a368c9956e3b06249c'


class AgentDisposePatchTests(unittest.TestCase):
    def _apply_patch_to_agent_helper(self) -> str:
        self.assertTrue(PATCH_PATH.is_file(), f'missing patch: {PATCH_PATH}')
        if ARCHIVE_PATH.is_file():
            with tempfile.TemporaryDirectory() as tmp:
                with zipfile.ZipFile(ARCHIVE_PATH) as zf:
                    zf.extract(
                        f'MFAAvalonia-{REVISION}/MFAAvalonia/Extensions/MaaFW/AgentHelper.cs',
                        tmp,
                    )
                src = Path(tmp) / f'MFAAvalonia-{REVISION}'
                patch_bytes = PATCH_PATH.read_text(encoding='utf-8').encode('utf-8')
                subprocess.run(['git', 'apply', '--check', '-'], input=patch_bytes, cwd=src, check=True)
                subprocess.run(['git', 'apply', '-'], input=patch_bytes, cwd=src, check=True)
                return (src / 'MFAAvalonia/Extensions/MaaFW/AgentHelper.cs').read_text(encoding='utf-8')

        source_dir = ROOT / 'deps/MFAAvalonia-source'
        if source_dir.is_dir():
            with tempfile.TemporaryDirectory() as tmp:
                dst = Path(tmp) / 'MFAAvalonia/Extensions/MaaFW/AgentHelper.cs'
                dst.parent.mkdir(parents=True)
                dst.write_bytes((source_dir / 'MFAAvalonia/Extensions/MaaFW/AgentHelper.cs').read_bytes())
                patch_bytes = PATCH_PATH.read_text(encoding='utf-8').encode('utf-8')
                subprocess.run(['git', 'apply', '--check', '-'], input=patch_bytes, cwd=tmp, check=True)
                subprocess.run(['git', 'apply', '-'], input=patch_bytes, cwd=tmp, check=True)
                return dst.read_text(encoding='utf-8')

        self.skipTest('MFAAvalonia upstream source archive is not present in this environment')

    def test_patch_file_enforces_safe_disposal_invariants(self):
        patch = PATCH_PATH.read_text(encoding='utf-8')
        self.assertIn('--- a/MFAAvalonia/Extensions/MaaFW/AgentHelper.cs', patch)
        self.assertIn('+++ b/MFAAvalonia/Extensions/MaaFW/AgentHelper.cs', patch)
        self.assertIn('+            DisposeAgentClient(agentClient);', patch)
        self.assertIn('+                TryDisposeOwnedHandle(controller, "MaaController");', patch)
        self.assertIn('+                TryDisposeOwnedHandle(resource, "MaaResource");', patch)
        self.assertIn('+                        if (ctx.Client == null)', patch)
        self.assertLess(
            patch.index('+            DisposeAgentClient(agentClient);'),
            patch.index('+                try { agentProcess.Dispose(); }'),
        )

    def test_kill_single_agent_disposes_client_before_process(self):
        text = self._apply_patch_to_agent_helper()
        start = text.index('public static bool KillSingleAgent(')
        end = text.index('public static void StopAllReadStreams(', start)
        body = text[start:end]

        client_dispose_idx = body.index('DisposeAgentClient(agentClient);')
        process_dispose_idx = body.index('agentProcess.Dispose();')
        self.assertLess(
            client_dispose_idx,
            process_dispose_idx,
            'AgentClient must be disposed before agentProcess so MaaAgentClient does not read HasExited on a disposed Process.',
        )

    def test_dispose_maa_tasker_has_controller_and_resource_fallback(self):
        text = self._apply_patch_to_agent_helper()
        start = text.index('private static void DisposeMaaTasker(')
        end = text.index('private static void DisposeAgentClient(', start)
        body = text[start:end]

        self.assertIn('disposeOptions = maaTasker.DisposeOptions;', body)
        self.assertIn('controller = maaTasker.Controller;', body)
        self.assertIn('resource = maaTasker.Resource;', body)
        self.assertIn('finally', body)
        self.assertIn('TryDisposeOwnedHandle(controller, "MaaController");', body)
        self.assertIn('TryDisposeOwnedHandle(resource, "MaaResource");', body)

    def test_retry_loop_does_not_dispose_client_owned_process(self):
        text = self._apply_patch_to_agent_helper()
        start = text.index('if (retryCount > 0)')
        end = text.index('linkStartSuccess = ctx.Client.LinkStart(method, token);', start)
        body = text[start:end]

        self.assertNotIn('ctx.Process.Dispose();', body)
        self.assertIn('if (ctx.Client == null)', body)
        self.assertIn('retryProcess.Dispose();', body)


if __name__ == '__main__':
    unittest.main()

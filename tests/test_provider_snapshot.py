import importlib
from importlib import util
from pathlib import Path
import shutil
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = util.spec_from_file_location("verify_providers", ROOT / "scripts/verify_providers.py")
verifier = util.module_from_spec(spec)
spec.loader.exec_module(verifier)


class ProviderSnapshotTests(unittest.TestCase):
    def test_existing_imports_share_provider_classes_and_state(self):
        for name in ("catalog", "federation", "sources"):
            public = importlib.import_module("hyphy_curator." + name)
            bundled = importlib.import_module("hyphy_curator._vendor.hyphy_providers." + name)
            self.assertIs(public, bundled)
        from hyphy_curator.catalog import Recording
        from hyphy_curator.curation import Recording as PlannerRecording
        self.assertIs(Recording, PlannerRecording)

    def test_modified_notice_and_extra_source_fail_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            vendor = Path(tmp) / "_vendor"
            shutil.copytree(verifier.VENDOR, vendor, ignore=shutil.ignore_patterns("__pycache__"))
            verifier.verify(vendor)
            extra = vendor / "hyphy_providers/unapproved.py"
            extra.touch()
            with self.assertRaisesRegex(ValueError, "Unexpected entries"):
                verifier.verify(vendor)
            extra.unlink()
            (vendor / "hyphy_providers/LICENSE-curator").write_text("changed")
            with self.assertRaisesRegex(ValueError, "digest mismatch"):
                verifier.verify(vendor)

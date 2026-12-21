"""Exercise the notebook's actual source cell without network or Colab access."""

import hashlib
import io
import json
import sys
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from zipfile import ZipFile


NOTEBOOK = Path(__file__).resolve().parents[1] / "notebooks" / "synthetic_vcf_trial.ipynb"
NAME = "variant-copilot-colab-source.zip"
URL = ("https://raw.githubusercontent.com/Janiswhj/Variant-Copilot-Public/"
       "848cd822388c61103c3d9aa0dadc17227fea039e/notebooks/" + NAME)
SHA = "7e32ca479b060e9b3a6020b25bf2c203002da4aa5115fbf5acae8fd9ff786f02"
MEMBERS = ("Full ACMG Classification Engine.py", "acmg_io.py", "acmg_sources.py",
           "schema.sql.py", "requirements.txt", "LICENSE", "THIRD_PARTY_NOTICES.md")


def fixture(members=MEMBERS):
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as archive:
        for member in members:
            archive.writestr(member, b"synthetic")
    return buffer.getvalue()


class ColabSourceTests(unittest.TestCase):
    def setUp(self):
        self.cells = json.loads(NOTEBOOK.read_bytes())["cells"]
        self.cell = "".join(next(c["source"] for c in self.cells if c["id"] == "load-source"))
        self.data = fixture()
        self.upload = Mock(return_value={NAME: self.data})
        self.state = {}

    def run_cell(self, response, pinned=None):
        # Substitute only the two fixture pins. Exercise the real hashing and extraction.
        data = self.data if pinned is None else pinned
        code = self.cell
        if hashlib.sha256(data).hexdigest() != SHA:
            code = code.replace(SHA, hashlib.sha256(data).hexdigest())
            code = code.replace("expected_bytes = 31275", "expected_bytes = " + str(len(data)))
        colab = Mock()
        colab.files.upload = self.upload
        with patch.dict(sys.modules, {"google.colab": colab}), \
                patch.object(urllib.request, "urlopen") as download, patch("builtins.print"):
            if isinstance(response, Exception):
                download.side_effect = response
            else:
                download.return_value = io.BytesIO(response)
            try:
                exec(compile(code, str(NOTEBOOK), "exec"), self.state)
            finally:
                if "trial_workspace" in self.state:
                    self.addCleanup(self.state["trial_workspace"].cleanup)
            download.assert_called_once_with(URL, timeout=15)

    def test_trial_starts_without_saved_results(self):
        for cell in self.cells:
            if cell["cell_type"] == "code":
                self.assertEqual(cell["outputs"], [])
                self.assertIsNone(cell["execution_count"])

    def test_badge_and_fallback_use_the_same_distribution(self):
        repo = "Janiswhj/Variant-Copilot-Public"
        revision = URL.split("/")[-3]
        self.assertRegex(revision, r"^[0-9a-f]{40}$")
        fallback = f"https://github.com/{repo}/blob/{revision}/notebooks/{NAME}"
        guide = (NOTEBOOK.parents[1] / "README.md").read_text(encoding="utf-8")
        self.assertIn(f"https://colab.research.google.com/github/{repo}/blob/main/notebooks/{NOTEBOOK.name}", guide)
        self.assertIn(fallback, guide)
        self.assertIn(fallback, "".join(next(c["source"] for c in self.cells if c["id"] == "setup")))

    def test_download(self):
        self.run_cell(self.data)
        self.upload.assert_not_called()
        self.assertEqual({p.name for p in self.state["source_dir"].iterdir()}, set(MEMBERS))

    def test_private_repository_and_timeout(self):
        for error in (HTTPError(URL, 404, "private", {}, None), TimeoutError()):
            with self.subTest(error=error):
                self.upload.reset_mock()
                self.run_cell(error)
                self.upload.assert_called_once_with()
                self.assertEqual((self.state["source_dir"] / "LICENSE").read_bytes(), b"synthetic")

    def test_invalid_download_stops_without_fallback(self):
        for data in (self.data[:-1], self.data + b"x", b"X" + self.data[1:]):
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                self.run_cell(data)
            self.assertNotIn("trial_workspace", self.state)
        self.upload.assert_not_called()

    def test_invalid_uploads(self):
        for selection in ({}, {"wrong.zip": self.data}, {NAME: self.data, "extra": b""},
                          {NAME: b"X" + self.data[1:]}):
            self.upload.return_value = selection
            with self.assertRaises(ValueError):
                self.run_cell(TimeoutError())
            self.assertNotIn("trial_workspace", self.state)

    def test_unexpected_member_even_with_matching_digest(self):
        data = fixture(MEMBERS + ("../unexpected",))
        with self.assertRaisesRegex(ValueError, "unexpected files"):
            self.run_cell(data, pinned=data)
        self.assertIsNone(self.state["source_dir"])
        self.assertEqual(list(self.state["staging_dir"].iterdir()), [])

    def test_exact_bundle_and_members(self):
        root = NOTEBOOK.parents[1]
        data = NOTEBOOK.with_name(NAME).read_bytes()
        self.assertEqual(hashlib.sha256(data).hexdigest(), SHA)
        self.run_cell(data, pinned=data)
        self.upload.assert_not_called()
        for member in MEMBERS:
            self.assertEqual((self.state["source_dir"] / member).read_bytes(),
                             (root / member).read_bytes())

    def test_synthetic_notebook_replay(self):
        from contextlib import redirect_stdout
        import subprocess

        data = NOTEBOOK.with_name(NAME).read_bytes()
        self.upload.return_value = {NAME: data}
        self.run_cell(TimeoutError(), pinned=data)
        self.upload.assert_called_once_with()
        self.state.update(sys=sys, subprocess=subprocess)
        output = io.StringIO()
        with redirect_stdout(output):
            for cell_id in ("prepared-vcf", "check-and-replay"):
                cell = next(c for c in self.cells if c["id"] == cell_id)
                exec(compile("".join(cell["source"]), str(NOTEBOOK), "exec"), self.state)
        lines = output.getvalue().splitlines()
        self.assertEqual(json.loads(lines[0])["processed"], 2)
        self.assertEqual(json.loads(lines[0])["rejected"], 0)
        self.assertEqual(lines[1:], [
            "GRCh38:1:123:A:G  Uncertain Significance (VUS)  replay MATCH",
            "GRCh38:1:456:C:T  Benign  replay MATCH",
        ])

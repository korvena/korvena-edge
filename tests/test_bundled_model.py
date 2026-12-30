import os
import tempfile
import unittest
from unittest import mock

from korvena_edge import local


class BundledModel(unittest.TestCase):
    def make(self, files):
        root = tempfile.mkdtemp()
        os.makedirs(os.path.join(root, "device"))
        os.makedirs(os.path.join(root, "model"))
        for f in files:
            open(os.path.join(root, "model", f), "w").close()
        return os.path.join(root, "device", "device.json"), os.path.join(root, "model")

    def test_found_only_with_both_files(self):
        dev, d = self.make(["model.gguf", "Modelfile"])
        self.assertEqual(local.bundled_model(dev), d)
        dev, _ = self.make(["model.gguf"])
        self.assertIsNone(local.bundled_model(dev))

    def test_load_runs_ollama_create_in_model_dir(self):
        dev, d = self.make(["model.gguf", "Modelfile"])
        with mock.patch.object(local.shutil, "which", return_value="/usr/bin/ollama"), \
             mock.patch.object(local.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            self.assertTrue(local.load_bundled("korvena-ft-x", dev))
        run.assert_called_once_with(["ollama", "create", "korvena-ft-x", "-f", "Modelfile"], cwd=d)

    def test_no_bundle_falls_through_to_download(self):
        dev, _ = self.make([])
        with mock.patch.object(local.subprocess, "run") as run:
            self.assertFalse(local.load_bundled("qwen3.5:2b", dev))
        run.assert_not_called()

    def test_failed_create_is_reported(self):
        dev, _ = self.make(["model.gguf", "Modelfile"])
        with mock.patch.object(local.shutil, "which", return_value="/usr/bin/ollama"), \
             mock.patch.object(local.subprocess, "run", return_value=mock.Mock(returncode=1)):
            self.assertFalse(local.load_bundled("korvena-ft-x", dev))


if __name__ == "__main__":
    unittest.main()

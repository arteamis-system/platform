import hashlib
import io
import pathlib
import runpy
import tarfile
import tempfile
import unittest
from unittest.mock import patch


class RestoreTests(unittest.TestCase):
    def test_fetches_current_etag_and_discards_partial_archive_after_failed_download(self):
        restore = runpy.run_path(str(pathlib.Path(__file__).with_name("r2-cache.py")))["restore"]
        payload = b"cached object"
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            member = tarfile.TarInfo("object")
            member.size = len(payload)
            archive.addfile(member, io.BytesIO(payload))
        snapshot = buffer.getvalue()
        checksum = hashlib.sha256(snapshot).hexdigest()
        etags = iter(('"previous"', '"latest"'))
        attempts = []

        def storage(_settings, command, *options, **_kwargs):
            if command == "head-object":
                return {"ContentLength": len(snapshot), "ETag": next(etags)}
            output = pathlib.Path(options[-1])
            self.assertFalse(output.exists())
            self.assertEqual(options[-3], "--if-match")
            attempts.append(options[-2])
            if len(attempts) == 1:
                output.write_bytes(b"partial archive")
                raise RuntimeError("R2 get-object failed with exit 255 (PreconditionFailed)")
            output.write_bytes(snapshot)
            return {"Metadata": {"format": "1", "sha256": checksum}}

        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            with patch.dict(restore.__globals__, {"storage": storage}), patch("time.sleep"):
                restore(None, "test-bucket", "cache/desktop-windows-arm64/latest.tar.gz",
                        root / "cache", root)
            self.assertEqual((root / "cache" / "object").read_bytes(), payload)

        self.assertEqual(attempts, ['"previous"', '"latest"'])

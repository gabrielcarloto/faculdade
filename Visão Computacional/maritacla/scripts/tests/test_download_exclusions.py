import argparse
import contextlib
import hashlib
import io
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import download
from review_state import REVIEW_AVAILABLE


def write_db(root, entries):
    directory = root / "filtering"
    directory.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(directory / "review.db")
    try:
        connection.execute("CREATE TABLE review_state (photo_id TEXT PRIMARY KEY, "
                           "excluded INTEGER NOT NULL DEFAULT 0, image_sha256 TEXT NOT NULL DEFAULT '')")
        connection.execute("CREATE TABLE photos (photo_id TEXT PRIMARY KEY, "
                           "image_sha256 TEXT NOT NULL DEFAULT '')")
        for photo_id, sha256 in entries:
            connection.execute("INSERT INTO review_state(photo_id, excluded, image_sha256) "
                               "VALUES(?, 1, ?)", (photo_id, sha256))
            connection.execute("INSERT INTO photos(photo_id, image_sha256) VALUES(?, ?)",
                               (photo_id, sha256))
        connection.commit()
    finally:
        connection.close()


def write_sidecar(root, entries):
    import json

    payload = {"version": 1, "generation": 1, "photos": {}}
    for photo_id, raw_path in entries:
        payload["photos"][photo_id] = {
            "revision": 1, "image_sha256": "", "base_signature": "", "raw_path": raw_path,
            "reviewed": False, "flagged": False, "excluded": True,
        }
    directory = root / "filtering"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "review_state.json").write_text(json.dumps(payload), encoding="utf-8")


def observation(photo_id):
    return {
        "id": 900 + int(photo_id), "uuid": f"uuid-{photo_id}", "quality_grade": "research",
        "captive": False,
        "photos": [{"id": int(photo_id), "url": f"https://example.invalid/{photo_id}.jpg",
                    "license_code": "CC0"}],
    }


@unittest.skipUnless(REVIEW_AVAILABLE, "requer a ferramenta filtering")
class DownloadExclusionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "dataset"
        self.root.mkdir()
        self.manifest = Path(self.temporary.name) / "manifest.csv"
        self.args = argparse.Namespace(target_images=1, candidates=10, max_pages=1, per_page=200)
        self.labels = ["bird"]
        self.groups = {"bird": [{"taxon_id": "123", "scientific_name": "Fixture bird",
                                 "generic_label": "bird"}]}
        self.downloaded = []
        self.observations = [observation("111"), observation("222")]

        patcher = patch.object(download, "MANIFEST", self.manifest)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.dict(os.environ, {"INAT_DATASET_ROOT": str(self.root)})
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(download, "fetch_json", side_effect=self.fake_fetch)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(download, "usable_photo",
                               side_effect=lambda path: Path(path).is_file())
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(download, "download_photo", side_effect=self.fake_download)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.temporary.cleanup()

    def fake_fetch(self, url):
        return {"results": list(self.observations)}

    def fake_download(self, row, root):
        self.downloaded.append(row["photo_id"])
        destination = root / row["raw_path"]
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(f"raw {row['photo_id']}".encode())
        return "downloaded"

    def seed_manifest(self, rows):
        self.manifest.parent.mkdir(parents=True, exist_ok=True)
        with self.manifest.open("w", newline="", encoding="utf-8") as output:
            import csv

            writer = csv.DictWriter(output, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)

    def manifest_rows(self):
        return download.read_manifest(self.manifest)

    def run_download(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = download.download_locked(self.args, self.labels, self.groups)
        self.assertEqual(result, 0)
        return output.getvalue()

    def test_db_excluded_candidate_is_skipped_with_status_excluded(self):
        write_db(self.root, [("111", "")])

        log = self.run_download()

        self.assertEqual(self.downloaded, ["222"])
        self.assertEqual([row["photo_id"] for row in self.manifest_rows()], ["222"])
        self.assertIn("photo_id=111 status=excluded", log)

    def test_sidecar_excluded_candidate_is_skipped(self):
        write_sidecar(self.root, [("111", "raw/slug/111.jpg")])

        log = self.run_download()

        self.assertEqual(self.downloaded, ["222"])
        self.assertEqual([row["photo_id"] for row in self.manifest_rows()], ["222"])
        self.assertIn("photo_id=111 status=excluded", log)

    def test_existing_usable_manifest_row_does_not_block_replacement(self):
        existing = {"photo_id": "111", "taxon_id": "123", "raw_path": "raw/bird/111.jpg",
                    "status": "downloaded"}
        self.seed_manifest([existing])
        existing_path = self.root / existing["raw_path"]
        existing_path.parent.mkdir(parents=True)
        existing_path.write_bytes(b"already present")
        write_db(self.root, [("111", "")])

        log = self.run_download()

        self.assertEqual(self.downloaded, ["222"])
        rows = self.manifest_rows()
        self.assertEqual([row["photo_id"] for row in rows], ["111", "222"])
        self.assertEqual(rows[0]["photo_id"], "111")
        self.assertEqual(rows[0]["raw_path"], existing["raw_path"])
        self.assertEqual(rows[0]["status"], "downloaded")
        self.assertIn("photo_id=111 status=excluded", log)

    def test_substitution_of_excluded_bad_raw_is_not_downloaded(self):
        existing = {"photo_id": "111", "taxon_id": "123", "raw_path": "raw/bird/111.jpg",
                    "status": "downloaded"}
        self.seed_manifest([existing])
        write_db(self.root, [("111", "")])

        log = self.run_download()

        self.assertEqual(self.downloaded, ["222"])
        rows = self.manifest_rows()
        self.assertEqual([row["photo_id"] for row in rows], ["111", "222"])
        self.assertEqual(rows[0]["photo_id"], "111")
        self.assertEqual(rows[0]["raw_path"], existing["raw_path"])
        self.assertEqual(rows[0]["status"], "downloaded")
        self.assertIn("photo_id=111 status=excluded", log)
        self.assertFalse((self.root / existing["raw_path"]).exists())

    def test_hash_only_exclusion_skips_candidate_and_existing_row(self):
        digest = hashlib.sha256(b"excluded image").hexdigest()
        existing_path = self.root / "raw" / "bird" / "333.jpg"
        existing_path.parent.mkdir(parents=True)
        existing_path.write_bytes(b"excluded image")
        self.seed_manifest([{"photo_id": "333", "taxon_id": "123",
                             "raw_path": "raw/bird/333.jpg", "sha256": digest,
                             "status": "downloaded"}])
        write_db(self.root, [("source-id", digest)])
        self.observations = [observation("333"), observation("222")]

        log = self.run_download()

        self.assertEqual(self.downloaded, ["222"])
        self.assertEqual([row["photo_id"] for row in self.manifest_rows()], ["333", "222"])
        self.assertIn("photo_id=333 status=excluded", log)

    def test_stem_only_exclusion_skips_candidate(self):
        write_sidecar(self.root, [("other-id", "raw/bird/111.jpg")])

        log = self.run_download()

        self.assertEqual(self.downloaded, ["222"])
        self.assertEqual([row["photo_id"] for row in self.manifest_rows()], ["222"])
        self.assertIn("photo_id=111 status=excluded", log)

    def test_no_exclusions_downloads_candidate(self):
        log = self.run_download()

        self.assertEqual(self.downloaded, ["111"])
        self.assertNotIn("status=excluded", log)


if __name__ == "__main__":
    unittest.main()

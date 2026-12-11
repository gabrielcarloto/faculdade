import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from organize_dataset import load_samples, prepare_output_dirs, validate_output_root, write_dataset
from review_state import REVIEW_AVAILABLE


MAPPING = {"taxon-1": {"scientific_name": "Fixture species", "generic_label": "bird"}}


def fixture_row(photo_id, raw_path):
    return {
        "photo_id": photo_id, "raw_path": raw_path, "taxon_id": "taxon-1",
        "taxon_name": "Fixture species", "orig_width": "100", "orig_height": "100",
        "crop_boxes": json.dumps([{"xyxy": [0, 0, 50, 50], "conf": 0.9}]),
    }


def write_exclusion_db(root, entries):
    review_db.ensure_schema(root)
    connection = sqlite3.connect(review_db.db_path(root))
    try:
        for photo_id, sha256 in entries:
            connection.execute(
                "INSERT OR REPLACE INTO review_state(photo_id, excluded, image_sha256) "
                "VALUES(?, 1, ?)", (photo_id, sha256))
            connection.execute(
                "INSERT OR REPLACE INTO photos(photo_id, image_sha256) VALUES(?, ?)",
                (photo_id, sha256))
        connection.commit()
    finally:
        connection.close()


def write_exclusion_sidecar(root, entries):
    payload = {"version": 1, "generation": 1, "photos": {}}
    for photo_id, sha256, raw_path in entries:
        payload["photos"][photo_id] = {
            "revision": 1, "image_sha256": sha256, "base_signature": "", "raw_path": raw_path,
            "reviewed": False, "flagged": False, "excluded": True,
        }
    path = root / "filtering" / "review_state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


@unittest.skipUnless(REVIEW_AVAILABLE, "requer a ferramenta filtering")
class ExcludedOutputTests(unittest.TestCase):
    def setUp(self):
        global review_db
        from filtering import review_db

        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "dataset"
        (self.root / "raw").mkdir(parents=True)
        self.output = Path(self.temporary.name) / "generated"
        self.payloads = {}
        for photo_id in ("kept", "excluded-one", "candidate"):
            relative = f"raw/{photo_id}.jpg"
            content = f"raw {photo_id}".encode()
            (self.root / relative).write_bytes(content)
            self.payloads[photo_id] = hashlib.sha256(content).hexdigest()
        self.rows = [fixture_row(photo_id, f"raw/{photo_id}.jpg")
                     for photo_id in ("kept", "excluded-one", "candidate")]

    def tearDown(self):
        self.temporary.cleanup()

    def generate(self):
        with patch("organize_dataset.common.read_manifest", return_value=self.rows):
            samples, excluded = load_samples(self.root, MAPPING)
        assignment = {index: "train" for index in range(len(samples))}
        write_dataset(self.root, self.output, samples, assignment, MAPPING, ["bird"],
                      {"bird": 0}, use_dataset_links=False)
        return excluded

    def emitted_names(self):
        return sorted(path.name for path in (self.output / "images" / "train").iterdir())

    def test_db_exclusion_is_omitted_on_first_run_and_rerun(self):
        write_exclusion_db(self.root, [("excluded-one", "")])

        first = self.generate()
        self.assertEqual(first["review_excluded"], 1)
        self.assertEqual(self.emitted_names(), ["candidate.jpg", "kept.jpg"])
        self.assertTrue((self.root / "raw" / "excluded-one.jpg").is_file())

        second = self.generate()
        self.assertEqual(second["review_excluded"], 1)
        self.assertEqual(self.emitted_names(), ["candidate.jpg", "kept.jpg"])
        self.assertEqual(sorted(path.name for path in (self.output / "labels" / "train").iterdir()),
                         ["candidate.txt", "kept.txt"])

    def test_sidecar_exclusion_is_omitted(self):
        write_exclusion_sidecar(self.root, [("excluded-one", "", "raw/excluded-one.jpg")])

        excluded = self.generate()

        self.assertEqual(excluded["review_excluded"], 1)
        self.assertEqual(self.emitted_names(), ["candidate.jpg", "kept.jpg"])

    def test_db_hash_exclusion_skips_photo_with_different_id(self):
        write_exclusion_db(self.root, [("hash-source", self.payloads["candidate"])])

        excluded = self.generate()

        self.assertEqual(excluded["review_excluded"], 1)
        self.assertEqual(self.emitted_names(), ["excluded-one.jpg", "kept.jpg"])

    def test_sidecar_stem_exclusion_skips_photo_with_different_id(self):
        write_exclusion_sidecar(self.root, [("other-id", "", "raw/candidate.jpg")])

        excluded = self.generate()

        self.assertEqual(excluded["review_excluded"], 1)
        self.assertEqual(self.emitted_names(), ["excluded-one.jpg", "kept.jpg"])

    def test_missing_db_and_sidecar_keeps_all_photos(self):
        excluded = self.generate()

        self.assertEqual(excluded["review_excluded"], 0)
        self.assertEqual(self.emitted_names(), ["candidate.jpg", "excluded-one.jpg", "kept.jpg"])



class OutputDirectorySafetyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def test_ancestor_output_target_is_rejected_before_removal(self):
        output_root = self.root / "generated"
        dataset = output_root / "images"
        dataset.mkdir(parents=True)
        marker = dataset / "manifest.csv"
        marker.write_text("fixture", encoding="utf-8")
        (output_root / "labels").mkdir()
        (output_root / "labels" / "keep.txt").write_text("fixture", encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "sobrepor à raiz do dataset"):
            prepare_output_dirs(output_root, dataset, use_dataset_links=False)

        self.assertEqual(marker.read_text(encoding="utf-8"), "fixture")
        self.assertEqual((output_root / "labels" / "keep.txt").read_text(encoding="utf-8"), "fixture")

    def test_target_symlink_resolving_to_dataset_is_rejected(self):
        dataset = self.root / "source"
        dataset.mkdir()
        marker = dataset / "manifest.csv"
        marker.write_text("fixture", encoding="utf-8")
        output_root = self.root / "generated"
        output_root.mkdir()
        (output_root / "images").symlink_to(dataset, target_is_directory=True)

        with self.assertRaisesRegex(ValueError, "sobrepõe a raiz do dataset"):
            prepare_output_dirs(output_root, dataset, use_dataset_links=False)

        self.assertEqual(marker.read_text(encoding="utf-8"), "fixture")

    def test_broad_output_root_is_rejected_without_removing_preexisting_directories(self):
        output_root = self.root / "broad"
        dataset = output_root / "source"
        dataset.mkdir(parents=True)
        images = output_root / "images"
        labels = output_root / "labels"
        images.mkdir()
        labels.mkdir()
        image_marker = images / "keep.txt"
        label_marker = labels / "keep.txt"
        image_marker.write_text("image fixture", encoding="utf-8")
        label_marker.write_text("label fixture", encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "sobrepor à raiz do dataset"):
            prepare_output_dirs(output_root, dataset, use_dataset_links=False)

        self.assertEqual(image_marker.read_text(encoding="utf-8"), "image fixture")
        self.assertEqual(label_marker.read_text(encoding="utf-8"), "label fixture")

    def test_filesystem_root_is_rejected(self):
        dataset = self.root / "source"
        dataset.mkdir()

        with self.assertRaisesRegex(ValueError, "Output-root amplo demais"):
            validate_output_root(Path("/"), dataset)

    def test_preexisting_unmarked_output_directories_are_preserved(self):
        dataset = self.root / "source"
        dataset.mkdir()
        output_root = self.root / "generated"
        images = output_root / "images"
        images.mkdir(parents=True)
        marker = images / "keep.txt"
        marker.write_text("fixture", encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "sem marcador de output"):
            prepare_output_dirs(output_root, dataset, use_dataset_links=False)

        self.assertEqual(marker.read_text(encoding="utf-8"), "fixture")

    def test_rerun_accepts_only_links_to_matching_output_directories(self):
        dataset = self.root / "source"
        dataset.mkdir()
        output_root = self.root / "generated"

        prepare_output_dirs(output_root, dataset, use_dataset_links=True)
        prepare_output_dirs(output_root, dataset, use_dataset_links=True)

        for name in ("images", "labels"):
            self.assertTrue((dataset / name).is_symlink())
            self.assertEqual((dataset / name).resolve(), (output_root / name).resolve())
            for split in ("train", "val", "test"):
                self.assertTrue((output_root / name / split).is_dir())

    def test_unexpected_local_symlink_is_rejected_without_removing_output(self):
        dataset = self.root / "source"
        dataset.mkdir()
        output_root = self.root / "generated"
        (output_root / "images").mkdir(parents=True)
        marker = output_root / "images" / "keep.txt"
        marker.write_text("fixture", encoding="utf-8")
        (output_root / ".organize_dataset.json").write_text(
            json.dumps({"version": 1, "output_root": str(output_root.resolve())}),
            encoding="utf-8",
        )
        unexpected = self.root / "unexpected"
        unexpected.mkdir()
        (dataset / "images").symlink_to(unexpected, target_is_directory=True)

        with self.assertRaisesRegex(FileExistsError, "Caminho local inesperado"):
            prepare_output_dirs(output_root, dataset, use_dataset_links=True)

        self.assertEqual(marker.read_text(encoding="utf-8"), "fixture")


class ValidatedImageCopySafetyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def test_symlink_swap_after_validation_is_not_copied(self):
        dataset = self.root / "source"
        raw_dir = dataset / "raw"
        raw_dir.mkdir(parents=True)
        validated_image = raw_dir / "fixture.jpg"
        validated_image.write_bytes(b"validated fixture")
        escaped_image = self.root / "outside.jpg"
        escaped_image.write_bytes(b"outside fixture")
        row = {
            "photo_id": "fixture",
            "raw_path": "raw/fixture.jpg",
            "taxon_id": "taxon-1",
            "taxon_name": "Fixture species",
            "orig_width": "100",
            "orig_height": "100",
            "crop_boxes": json.dumps([{"xyxy": [0, 0, 50, 50], "conf": 0.9}]),
        }
        mapping = {"taxon-1": {"scientific_name": "Fixture species", "generic_label": "bird"}}

        with patch("organize_dataset.common.read_manifest", return_value=[row]):
            samples, excluded = load_samples(dataset, mapping)

        self.assertEqual(excluded["missing_raw"], 0)
        validated_image.unlink()
        validated_image.symlink_to(escaped_image)
        output_root = self.root / "output"

        with self.assertRaises(OSError):
            write_dataset(
                dataset, output_root, samples, {0: "train"}, mapping,
                ["bird"], {"bird": 0}, use_dataset_links=False,
            )

        self.assertFalse((output_root / "images" / "train" / "fixture.jpg").exists())

    def test_in_place_change_after_validation_is_not_copied(self):
        dataset = self.root / "source"
        raw_dir = dataset / "raw"
        raw_dir.mkdir(parents=True)
        source_image = raw_dir / "fixture.jpg"
        source_image.write_bytes(b"validated fixture")
        row = {
            "photo_id": "fixture",
            "raw_path": "raw/fixture.jpg",
            "taxon_id": "taxon-1",
            "taxon_name": "Fixture species",
            "orig_width": "100",
            "orig_height": "100",
            "crop_boxes": json.dumps([{"xyxy": [0, 0, 50, 50], "conf": 0.9}]),
        }
        mapping = {"taxon-1": {"scientific_name": "Fixture species", "generic_label": "bird"}}

        with patch("organize_dataset.common.read_manifest", return_value=[row]):
            samples, excluded = load_samples(dataset, mapping)

        self.assertEqual(excluded["missing_raw"], 0)
        source_image.write_bytes(b"modified fixture")
        output_root = self.root / "output"

        with self.assertRaisesRegex(RuntimeError, "Conteúdo da imagem mudou"):
            write_dataset(
                dataset, output_root, samples, {0: "train"}, mapping,
                ["bird"], {"bird": 0}, use_dataset_links=False,
            )

        self.assertFalse((output_root / "images" / "train" / "fixture.jpg").exists())
        self.assertEqual(list((output_root / "images" / "train").iterdir()), [])


if __name__ == "__main__":
    unittest.main()

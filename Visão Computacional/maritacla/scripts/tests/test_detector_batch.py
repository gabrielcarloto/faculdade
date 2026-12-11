import hashlib
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

from review_state import REVIEW_AVAILABLE

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / "dataset"))

FAIL_MARKER = 77


class FrameTracker:
    def __init__(self):
        self.live = 0
        self.peak = 0

    def add(self):
        self.live += 1
        self.peak = max(self.peak, self.live)

    def release(self):
        self.live -= 1


class TrackedArray(np.ndarray):
    def __new__(cls, values, tracker):
        frame = np.asarray(values).view(cls)
        frame._tracker = tracker
        tracker.add()
        return frame

    def __array_finalize__(self, source):
        if source is None:
            return
        self._tracker = None

    def __del__(self):
        tracker = getattr(self, "_tracker", None)
        if tracker is not None:
            tracker.release()


class FakeArray:
    def __init__(self, values):
        self.values = np.array(values)

    def __len__(self):
        return len(self.values)

    def cpu(self):
        return self

    def numpy(self):
        return self.values


class FakeBoxes:
    def __init__(self, marker):
        value = float(marker)
        self.xyxy = FakeArray([[value, value, value + 60, value + 60]])
        self.conf = FakeArray([0.92])
        self.cls = FakeArray([14])

    def __len__(self):
        return 1


class FakeModel:
    def __init__(self):
        self.calls = []

    def predict(self, source, imgsz, conf, classes, verbose, quantize=16,
                batch=None, rect=False, device=None):
        self.calls.append({"count": len(source), "shapes": [tuple(frame.shape) for frame in source],
                           "imgsz": imgsz, "conf": conf, "classes": list(classes),
                           "verbose": verbose, "quantize": quantize,
                           "batch": batch, "rect": rect, "device": device})
        markers = [int(frame[0, 0, 0]) for frame in source]
        if FAIL_MARKER in markers:
            raise RuntimeError("falha simulada no lote")
        return [type("Prediction", (), {"boxes": FakeBoxes(marker)})()
                for marker in markers]


@unittest.skipUnless(REVIEW_AVAILABLE, "requer a ferramenta filtering")
class DetectorBatchTests(unittest.TestCase):
    def setUp(self):
        global Detector, model_fingerprint, FilteringError
        from filtering.detector import Detector, model_fingerprint
        from filtering.store import FilteringError

        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.model_path = self.root / "model.pt"
        self.model_path.write_bytes(b"model")
        self.model = FakeModel()
        self.tracker = FrameTracker()
        self.markers = {}
        self.shapes = {}
        self.detector = Detector(str(self.model_path), self.root, loader=lambda _: self.model,
                                 decode=self.decode)

    def add_image(self, name, shape, marker):
        self.markers[name] = marker
        self.shapes[name] = shape
        return self.root / name

    def decode(self, path):
        name = Path(path).name
        if name not in self.markers or self.markers[name] is None:
            return None
        shape = self.shapes[name]
        return TrackedArray(np.full((*shape, 3), self.markers[name], dtype=np.uint8),
                            self.tracker)

    @staticmethod
    def marker(response):
        assert isinstance(response, tuple)
        return response[0][0]["xyxy"][0]

    def test_peak_live_frames_bounded_and_order_1000(self):
        requests = []
        for index in range(1000):
            name = f"img-{index:04d}.jpg"
            shape = (100, 100) if index % 2 == 0 else (80, 120)
            path = self.add_image(name, shape, 10 + index % 20)
            requests.append((path, shape[1], shape[0]))

        responses = self.detector.detect_many(requests, batch_size=8)

        self.assertEqual(len(responses), 1000)
        self.assertTrue(all(isinstance(response, tuple) for response in responses))
        self.assertEqual([self.marker(response) for response in responses],
                         [10 + index % 20 for index in range(1000)])
        self.assertLessEqual(self.tracker.peak, 8)
        self.assertEqual(self.tracker.live, 0)
        self.assertTrue(all(call["count"] <= 8 for call in self.model.calls))

    def test_bad_decode_and_batch_error_are_isolated(self):
        requests = []
        for index in range(20):
            name = f"img-{index:04d}.jpg"
            marker = None if index == 5 else FAIL_MARKER if index == 9 else 10 + index
            path = self.add_image(name, (100, 100), marker)
            requests.append((path, 100, 100))

        responses = self.detector.detect_many(requests, batch_size=8)

        decode_failure = responses[5]
        batch_failure = responses[9]
        self.assertIsInstance(decode_failure, FilteringError)
        assert isinstance(decode_failure, FilteringError)
        self.assertEqual(decode_failure.code, "detector_decode_failed")
        self.assertIsInstance(batch_failure, FilteringError)
        assert isinstance(batch_failure, FilteringError)
        self.assertEqual(batch_failure.code, "detector_batch_failed")
        for index in range(8, 16):
            self.assertIsInstance(responses[index], FilteringError, f"índice {index}")
        for index, response in enumerate(responses):
            if index != 5 and not 8 <= index <= 15:
                self.assertIsInstance(response, tuple, f"índice {index}")
        self.assertLessEqual(self.tracker.peak, 8)
        self.assertEqual(self.tracker.live, 0)

    def test_single_and_batch_outputs_match_with_quantize16(self):
        paths = [self.add_image(f"cmp-{index}.jpg", (100, 100), 10 + index) for index in range(4)]
        single = self.detector.detect(paths[0], 100, 100)
        batch1 = self.detector.detect_many(
            [(path, 100, 100) for path in paths], batch_size=1)
        batch8 = self.detector.detect_many(
            [(path, 100, 100) for path in paths], batch_size=8)

        self.assertEqual(single, batch1[0])
        self.assertEqual(batch1, batch8)
        self.assertEqual(single[2], self.detector.params)
        self.assertTrue(all(call["quantize"] == 16 for call in self.model.calls))
        self.assertTrue(all(call["rect"] is True for call in self.model.calls[4:]))
        self.assertEqual(self.tracker.live, 0)

    def test_explicit_device_and_kwargs_are_forwarded(self):
        path = self.add_image("device.jpg", (100, 100), 20)
        self.detector.detect(path, 100, 100, device=0)
        self.detector.detect_many([(path, 100, 100)], batch_size=8, device=0)
        self.assertEqual([call["device"] for call in self.model.calls], [0, 0])
        self.assertTrue(all(call["quantize"] == 16 for call in self.model.calls))
        self.assertTrue(all(call["classes"] == [14] for call in self.model.calls))
        self.assertTrue(all(call["conf"] == 0.5 for call in self.model.calls))
        self.assertTrue(all(call["imgsz"] == 640 for call in self.model.calls))

    def test_rect_false_allows_mixed_dimensions_in_one_call(self):
        paths = [
            self.add_image("a.jpg", (100, 100), 10),
            self.add_image("b.jpg", (80, 120), 15),
            self.add_image("c.jpg", (100, 100), 20),
        ]
        responses = self.detector.detect_many(
            [(path, 100, 100) for path in paths], batch_size=8,
            rect=False, group_by_dims=False)
        self.assertEqual(len(responses), 3)
        self.assertEqual(len(self.model.calls), 1)
        self.assertIs(self.model.calls[0]["rect"], False)
        self.assertEqual(self.model.calls[0]["shapes"],
                         [(100, 100, 3), (80, 120, 3), (100, 100, 3)])
        self.assertEqual(self.tracker.live, 0)

    def test_chunk_size_bounded_and_batch_validated(self):
        paths = [self.add_image(f"chunk-{index}.jpg", (100, 100), 10 + index)
                 for index in range(3)]
        self.detector.detect_many([(path, 100, 100) for path in paths], batch_size=2)
        self.assertEqual([call["count"] for call in self.model.calls], [2, 1])
        self.assertLessEqual(self.tracker.peak, 2)
        for invalid in (0, 33):
            with self.assertRaises(FilteringError):
                self.detector.detect_many([(paths[0], 100, 100)], batch_size=invalid)
        self.assertEqual(hashlib.sha256(b"model").hexdigest(), model_fingerprint(self.model_path))


if __name__ == "__main__":
    unittest.main()

import argparse
import os
from pathlib import Path

import cv2
import numpy as np
from ultralytics import YOLO


def positive_int(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("O valor deve ser maior que zero.")
    return number


def positive_float(value):
    number = float(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("O valor deve ser maior que zero.")
    return number


def apply_gamma(luminance, gamma):
    inv_gamma = 1.0 / gamma
    lookup_table = np.array(
        [((i / 255.0) ** inv_gamma) * 255 for i in range(256)],
        dtype=np.uint8,
    )
    return cv2.LUT(luminance, lookup_table)


def enhance_adaptive(image_bgr, tile_grid):
    lab = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2LAB)
    luminance, a_channel, b_channel = cv2.split(lab)

    mean_luminance = float(np.mean(luminance))
    is_underexposed = mean_luminance < 95.0
    is_overexposed = mean_luminance > 175.0

    if is_underexposed:
        gamma = min(1.45, max(1.10, 115.0 / max(mean_luminance, 1.0)))
        luminance = apply_gamma(luminance, gamma)
    elif is_overexposed:
        gamma = max(0.80, min(0.95, 155.0 / mean_luminance))
        luminance = apply_gamma(luminance, gamma)

    luminance_std = float(np.std(luminance))
    needs_clahe = luminance_std < 65.0

    if needs_clahe:
        clip_limit = min(2.4, max(1.2, 1.2 + (65.0 - luminance_std) / 25.0))
        clahe = cv2.createCLAHE(
            clipLimit=clip_limit, tileGridSize=(tile_grid, tile_grid)
        )
        luminance = clahe.apply(luminance)

    sharpness = float(cv2.Laplacian(luminance, cv2.CV_64F).var())
    merged_lab = cv2.merge((luminance, a_channel, b_channel))
    enhanced_bgr = cv2.cvtColor(merged_lab, cv2.COLOR_LAB2BGR)

    needs_sharpening = sharpness < 130.0
    if needs_sharpening:
        sharpen_amount = min(0.28, max(0.08, (130.0 - sharpness) / 380.0))
        blurred = cv2.GaussianBlur(enhanced_bgr, (0, 0), sigmaX=1.0)
        enhanced_bgr = cv2.addWeighted(
            enhanced_bgr, 1.0 + sharpen_amount, blurred, -sharpen_amount, 0
        )

    return enhanced_bgr


def preprocess_frame(frame, target_size, tile_grid):
    orig_height, orig_width = frame.shape[:2]
    scale = min(target_size / orig_width, target_size / orig_height)
    resized_width = round(orig_width * scale)
    resized_height = round(orig_height * scale)

    interpolation = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LINEAR
    resized = cv2.resize(
        frame, (resized_width, resized_height), interpolation=interpolation
    )
    enhanced = enhance_adaptive(resized, tile_grid)

    pad_x = (target_size - resized_width) / 2.0
    pad_y = (target_size - resized_height) / 2.0
    top = int(round(pad_y - 0.1))
    bottom = int(round(pad_y + 0.1))
    left = int(round(pad_x - 0.1))
    right = int(round(pad_x + 0.1))

    standardized = cv2.copyMakeBorder(
        enhanced,
        top,
        bottom,
        left,
        right,
        cv2.BORDER_CONSTANT,
        value=(114, 114, 114),
    )
    return standardized, scale, left, top


def parse_args():
    parser = argparse.ArgumentParser(
        description="Detecção e rastreamento de pássaros em vídeos."
    )
    parser.add_argument(
        "--model",
        required=True,
        help="Nome do modelo dentro de ./dataset/runs/",
    )
    parser.add_argument(
        "--video",
        required=True,
        type=Path,
        help="Caminho para o vídeo a ser analisado.",
    )
    parser.add_argument(
        "--grid",
        type=positive_int,
        default=8,
        help="CLAHE tile grid size (padrão: 8).",
    )
    parser.add_argument(
        "--conf",
        type=positive_float,
        default=0.15,
        help="Confiança mínima de detecção (padrão: 0.15).",
    )
    parser.add_argument(
        "--weights",
        type=str,
        default="best",
        help="Weights (best ou last)",
    )
    return parser.parse_args()


def main():
    os.environ["QT_QPA_PLATFORM"] = "xcb"

    args = parse_args()

    project_dir = Path(__file__).parent.resolve()
    model_path = (
        project_dir / "dataset" / "runs" / args.model / "weights" / f"{args.weights}.pt"
    )

    video_path = args.video.expanduser().resolve()

    iou_threshold = 0.45
    image_size = 640
    min_box_area = 1500
    max_missing_frames = 120
    tracker = str(project_dir / "config" / "trackers" / "deep_ocsort.yaml")

    if not model_path.is_file():
        raise FileNotFoundError(f"Pesos do modelo não encontrados: {model_path}")

    if not video_path.is_file():
        raise FileNotFoundError(f"Vídeo não encontrado: {video_path}")

    model = YOLO(str(model_path))

    video_capture = cv2.VideoCapture(str(video_path))

    if not video_capture.isOpened():
        raise RuntimeError(f"Não foi possível abrir: {video_path}")

    track_history = {}

    try:
        while video_capture.isOpened():
            has_frame, frame = video_capture.read()

            if not has_frame:
                break

            inference_frame, scale, pad_left, pad_top = preprocess_frame(
                frame, image_size, args.grid
            )
            tracking_results = model.track(
                source=inference_frame,
                conf=args.conf,
                iou=iou_threshold,
                imgsz=image_size,
                persist=True,
                tracker=tracker,
                verbose=False,
            )

            prediction = tracking_results[0]
            active_ids = set()
            boxes = prediction.boxes

            if boxes is not None and len(boxes) and boxes.id is not None:
                for box in boxes:
                    track_id = int(box.id.item())
                    class_id = int(box.cls.item())
                    confidence = float(box.conf.item())

                    raw_x1, raw_y1, raw_x2, raw_y2 = box.xyxy[0].cpu().numpy()
                    x1 = int((raw_x1 - pad_left) / scale)
                    y1 = int((raw_y1 - pad_top) / scale)
                    x2 = int((raw_x2 - pad_left) / scale)
                    y2 = int((raw_y2 - pad_top) / scale)

                    height, width = frame.shape[:2]

                    x1 = max(0, min(x1, width - 1))
                    x2 = max(0, min(x2, width))
                    y1 = max(0, min(y1, height - 1))
                    y2 = max(0, min(y2, height))

                    if (x2 - x1) * (y2 - y1) <= min_box_area:
                        continue

                    active_ids.add(track_id)

                    track_history[track_id] = {
                        "box": (x1, y1, x2, y2),
                        "label": prediction.names[class_id],
                        "confidence": confidence,
                        "missed_frames": 0,
                    }

            for track_id in list(track_history):
                if track_id not in active_ids:
                    track_history[track_id]["missed_frames"] += 1

                    if track_history[track_id]["missed_frames"] > max_missing_frames:
                        del track_history[track_id]

            rendered_frame = frame.copy()

            for track_id, track in track_history.items():
                x1, y1, x2, y2 = track["box"]

                active = track_id in active_ids
                color = (0, 255, 0) if active else (0, 165, 255)

                label = f"{track['label']} #{track_id} {track['confidence']:.2f}"

                if not active:
                    label += f" (lost: {track['missed_frames']})"

                cv2.rectangle(
                    rendered_frame,
                    (x1, y1),
                    (x2, y2),
                    color,
                    2,
                )

                cv2.putText(
                    rendered_frame,
                    label,
                    (x1, max(y1 - 10, 20)),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.6,
                    color,
                    2,
                )

            cv2.imshow(
                "Bird Tracking - detector multiclasse",
                rendered_frame,
            )

            if cv2.waitKey(1) & 0xFF == ord("q"):
                break

    finally:
        video_capture.release()
        cv2.destroyAllWindows()


if __name__ == "__main__":
    main()

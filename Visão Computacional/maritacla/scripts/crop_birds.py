#!/usr/bin/env python3
"""Detect birds, save square crops, and record their normalized boxes."""

import argparse
import csv
import json
import math
import pathlib
import sys
import time

import cv2

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from common import manifest_lock, read_manifest, write_manifest


BIRD_CLASS = 14
MIN_CONFIDENCE = 0.5
MIN_BIRD_SIZE = 48
PROJECT_DIR = pathlib.Path(__file__).resolve().parents[1]
SKIP_REASONS = ("outside_crosswalk", "missing_raw", "already_cropped", "unreadable")
CROP_FIELDS = (
    "crop_path", "crop_box", "crop_conf", "orig_width", "orig_height",
    "box_x", "box_y", "box_w", "box_h", "crop_boxes", "crop_multi_count",
)


def parse_args(argv=None):
    dataset = PROJECT_DIR / "dataset"
    root = PROJECT_DIR
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=pathlib.Path, default=dataset)
    parser.add_argument("--model", type=pathlib.Path, default=root / "yolo26x.pt")
    parser.add_argument("--taxa-crosswalk", type=pathlib.Path,
                        help="táxons aprovados; default <dataset>/taxa_crosswalk.csv")
    parser.add_argument("--all-taxa", action="store_true",
                        help="processa também linhas cujo táxon não está no crosswalk")
    parser.add_argument("--conf", type=float, default=MIN_CONFIDENCE)
    parser.add_argument("--imgsz", type=int, default=640)
    parser.add_argument("--batch", type=int, default=8)
    parser.add_argument("--device", default="0")
    parser.add_argument("--margin", type=float, default=0.2)
    parser.add_argument("--min-bird-size", type=int, default=MIN_BIRD_SIZE)
    args = parser.parse_args(argv)
    if args.taxa_crosswalk is None:
        args.taxa_crosswalk = args.dataset / "taxa_crosswalk.csv"
    return args


def validate_args(args):
    if not MIN_CONFIDENCE <= args.conf <= 1:
        raise ValueError(f"--conf deve estar no intervalo [{MIN_CONFIDENCE}, 1].")
    if args.imgsz < 32 or args.batch < 1 or args.min_bird_size < MIN_BIRD_SIZE:
        raise ValueError(f"--imgsz deve ser >= 32; --batch deve ser positivo; --min-bird-size deve ser >= {MIN_BIRD_SIZE}.")
    if args.margin < 0:
        raise ValueError("--margin não pode ser negativo.")


def square_bounds(box, image_width, image_height, margin):
    x1, y1, x2, y2 = box
    side = min(
        max(1, math.ceil(max(x2 - x1, y2 - y1) * (1 + margin))),
        image_width,
        image_height,
    )
    center_x = (x1 + x2) / 2
    center_y = (y1 + y2) / 2
    left = min(max(math.floor(center_x - side / 2), 0), image_width - side)
    top = min(max(math.floor(center_y - side / 2), 0), image_height - side)
    return left, top, left + side, top + side


def bird_detections(boxes, min_bird_size, confidence_threshold, image_width, image_height):
    if boxes is None or len(boxes) == 0:
        return []
    coordinates = boxes.xyxy.cpu().numpy()
    confidences = boxes.conf.cpu().numpy()
    classes = boxes.cls.cpu().numpy()
    candidates = []
    for coords, confidence, class_id in zip(coordinates, confidences, classes):
        if int(class_id) != BIRD_CLASS or float(confidence) < confidence_threshold:
            continue
        x1, y1, x2, y2 = (float(value) for value in coords)
        x1, x2 = min(max(0.0, x1), float(image_width)), min(max(0.0, x2), float(image_width))
        y1, y2 = min(max(0.0, y1), float(image_height)), min(max(0.0, y2), float(image_height))
        if min(x2 - x1, y2 - y1) < min_bird_size:
            continue
        if x2 <= x1 or y2 <= y1:
            continue
        candidates.append((float(confidence), (x1, y1, x2, y2)))
    return candidates


def crop_row(row, image, detections, args):
    confidence, box = max(detections, key=lambda detection: detection[0])
    height, width = image.shape[:2]
    x1, y1, x2, y2 = box

    left, top, right, bottom = square_bounds(
        (x1, y1, x2, y2), width, height, args.margin
    )
    crop = image[top:bottom, left:right]
    crop_height, crop_width = crop.shape[:2]
    overlap_left = max(x1, float(left))
    overlap_top = max(y1, float(top))
    overlap_right = min(x2, float(right))
    overlap_bottom = min(y2, float(bottom))
    if overlap_right <= overlap_left or overlap_bottom <= overlap_top:
        return False

    slug = pathlib.Path(row.get("taxon_slug") or "unknown-taxon").name
    if slug in ("", ".", ".."):
        slug = "unknown-taxon"
    photo_id = pathlib.Path(row["photo_id"]).name
    target = args.dataset / "crops" / slug / f"{photo_id}.jpg"
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        if not cv2.imwrite(
            str(target), crop, [cv2.IMWRITE_JPEG_QUALITY, 95]
        ):
            raise OSError(f"Falha ao gravar recorte: {target}")

    row.update({
        "crop_boxes": json.dumps([
            {"xyxy": [round(value, 3) for value in detected_box], "conf": round(detected_confidence, 6)}
            for detected_confidence, detected_box in detections
        ], separators=(",", ":")),
        "crop_multi_count": str(len(detections)),
        "crop_path": target.relative_to(args.dataset).as_posix(),
        "crop_box": f"{x1:.0f},{y1:.0f},{x2:.0f},{y2:.0f}",
        "crop_conf": f"{confidence:.6f}",
        "orig_width": str(width),
        "orig_height": str(height),
        "box_x": f"{(overlap_left - left) / crop_width:.8f}",
        "box_y": f"{(overlap_top - top) / crop_height:.8f}",
        "box_w": f"{(overlap_right - overlap_left) / crop_width:.8f}",
        "box_h": f"{(overlap_bottom - overlap_top) / crop_height:.8f}",
    })
    return True


def image_dimensions(row):
    try:
        width = float(row.get("orig_width") or 0)
        height = float(row.get("orig_height") or 0)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(width) or not math.isfinite(height) or width <= 0 or height <= 0:
        return None
    return width, height


def parse_crop_box_coordinates(raw_box):
    if isinstance(raw_box, dict):
        raw_box = raw_box.get("xyxy")
    if not isinstance(raw_box, (list, tuple)) or len(raw_box) != 4:
        return None
    try:
        coordinates = tuple(float(value) for value in raw_box)
    except (TypeError, ValueError, OverflowError):
        return None
    return coordinates if all(math.isfinite(value) for value in coordinates) else None


def has_valid_crop_boxes(boxes, image_width, image_height):
    if not isinstance(boxes, list):
        return False

    for detection in boxes:
        if not isinstance(detection, dict):
            continue
        raw_confidence = detection.get("conf")
        if not isinstance(raw_confidence, (int, float, str)) or isinstance(raw_confidence, bool):
            continue
        try:
            confidence = float(raw_confidence)
        except (TypeError, ValueError, OverflowError):
            continue
        coordinates = parse_crop_box_coordinates(detection)
        if not math.isfinite(confidence) or coordinates is None:
            continue
        x1, y1, x2, y2 = coordinates
        if (confidence >= MIN_CONFIDENCE and x1 >= 0 and y1 >= 0
                and x2 > x1 and y2 > y1 and x2 <= image_width and y2 <= image_height
                and min(x2 - x1, y2 - y1) >= MIN_BIRD_SIZE):
            return True
    return False


def has_valid_legacy_box(row, image_width, image_height):
    try:
        x1, y1, x2, y2 = (float(value) for value in (row.get("crop_box") or "").split(","))
    except (TypeError, ValueError, OverflowError):
        return False
    raw_confidence = (row.get("crop_conf") or "").strip()
    if raw_confidence:
        try:
            confidence = float(raw_confidence)
        except (TypeError, ValueError, OverflowError):
            return False
        if not math.isfinite(confidence) or confidence < MIN_CONFIDENCE:
            return False
    return (x1 >= 0 and y1 >= 0 and x2 > x1 and y2 > y1
            and x2 <= image_width and y2 <= image_height
            and min(x2 - x1, y2 - y1) >= MIN_BIRD_SIZE)


def has_usable_box(row):
    """Mesmo critério de organize_dataset.image_boxes: crop_boxes válido ou crop_box legado."""
    dimensions = image_dimensions(row)
    if dimensions is None:
        return False
    try:
        boxes = json.loads(row.get("crop_boxes") or "")
    except (TypeError, ValueError):
        boxes = None
    if has_valid_crop_boxes(boxes, *dimensions):
        return True
    if isinstance(boxes, list) and boxes:
        return False
    return has_valid_legacy_box(row, *dimensions)


def has_existing_crop(row, dataset):
    """Recorte já gravado e aproveitável: arquivo em crop_path, dimensões e caixa utilizável."""
    crop_path = (row.get("crop_path") or "").strip()
    if not crop_path or not (dataset / crop_path).is_file():
        return False
    return has_usable_box(row)


def load_approved_taxa(path):
    """Lê os táxons aprovados; `--all-taxa` é a única opção sem filtro."""
    if not path.is_file():
        raise FileNotFoundError(
            f"Crosswalk não encontrado: {path}; use --all-taxa para desativar o filtro"
        )
    with path.open(newline="", encoding="utf-8") as source:
        approved = {(row.get("taxon_id") or "").strip() for row in csv.DictReader(source)}
    approved.discard("")
    if not approved:
        raise ValueError(f"Crosswalk sem taxon_id utilizável: {path}")
    return approved


def dataset_file(dataset, relative_path):
    if not relative_path:
        return None
    candidate = (dataset / relative_path).resolve()
    if not candidate.is_relative_to(dataset.resolve()) or not candidate.is_file():
        return None
    return candidate


def skip_reason(row, dataset, approved_taxa):
    if approved_taxa is not None and (row.get("taxon_id") or "").strip() not in approved_taxa:
        return "outside_crosswalk"
    raw_path = (row.get("raw_path") or "").strip()
    if has_existing_crop(row, dataset):
        return "already_cropped"
    if dataset_file(dataset, raw_path) is None:
        return "missing_raw"
    return None


def pending_rows(rows, args, approved_taxa):
    """Linhas que ainda precisam de recorte, com os motivos de descarte agregados."""
    counters = dict.fromkeys(SKIP_REASONS, 0)
    pending = []
    for row in rows:
        reason = skip_reason(row, args.dataset, approved_taxa)
        if reason:
            counters[reason] += 1
            continue
        pending.append(row)
    return pending, counters


def process_batch(model, batch, args):
    predictions = model.predict(
        source=[image for _, image in batch],
        imgsz=args.imgsz,
        conf=args.conf,
        classes=[BIRD_CLASS],
        batch=args.batch,
        device=args.device,
        verbose=False,
    )
    if len(predictions) != len(batch):
        raise RuntimeError(
            f"predict devolveu {len(predictions)} resultados para {len(batch)} imagens; "
            "haveria imagens decodificadas descartadas sem recorte"
        )
    crop_updates = set()
    for (row, image), prediction in zip(batch, predictions):
        height, width = image.shape[:2]
        detections = bird_detections(
            prediction.boxes, args.min_bird_size, args.conf, width, height
        )
        if detections:
            if crop_row(row, image, detections, args):
                crop_updates.add((row.get("photo_id") or "").strip())
    return crop_updates


def log_progress(stage, processed, total, counters, started_at):
    elapsed = time.monotonic() - started_at
    rate = processed / elapsed if elapsed > 0 else 0.0
    eta = (total - processed) / rate if rate > 0 else None
    eta_text = f"{eta:.0f}s" if eta is not None else "indisponível"
    print(f"[crop] {stage} processadas={processed}/{total} "
          f"fora_do_crosswalk={counters['outside_crosswalk']} "
          f"sem_raw={counters['missing_raw']} "
          f"ja_com_crop={counters['already_cropped']} "
          f"ilegiveis={counters['unreadable']} "
          f"elapsed={elapsed:.1f}s taxa={rate:.2f}/s eta={eta_text}", flush=True)


def write_manifest_preserving_changes(manifest_path, all_rows, crop_updates):
    try:
        if not manifest_path.is_file():
            raise FileNotFoundError(manifest_path)
        disk_rows = read_manifest(manifest_path)
    except (OSError, UnicodeDecodeError, csv.Error) as error:
        raise RuntimeError(
            f"Não foi possível reler o manifesto para reconciliar {manifest_path}; "
            "os crops já gravados continuam no disco e um rerun pode reconciliar os metadados"
        ) from error

    initial_ids = {(row.get("photo_id") or "").strip() for row in all_rows}
    disk_ids = {(row.get("photo_id") or "").strip() for row in disk_rows}
    crop_rows = {
        (row.get("photo_id") or "").strip(): row
        for row in all_rows
        if (row.get("photo_id") or "").strip() in crop_updates
    }
    merged_rows = []
    for disk_row in disk_rows:
        photo_id = (disk_row.get("photo_id") or "").strip()
        source_row = crop_rows.get(photo_id)
        if source_row is not None:
            disk_row.update({field: source_row.get(field, "") for field in CROP_FIELDS})
        merged_rows.append(disk_row)

    if initial_ids != disk_ids:
        new_lines = sum(
            1 for row in disk_rows
            if (row.get("photo_id") or "").strip() not in initial_ids
        )
        removed_ids = len(initial_ids - disk_ids)
        print(f"[crop] manifesto mudou durante o run: mescladas {new_lines} linhas novas; "
              f"{removed_ids} photo_id removidos no disco", flush=True)
    fields = disk_rows[0].keys() if disk_rows else (all_rows[0].keys() if all_rows else None)
    write_manifest(manifest_path, merged_rows, fields)


def process_rows(model, pending, args, manifest_path, all_rows, counters):
    """Decodifica em blocos de args.batch; cada bloco é liberado antes do próximo decode."""
    total = len(pending)
    started_at = time.monotonic()
    log_progress("início", 0, total, counters, started_at)
    report_interval = max(100, math.ceil(total / 10))
    next_report = report_interval
    processed = 0
    crop_updates = set()
    batch = []
    image = None

    def flush_batch():
        nonlocal batch, image
        if batch:
            crop_updates.update(process_batch(model, batch, args))
            batch, image = [], None

    for row in pending:
        source_path = dataset_file(args.dataset, (row.get("raw_path") or "").strip())
        image = cv2.imread(str(source_path), cv2.IMREAD_COLOR) if source_path else None
        processed += 1
        if image is None:
            counters["unreadable"] += 1
        else:
            batch.append((row, image))
            if len(batch) >= args.batch:
                flush_batch()
        if processed >= next_report:
            flush_batch()
            log_progress("progresso", processed, total, counters, started_at)
            next_report = processed + report_interval
    flush_batch()
    write_manifest_preserving_changes(manifest_path, all_rows, crop_updates)
    log_progress("final", processed, total, counters, started_at)


def main(argv=None):
    args = parse_args(argv)
    validate_args(args)
    manifest_path = (args.dataset / "manifest.csv").resolve()
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Manifesto não encontrado: {manifest_path}")
    if not args.model.is_file():
        raise FileNotFoundError(f"Modelo não encontrado: {args.model}")

    approved_taxa = None
    if not args.all_taxa:
        approved_taxa = load_approved_taxa(args.taxa_crosswalk)

    with manifest_lock(manifest_path):
        rows = read_manifest(manifest_path)
        pending, counters = pending_rows(rows, args, approved_taxa)
        if pending:
            from ultralytics import YOLO

            process_rows(YOLO(str(args.model)), pending, args, manifest_path,
                         all_rows=rows, counters=counters)
        else:
            started_at = time.monotonic()
            log_progress("início", 0, 0, counters, started_at)
            log_progress("final", 0, 0, counters, started_at)


if __name__ == "__main__":
    main()

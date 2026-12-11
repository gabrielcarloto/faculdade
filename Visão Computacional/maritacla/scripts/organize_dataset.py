"""Organiza imagens e caixas em splits YOLO, com revisão manual de quase duplicatas."""

import argparse
import csv
import hashlib
import html
import json
import math
import os
import pathlib
import shutil
import stat
import tempfile
import time

import cv2
import numpy as np

import common
from labels import box_fingerprint, format_yolo_text
from review_state import (
    FilteringError,
    apply_corrections,
    excluded_identifiers,
    splits_available,
    reapply_to_output,
)


SPLITS = ("train", "val", "test")
SPLIT_FRACTIONS = (0.8, 0.1, 0.1)
OUTPUT_ROOT = pathlib.Path(__file__).resolve().parents[1] / "dataset-build"
CANDIDATE_FIELDS = ("photo_id_a", "photo_id_b", "distance", "path_a", "path_b", "decision")
MIN_CROP_CONFIDENCE = 0.5
MIN_BIRD_SIZE = 48
MAX_PHASH_DISTANCE = 6
MAX_PHASH_BUCKET_LOAD = 512
MAX_PHASH_COMPARISONS = 50_000_000
MAX_PHASH_CANDIDATES = 1_000_000
PROGRESS_INTERVAL = 500
OUTPUT_MARKER = ".organize_dataset.json"
OUTPUT_MARKER_VERSION = 1


def progress_due(done, total, last_report, interval=PROGRESS_INTERVAL):
    return done == total or done - last_report >= interval


def format_progress(phase, done, total, elapsed):
    rate = done / elapsed if elapsed > 0 else None
    fields = [f"progresso fase={phase} done={done}/{total if total is not None else '?'}",
              f"elapsed={elapsed:.1f}s"]
    if rate is not None:
        fields.append(f"taxa={rate:.1f}/s")
        if total is not None:
            fields.append(f"ETA={max(0, total - done) / rate:.1f}s")
    return " ".join(fields)


def report_progress(phase, done, total, started_at):
    print(format_progress(phase, done, total, time.monotonic() - started_at), flush=True)


def parse_args():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=("Exemplos: --generate-candidates dataset/near-duplicates.csv; "
                "revise decision como duplicate/distinct e execute com --duplicate-decisions; "
                "use --output-root em caminho novo para staging. O default mantém o destino atual."),
    )
    parser.add_argument("--dataset", type=pathlib.Path, default=common.DATASET_DIR)
    parser.add_argument("--seed", type=int, default=20261102)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--generate-candidates", type=pathlib.Path)
    parser.add_argument("--phash-distance", type=int, choices=range(MAX_PHASH_DISTANCE + 1), default=6,
                        help="distância máxima Hamming do pHash (0..6; 7 buckets garantem cobertura até 6)")
    parser.add_argument("--duplicate-decisions", type=pathlib.Path)
    parser.add_argument("--output-root", type=pathlib.Path)
    return parser.parse_args()


def load_label_map(dataset):
    mapping_path = dataset / "taxa_crosswalk.csv"
    with mapping_path.open(newline="", encoding="utf-8") as source:
        records = list(csv.DictReader(source))
    labels = (dataset.parent / "parassaros.txt").read_text(encoding="utf-8").splitlines()
    mapping = {row["taxon_id"].strip(): row for row in records}
    if len(mapping) != len(records) or not mapping or any(not row["scientific_name"].strip() for row in records):
        raise ValueError(f"{mapping_path} contém taxon_id duplicado ou nome vazio")
    if any(row["generic_label"].strip() not in labels for row in records):
        raise ValueError(f"{mapping_path} contém label fora de parassaros.txt")
    if set(row["generic_label"].strip() for row in records) != set(labels):
        raise ValueError("Toda label de parassaros.txt deve ter táxon no crosswalk")
    if any(sum(row["generic_label"].strip() == label for row in records) > 5 for label in labels):
        raise ValueError("Máximo de cinco táxons por label")
    generic_names = labels
    generic_ids = {name: index for index, name in enumerate(generic_names)}
    return mapping, generic_names, generic_ids


def parse_box_coordinates(raw):
    try:
        if isinstance(raw, dict):
            raw = raw.get("xyxy")
        if not isinstance(raw, (list, tuple)) or len(raw) != 4:
            return None
        x1, y1, x2, y2 = (float(value) for value in raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return (x1, y1, x2, y2) if all(math.isfinite(v) for v in (x1, y1, x2, y2)) else None


def image_boxes(row):
    raw_effective = row.get("_filter_effective_boxes")
    effective = json.loads(raw_effective) if isinstance(raw_effective, str) else None
    if effective is not None:
        try:
            width = float(row.get("orig_width") or 0)
            height = float(row.get("orig_height") or 0)
        except (TypeError, ValueError):
            return []
        if not math.isfinite(width) or not math.isfinite(height) or width <= 0 or height <= 0:
            return []
        boxes = []
        for box in effective:
            x1, y1, x2, y2 = box["xyxy"]
            if not (0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height):
                continue
            boxes.append((
                (x1 + x2) / (2 * width), (y1 + y2) / (2 * height),
                (x2 - x1) / width, (y2 - y1) / height,
            ))
        return boxes
    try:
        parsed_boxes = json.loads(row.get("crop_boxes", ""))
    except (TypeError, json.JSONDecodeError):
        parsed_boxes = None
    legacy_only = not isinstance(parsed_boxes, list) or not parsed_boxes
    if not isinstance(parsed_boxes, list):
        parsed_boxes = []

    try:
        width = float(row.get("orig_width") or 0)
        height = float(row.get("orig_height") or 0)
    except (TypeError, ValueError):
        return []
    if not math.isfinite(width) or not math.isfinite(height) or width <= 0 or height <= 0:
        return []

    boxes = []
    for raw_box in parsed_boxes:
        if not isinstance(raw_box, dict):
            continue
        raw_confidence = raw_box.get("conf")
        if not isinstance(raw_confidence, (int, float, str)) or isinstance(raw_confidence, bool):
            continue
        try:
            confidence = float(raw_confidence)
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(confidence) or confidence < MIN_CROP_CONFIDENCE:
            continue
        coordinates = parse_box_coordinates(raw_box)
        if coordinates is None:
            continue
        if box_fingerprint(row, coordinates) in row.get("_filter_removed_box_fingerprints", set()):
            continue
        x1, y1, x2, y2 = coordinates
        if (x1 < 0 or y1 < 0 or x2 <= x1 or y2 <= y1 or x2 > width or y2 > height
                or min(x2 - x1, y2 - y1) < MIN_BIRD_SIZE):
            continue
        boxes.append((
            (x1 + x2) / (2 * width), (y1 + y2) / (2 * height),
            (x2 - x1) / width, (y2 - y1) / height,
        ))
    if legacy_only:
        coordinates = parse_box_coordinates(row.get("crop_box", "").split(","))
        legacy_confidence = row.get("crop_conf", "").strip()
        confidence_valid = not legacy_confidence
        if legacy_confidence:
            try:
                confidence_valid = (
                    math.isfinite(float(legacy_confidence))
                    and float(legacy_confidence) >= MIN_CROP_CONFIDENCE
                )
            except (ValueError, OverflowError):
                confidence_valid = False
        if coordinates is not None:
            x1, y1, x2, y2 = coordinates
            if box_fingerprint(row, coordinates) in row.get("_filter_removed_box_fingerprints", set()):
                return boxes
            if (confidence_valid and x1 >= 0 and y1 >= 0 and x2 > x1 and y2 > y1 and x2 <= width and y2 <= height
                    and min(x2 - x1, y2 - y1) >= MIN_BIRD_SIZE):
                boxes.append((
                    (x1 + x2) / (2 * width), (y1 + y2) / (2 * height),
                    (x2 - x1) / width, (y2 - y1) / height,
                ))
    return boxes


def source_sha256(path):
    digest = hashlib.sha256()
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as source:
        source_stat = os.fstat(source.fileno())
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest(), (source_stat.st_dev, source_stat.st_ino)


def copy_validated_source(source_path, source_identity, expected_sha256, destination):
    descriptor = os.open(source_path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as source:
        source_stat = os.fstat(source.fileno())
        if (source_stat.st_dev, source_stat.st_ino) != source_identity:
            raise RuntimeError(f"Imagem mudou após validação: {source_path}")
        digest = hashlib.sha256()
        descriptor, temporary_path = tempfile.mkstemp(dir=destination.parent, prefix=".image-")
        try:
            with os.fdopen(descriptor, "wb") as target:
                for chunk in iter(lambda: source.read(1024 * 1024), b""):
                    digest.update(chunk)
                    target.write(chunk)
                if digest.hexdigest() != expected_sha256:
                    raise RuntimeError(f"Conteúdo da imagem mudou após validação: {source_path}")
                os.fchmod(target.fileno(), stat.S_IMODE(source_stat.st_mode))
                os.utime(target.fileno(), ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns))
            os.replace(temporary_path, destination)
        finally:
            if os.path.exists(temporary_path):
                os.unlink(temporary_path)


def load_samples(dataset, mapping):
    started_at = time.monotonic()
    print("fase início=manifesto/hash", flush=True)
    rows = common.read_manifest(dataset / "manifest.csv")
    try:
        exclusions = excluded_identifiers(dataset)
    except FilteringError as error:
        raise ValueError(str(error)) from None
    excluded_ids = exclusions["photo_ids"] | exclusions["stems"]
    excluded_hashes = exclusions["image_sha256"]
    if excluded_ids or excluded_hashes:
        print(f"estado de revisão: {len(excluded_ids)} ids e {len(excluded_hashes)} hashes "
              f"excluídos do output", flush=True)
    if not splits_available(dataset):
        try:
            removed = apply_corrections(dataset, rows)
        except FilteringError as error:
            raise ValueError(str(error)) from None
        if removed:
            print(f"correções de revisão reaplicadas: {removed} caixas removidas", flush=True)
    print(f"manifesto carregado total={len(rows)}", flush=True)
    samples, excluded = [], {"missing_raw": 0, "no_valid_box": 0, "invalid_class": 0,
                             "review_excluded": 0}
    allowed_labels = {item["generic_label"].strip() for item in mapping.values()}
    last_report = 0

    def update_progress(done):
        nonlocal last_report
        if progress_due(done, len(rows), last_report):
            report_progress("manifesto/hash", done, len(rows), started_at)
            last_report = done

    for done, row in enumerate(rows, 1):
        photo_id = pathlib.Path(row.get("photo_id", "")).name
        raw_stem = pathlib.Path(row.get("raw_path", "")).stem
        if (row.get("_filter_excluded") or photo_id in excluded_ids
                or pathlib.Path(photo_id).stem in excluded_ids or raw_stem in excluded_ids):
            excluded["review_excluded"] += 1
            update_progress(done)
            continue
        raw_path = row.get("raw_path", "").strip()
        source_path = (dataset / raw_path).resolve() if raw_path else None
        if source_path is None or not source_path.is_relative_to(dataset.resolve()) or not source_path.is_file():
            excluded["missing_raw"] += 1
            update_progress(done)
            continue
        row["_split_sha256"], identity = source_sha256(source_path)
        if row["_split_sha256"] in excluded_hashes:
            excluded["review_excluded"] += 1
            update_progress(done)
            continue
        row["_raw_file_identity"] = f"{identity[0]}:{identity[1]}"
        row["_raw_source_path"] = str(source_path)
        boxes = image_boxes(row)
        if not boxes:
            excluded["no_valid_box"] += 1
            update_progress(done)
            continue
        try:
            taxon_id = row["taxon_id"].strip()
            if taxon_id not in mapping:
                raise ValueError
            if row.get("taxon_name") and row["taxon_name"].strip() != mapping[taxon_id]["scientific_name"].strip():
                raise ValueError
        except (KeyError, TypeError, ValueError):
            excluded["invalid_class"] += 1
            update_progress(done)
            continue
        box_labels = [box["class_id"] for box in json.loads(row.get("_filter_effective_boxes") or "[]")]
        if not box_labels:
            box_labels = [mapping[taxon_id]["generic_label"].strip()] * len(boxes)
        if len(box_labels) != len(boxes) or any(label not in allowed_labels for label in box_labels):
            excluded["invalid_class"] += 1
            update_progress(done)
            continue
        row["_boxes"] = json.dumps(boxes)
        row["_box_labels"] = json.dumps(box_labels)
        row["_taxon_id"] = taxon_id
        samples.append(row)
        update_progress(done)
    elapsed = time.monotonic() - started_at
    print(f"fase concluída=manifesto/hash done={len(rows)}/{len(rows)} elapsed={elapsed:.1f}s "
          f"amostras={len(samples)} excluídas={sum(excluded.values())}", flush=True)
    return samples, excluded


def perceptual_hash(image_path):
    image = cv2.imread(str(image_path), cv2.IMREAD_GRAYSCALE)
    if image is None:
        return None
    resized = cv2.resize(image, (32, 32), interpolation=cv2.INTER_AREA).astype(np.float32)
    coefficients = cv2.dct(resized)[:8, :8].flatten()
    median = np.median(coefficients[1:])
    bits = coefficients[1:] > median
    value = 0
    for bit in bits:
        value = (value << 1) | int(bit)
    return value


def candidate_pairs(dataset, threshold):
    rows = common.read_manifest(dataset / "manifest.csv")
    hashes = []
    seen = set()
    for row in rows:
        photo_id = row.get("photo_id", "").strip()
        raw_path = row.get("raw_path", "").strip()
        image_path = (dataset / raw_path).resolve() if raw_path else None
        if (not photo_id or photo_id in seen or image_path is None
                or not image_path.is_relative_to(dataset.resolve()) or not image_path.is_file()):
            continue
        seen.add(photo_id)
        image_hash = perceptual_hash(image_path)
        if image_hash is not None:
            hashes.append((photo_id, raw_path, image_hash))

    buckets = {}
    found = set()
    comparisons = 0
    max_bucket_load = 0
    for index, (photo_id, raw_path, image_hash) in enumerate(hashes):
        for part in range(7):
            start = part * 9
            mask = (1 << 9) - 1
            key = (part, (image_hash >> start) & mask)
            bucket = buckets.get(key, ())
            if len(bucket) >= MAX_PHASH_BUCKET_LOAD:
                raise RuntimeError(
                    f"pHash bucket {part} excedeu {MAX_PHASH_BUCKET_LOAD} imagens; "
                    "há risco de comparação quase quadrática. Divida a coleção ou revise os hashes."
                )
            comparisons += len(bucket)
            if comparisons > MAX_PHASH_COMPARISONS:
                raise RuntimeError(
                    f"pHash excedeu {MAX_PHASH_COMPARISONS} comparações; "
                    "a busca por buckets tem pior caso quadrático."
                )
            for other_index in bucket:
                other_id, other_path, other_hash = hashes[other_index]
                distance = (image_hash ^ other_hash).bit_count()
                pair_key = (other_id, photo_id)
                if distance <= threshold and pair_key not in found:
                    if len(found) >= MAX_PHASH_CANDIDATES:
                        raise RuntimeError(
                            f"pHash excedeu {MAX_PHASH_CANDIDATES} pares candidatos; "
                            "reduza o conjunto ou inspecione imagens repetidas em massa."
                        )
                    found.add(pair_key)
                    yield (other_id, photo_id, distance, other_path, raw_path)
            buckets.setdefault(key, []).append(index)
            max_bucket_load = max(max_bucket_load, len(buckets[key]))
    print(f"pHash scan: {len(hashes)} imagens, maior bucket={max_bucket_load}, comparações={comparisons}")


def write_candidate_review(dataset, csv_path, threshold):
    if csv_path.exists() or csv_path.is_symlink():
        raise FileExistsError(f"Arquivo de candidatos já existe: {csv_path}")
    html_path = csv_path.with_suffix(".html")
    if html_path.exists() or html_path.is_symlink():
        raise FileExistsError(f"Folha de revisão já existe: {html_path}")
    pairs = sorted(candidate_pairs(dataset, threshold), key=lambda pair: (pair[2], pair[0], pair[1]))
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=CANDIDATE_FIELDS)
        writer.writeheader()
        writer.writerows(dict(zip(CANDIDATE_FIELDS, (*pair, ""))) for pair in pairs)
    cards = []
    for photo_a, photo_b, distance, path_a, path_b in pairs:
        image_a = (dataset / path_a).resolve().as_uri()
        image_b = (dataset / path_b).resolve().as_uri()
        cards.append(
            f'<article><p>distância {distance}: {html.escape(photo_a)} / {html.escape(photo_b)}</p>'
            f'<img src="{html.escape(image_a, quote=True)}"><img src="{html.escape(image_b, quote=True)}"></article>'
        )
    html_path.write_text(
        '<!doctype html><meta charset="utf-8"><title>Revisão de quase duplicatas</title>'
        '<style>body{font:16px sans-serif}article{border-bottom:1px solid #aaa;padding:12px}img{max-width:45%;max-height:420px;object-fit:contain;margin-right:2%}</style>'
        + "\n".join(cards), encoding="utf-8"
    )
    print(f"{len(pairs)} pares candidatos (pHash <= {threshold}); CSV: {csv_path}; revisão visual: {html_path}")


def confirmed_pairs(path):
    confirmed = []
    with path.open(newline="", encoding="utf-8") as source:
        reader = csv.DictReader(source)
        missing = set(CANDIDATE_FIELDS) - set(reader.fieldnames or ())
        if missing:
            raise ValueError(f"CSV de revisão sem colunas: {sorted(missing)}")
        for line, row in enumerate(reader, 2):
            decision = row["decision"].strip().lower()
            if decision not in ("", "duplicate", "distinct"):
                raise ValueError(f"Decisão inválida na linha {line}: {decision}")
            if decision == "duplicate":
                if not row["photo_id_a"].strip() or not row["photo_id_b"].strip():
                    raise ValueError(f"photo_id vazio na linha {line}")
                confirmed.append((row["photo_id_a"].strip(), row["photo_id_b"].strip()))
    return confirmed


def component_split(rows, seed, duplicate_links=()):
    started_at = time.monotonic()
    union_total = len(rows) + len(duplicate_links)
    print(f"fase início=componentes/union-find total={union_total}", flush=True)
    parents = list(range(len(rows)))

    def root(index):
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    def join(left, right):
        left_root, right_root = root(left), root(right)
        if left_root != right_root:
            parents[right_root] = left_root

    first_seen = {}
    photo_indexes = {}
    last_report = 0
    for index, row in enumerate(rows):
        photo_indexes[row.get("photo_id", "").strip()] = index
        for kind, value in (("observation", row.get("observation_uuid", "").strip()),
                            ("sha256", row["_split_sha256"])):
            if value:
                key = (kind, value)
                if key in first_seen:
                    join(index, first_seen[key])
                else:
                    first_seen[key] = index
        done = index + 1
        if progress_due(done, union_total, last_report):
            report_progress("componentes/union-find", done, union_total, started_at)
            last_report = done
    for link_index, (photo_a, photo_b) in enumerate(duplicate_links, len(rows) + 1):
        if photo_a in photo_indexes and photo_b in photo_indexes:
            join(photo_indexes[photo_a], photo_indexes[photo_b])
        if progress_due(link_index, union_total, last_report):
            report_progress("componentes/union-find", link_index, union_total, started_at)
            last_report = link_index
    print(f"fase concluída=componentes/union-find done={union_total}/{union_total} "
          f"elapsed={time.monotonic() - started_at:.1f}s", flush=True)

    groups_started_at = time.monotonic()
    print(f"fase início=componentes/grupos total={len(rows)}", flush=True)
    groups = {}
    last_report = 0
    for index in range(len(rows)):
        groups.setdefault(root(index), []).append(index)
        done = index + 1
        if progress_due(done, len(rows), last_report):
            report_progress("componentes/grupos", done, len(rows), groups_started_at)
            last_report = done
    print(f"fase concluída=componentes/grupos done={len(rows)}/{len(rows)} "
          f"elapsed={time.monotonic() - groups_started_at:.1f}s componentes={len(groups)}", flush=True)
    ordered = sorted(groups.values(), key=lambda indices: hashlib.sha256(
        f"{seed}:{min(rows[i].get('observation_uuid', '') for i in indices)}:{min(rows[i]['_split_sha256'] for i in indices)}".encode()
    ).hexdigest())
    total = len(rows)
    fractional_targets = [total * fraction for fraction in SPLIT_FRACTIONS]
    targets = [math.floor(target) for target in fractional_targets]
    remainder_order = sorted(
        range(len(SPLITS)),
        key=lambda index: (-(fractional_targets[index] - targets[index]), -index),
    )
    for index in remainder_order[:total - sum(targets)]:
        targets[index] += 1
    assignment, counts = {}, [0, 0, 0]
    split_started_at = time.monotonic()
    print(f"fase início=split componentes={len(ordered)}", flush=True)
    last_report = 0
    for component_index, indices in enumerate(ordered, 1):
        component_size = len(indices)
        split_index = min(
            (candidate for candidate in range(len(SPLITS)) if targets[candidate]),
            key=lambda candidate: ((counts[candidate] + component_size) / targets[candidate], candidate),
        )
        split = SPLITS[split_index]
        counts[split_index] += component_size
        for index in indices:
            assignment[index] = split
        if progress_due(component_index, len(ordered), last_report):
            report_progress("split", component_index, len(ordered), split_started_at)
            last_report = component_index
    print(f"fase concluída=split done={len(ordered)}/{len(ordered)} "
          f"elapsed={time.monotonic() - split_started_at:.1f}s", flush=True)

    splits_by_identity = {}
    for index, row in enumerate(rows):
        for field, value in (("observation_uuid", row.get("observation_uuid", "").strip()),
                             ("sha256", row["_split_sha256"])):
            if value:
                splits_by_identity.setdefault((field, value), set()).add(assignment[index])
    if any(len(splits) > 1 for splits in splits_by_identity.values()):
        raise RuntimeError("Grupo de observação ou SHA-256 atravessa splits")
    for photo_a, photo_b in duplicate_links:
        if (photo_a in photo_indexes and photo_b in photo_indexes
                and assignment[photo_indexes[photo_a]] != assignment[photo_indexes[photo_b]]):
            raise RuntimeError(f"Par duplicate atravessa splits: {photo_a}, {photo_b}")
    return assignment


def write_data_yaml(path, names):
    lines = [f"path: {path.parent.resolve()}", "train: images/train", "val: images/val", "test: images/test", f"nc: {len(names)}", "names:"]
    lines.extend(f"  {index}: {json.dumps(name, ensure_ascii=False)}" for index, name in enumerate(names))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def validate_output_root(output_root, dataset):
    if output_root.is_symlink():
        raise ValueError(f"Output-root não pode ser symlink: {output_root}")
    if output_root.exists() and not output_root.is_dir():
        raise NotADirectoryError(f"Output-root não é diretório: {output_root}")

    existing_parent = output_root.parent
    while not existing_parent.exists():
        parent = existing_parent.parent
        if parent == existing_parent:
            break
        existing_parent = parent
    if not existing_parent.is_dir():
        raise NotADirectoryError(f"Diretório pai do output-root inválido: {existing_parent}")

    resolved_root = output_root.resolve()
    resolved_dataset = dataset.resolve()
    if len(resolved_root.parts) < 4 or os.path.ismount(resolved_root):
        raise ValueError(f"Output-root amplo demais; informe um diretório específico: {resolved_root}")
    if paths_overlap(resolved_root, resolved_dataset):
        raise ValueError(f"Output-root não pode se sobrepor à raiz do dataset: {resolved_root}")
    return resolved_root


def paths_overlap(left, right):
    return left == right or left.is_relative_to(right) or right.is_relative_to(left)


def prepare_output_dirs(output_root, dataset, use_dataset_links):
    output_root = validate_output_root(output_root, dataset)
    targets = {name: output_root / name for name in ("images", "labels", "data.yaml")}
    resolved_dataset = dataset.resolve()
    for name in ("images", "labels"):
        resolved_target = targets[name].resolve()
        if paths_overlap(resolved_target, resolved_dataset):
            raise ValueError(f"Target de output sobrepõe a raiz do dataset: {resolved_target}")

    for name, target in targets.items():
        if target.is_symlink():
            raise ValueError(f"Target de output não pode ser symlink: {target}")
        if name in ("images", "labels") and target.exists() and not target.is_dir():
            raise NotADirectoryError(f"Target de output não é diretório: {target}")
        if name == "data.yaml" and target.exists() and not target.is_file():
            raise FileExistsError(f"Target data.yaml não é arquivo regular: {target}")

    marker_path = output_root / OUTPUT_MARKER
    if marker_path.is_symlink() or marker_path.exists() and not marker_path.is_file():
        raise ValueError(f"Marcador de output inválido: {marker_path}")
    if marker_path.exists():
        try:
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise ValueError(f"Marcador de output inválido: {marker_path}") from error
        if marker != {"version": OUTPUT_MARKER_VERSION, "output_root": str(output_root)}:
            raise ValueError(f"Marcador não pertence a este output-root: {marker_path}")
    elif any(target.exists() for name, target in targets.items() if name in ("images", "labels")):
        raise ValueError(f"Diretórios preexistentes sem marcador de output: {output_root}")

    local_dirs = {name: dataset / name for name in ("images", "labels")}
    backups = {name: dataset / f"{name}-legacy-local" for name in local_dirs}
    existing_links = set()
    if use_dataset_links:
        for name, local_dir in local_dirs.items():
            expected_link = local_dir.is_symlink() and local_dir.resolve() == targets[name].resolve()
            if expected_link:
                existing_links.add(name)
            if (local_dir.is_symlink() and not expected_link
                    or not local_dir.is_symlink() and local_dir.exists() and not local_dir.is_dir()):
                raise FileExistsError(f"Caminho local inesperado; não será alterado: {local_dir}")
            if not expected_link and (backups[name].exists() or backups[name].is_symlink()):
                raise FileExistsError(f"Backup já existe; não será sobrescrito: {backups[name]}")

    output_root.mkdir(parents=True, exist_ok=True)
    if not marker_path.exists():
        marker_path.write_text(json.dumps(
            {"version": OUTPUT_MARKER_VERSION, "output_root": str(output_root)},
            sort_keys=True,
        ) + "\n", encoding="utf-8")
    for name in ("images", "labels"):
        if targets[name].exists():
            shutil.rmtree(targets[name])

    if use_dataset_links:
        for name, local_dir in local_dirs.items():
            if name in existing_links:
                continue
            if local_dir.exists():
                local_dir.rename(backups[name])
            local_dir.symlink_to(output_root / name, target_is_directory=True)

    for name in ("images", "labels"):
        for split in SPLITS:
            (output_root / name / split).mkdir(parents=True)


def write_dataset(dataset, output_root, rows, assignment, mapping, names, generic_ids, use_dataset_links):
    started_at = time.monotonic()
    print(f"fase início=cópia total={len(rows)}", flush=True)
    photo_ids = [pathlib.Path(row.get("photo_id", "")).name for row in rows]
    if any(not photo_id or photo_id in (".", "..") for photo_id in photo_ids):
        raise ValueError("Manifesto contém photo_id inválido")
    if len(photo_ids) != len(set(photo_ids)):
        raise ValueError("Manifesto contém photo_id duplicado; nomes de saída colidiriam")
    prepare_output_dirs(output_root, dataset, use_dataset_links)
    last_report = 0
    for index, row in enumerate(rows):
        photo_id = pathlib.Path(row["photo_id"]).name
        split = assignment[index]
        suffix = pathlib.Path(row["raw_path"]).suffix.lower() or ".jpg"
        copy_validated_source(
            row["_raw_source_path"], tuple(map(int, row["_raw_file_identity"].split(":"))),
            row["_split_sha256"],
            output_root / "images" / split / f"{photo_id}{suffix}",
        )
        boxes = json.loads(row["_boxes"])
        box_labels = json.loads(row["_box_labels"]) if row.get("_box_labels") else [
            mapping[row["_taxon_id"]]["generic_label"].strip()] * len(boxes)
        if len(box_labels) != len(boxes):
            raise ValueError(f"photo_id {photo_id} com número de classes por caixa diferente do de caixas")
        if any(label not in generic_ids for label in box_labels):
            raise ValueError(f"photo_id {photo_id} com classe de caixa fora do mapa de classes")
        label_text = format_yolo_text(boxes, box_labels, generic_ids)
        label_path = output_root / "labels" / split / f"{photo_id}.txt"
        label_path.write_text(label_text, encoding="utf-8")
        done = index + 1
        if progress_due(done, len(rows), last_report):
            report_progress("cópia", done, len(rows), started_at)
            last_report = done
    write_data_yaml(output_root / "data.yaml", names)
    if splits_available(dataset):
        report = reapply_to_output(dataset, output_root)
        print(f"sidecars reaplicados: {len(report['applied'])} edits, "
              f"{len(report['removed'])} exclusões", flush=True)
    print(f"fase concluída=cópia done={len(rows)}/{len(rows)} "
          f"elapsed={time.monotonic() - started_at:.1f}s", flush=True)


def main():
    args = parse_args()
    dataset = args.dataset.resolve()
    if args.phash_distance > MAX_PHASH_DISTANCE:
        raise ValueError(f"--phash-distance deve estar entre 0 e {MAX_PHASH_DISTANCE}")
    if args.generate_candidates:
        if args.generate_candidates.exists() or args.generate_candidates.is_symlink():
            raise FileExistsError(f"Arquivo de candidatos já existe: {args.generate_candidates}")
        write_candidate_review(dataset, args.generate_candidates.resolve(), args.phash_distance)
        return

    output_root = validate_output_root(args.output_root or OUTPUT_ROOT, dataset)

    mapping, names, generic_ids = load_label_map(dataset)
    rows, excluded = load_samples(dataset, mapping)
    duplicate_links = confirmed_pairs(args.duplicate_decisions) if args.duplicate_decisions else []
    assignment = component_split(rows, args.seed, duplicate_links)
    box_count = sum(len(json.loads(row["_boxes"])) for row in rows)
    print(f"{len(rows)} imagens rotuladas, {box_count} caixas, {len(names)} classes genéricas, seed={args.seed}")
    print(f"excluídas: {excluded}; {len(duplicate_links)} pares duplicate confirmados")
    split_counts = {split: sum(value == split for value in assignment.values()) for split in SPLITS}
    print(f"contagens train={split_counts['train']} val={split_counts['val']} "
          f"test={split_counts['test']} total={len(rows)}", flush=True)
    print("verificação: grupos de observação, SHA-256 e duplicate confirmado não cruzam splits")
    if args.dry_run:
        print(f"dry-run: nenhum output escrito; destino selecionado: {output_root}")
        return
    write_dataset(dataset, output_root, rows, assignment, mapping, names, generic_ids,
                  use_dataset_links=args.output_root is None)


if __name__ == "__main__":
    main()

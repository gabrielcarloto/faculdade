"""Helpers de rótulo e fingerprint copiados para o pipeline rodar sem dataset/filtering."""

import hashlib
import json


def format_yolo_text(boxes, box_labels, label_ids):
    if len(boxes) != len(box_labels):
        raise ValueError("número de caixas diferente do número de classes")
    lines = []
    for (center_x, center_y, width, height), label in zip(boxes, box_labels):
        if label not in label_ids:
            raise ValueError(f"classe fora do mapa de classes: {label}")
        lines.append(
            f"{label_ids[label]} {center_x:.6f} {center_y:.6f} {width:.6f} {height:.6f}"
        )
    return "\n".join(lines) + "\n" if lines else ""


def box_fingerprint(row, coords):
    identity = [
        str(row.get("photo_id", "")).strip(),
        str(row.get("taxon_id", "")).strip(),
        str(row.get("generic_label", "")).strip(),
        list(coords),
    ]
    encoded = json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()

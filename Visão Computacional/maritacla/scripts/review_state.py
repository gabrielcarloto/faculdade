"""Estado de revisão opcional: usa dataset/filtering quando disponível."""

import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[1]
DATASET_DIR = PROJECT_DIR / "dataset"
if DATASET_DIR.is_dir():
    sys.path.append(str(DATASET_DIR))  # append: não sombreia pacotes instalados

try:
    import filtering
except ModuleNotFoundError as error:
    if error.name != "filtering":
        raise

    REVIEW_AVAILABLE = False

    class FilteringError(Exception):
        pass

    def excluded_identifiers(dataset):
        return {"photo_ids": set(), "stems": set(), "image_sha256": set()}

    def splits_available(dataset):
        return False

    def apply_corrections(dataset, rows):
        return 0

    def reapply_to_output(dataset, output_root):
        return {"applied": [], "removed": []}

else:
    filtering_path = Path(filtering.__file__).resolve() if filtering.__file__ else None
    if filtering_path is None or not filtering_path.is_relative_to((DATASET_DIR / "filtering").resolve()):
        raise ImportError(
            f"Pacote 'filtering' importado de {filtering_path}; há um pacote de terceiro "
            "no ambiente no lugar de dataset/filtering. Remova-o ou ajuste o PYTHONPATH."
        )

    from filtering import review_db, train_review
    from filtering.store import FilteringError, apply_corrections as _apply_corrections

    REVIEW_AVAILABLE = True

    def excluded_identifiers(dataset):
        return review_db.excluded_identifiers(dataset)

    def splits_available(dataset):
        return train_review.splits_available(dataset)

    def apply_corrections(dataset, rows):
        return _apply_corrections(dataset, rows)

    def reapply_to_output(dataset, output_root):
        return train_review.reapply_to_output(dataset, output_root)

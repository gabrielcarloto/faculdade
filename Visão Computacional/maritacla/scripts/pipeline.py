#!/usr/bin/env python3

import argparse
import os
import shlex
import subprocess
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = Path(__file__).resolve().parent
DATASET_DIR = PROJECT_DIR / "dataset"
STAGES = ("download", "crop", "organize", "train")


def build_parser():
    parser = argparse.ArgumentParser()
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--only", choices=STAGES)
    selection.add_argument("--skip", choices=STAGES, action="append")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--output-root", type=Path, required=True)
    return parser


def stage_command(stage, output_root, python):
    scripts = {
        "download": ("download.py", ()),
        "crop": ("crop_birds.py", ("--dataset", str(DATASET_DIR))),
        "organize": ("organize_dataset.py", ("--dataset", str(DATASET_DIR),
                                                 "--output-root", str(output_root))),
        "train": ("train_yolo.py", ("--data", str(output_root / "data.yaml"),)),
    }
    script, arguments = scripts[stage]
    return [python, str(SCRIPTS_DIR / script), *arguments]


def selected_stages(args):
    stages = [stage for stage in STAGES if not args.only or stage == args.only]
    return [stage for stage in stages if stage not in (args.skip or [])]


def validate_output_root(output_root, source_root):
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
    resolved_source = source_root.resolve()
    if resolved_root == resolved_source or resolved_root.is_relative_to(resolved_source):
        raise ValueError(f"Output-root não pode ser a fonte nem ficar dentro dela: {resolved_root}")
    return resolved_root


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    output_root = args.output_root.expanduser()
    try:
        output_root = validate_output_root(output_root, DATASET_DIR)
    except (NotADirectoryError, ValueError) as error:
        parser.error(str(error))

    python = os.environ.get("PIPELINE_PYTHON") or sys.executable
    for stage in selected_stages(args):
        command = stage_command(stage, output_root, python)
        print(f"=== {stage} ===", flush=True)
        if args.dry_run:
            print(shlex.join(command), flush=True)
            continue

        environment = dict(os.environ, INAT_DATASET_ROOT=str(DATASET_DIR), PYTHONUNBUFFERED="1")
        completed = subprocess.run(command, cwd=SCRIPTS_DIR, env=environment)
        print(f"{stage}: {'ok' if completed.returncode == 0 else 'falhou'}", flush=True)
        if completed.returncode:
            return completed.returncode
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Baixa fotos licenciadas dos táxons aprovados no crosswalk."""

import argparse
import csv
import cv2
import hashlib
import json
import math
import os
import re
import tempfile
import time
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from http.client import IncompleteRead
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from common import DATASET_DIR, MANIFEST, manifest_lock, read_manifest, write_manifest

from review_state import excluded_identifiers

API_BASE = "https://api.inaturalist.org/v1"
S3_HOST = "inaturalist-open-data.s3.amazonaws.com"
LICENSES = {"CC0", "CC-BY", "CC-BY-SA", "CC-BY-NC"}
EXTENSIONS = {"jpg", "jpeg", "png"}
REPORT_FIELDS = ("taxon_id", "scientific_name", "generic_label", "target_contribution",
                 "reused_preexisting", "new_downloaded", "total_usable", "status")
# Fraction keeps the 10% margin exact; 100 * 1.1 as float ceils to 111.
COLLECT_MARGIN = Fraction(11, 10)


def collect_target(target_images):
    """Fotos a coletar por label: meta mais folga para downloads que falham."""
    return math.ceil(target_images * COLLECT_MARGIN)


def fetch_json(url):
    for attempt in range(3):
        try:
            request = Request(url, headers={"User-Agent": "iNaturalist-dataset/1.0"})
            with urlopen(request, timeout=30) as response:
                return json.loads(response.read())
        except (HTTPError, URLError, TimeoutError, json.JSONDecodeError):
            if attempt == 2:
                raise
            time.sleep(2**attempt)


def crosswalk(path=DATASET_DIR / "taxa_crosswalk.csv"):
    labels = (DATASET_DIR.parent / "parassaros.txt").read_text(encoding="utf-8").splitlines()
    with path.open(newline="", encoding="utf-8") as source:
        taxa = list(csv.DictReader(source))
    if not labels or len(labels) != len(set(labels)):
        raise ValueError("parassaros.txt deve conter labels únicos")
    ids = set()
    groups = {label: [] for label in labels}
    for taxon in taxa:
        taxon_id = taxon["taxon_id"].strip()
        label = taxon["generic_label"].strip()
        if not taxon_id.isdigit() or taxon_id in ids:
            raise ValueError(f"taxon_id inválido ou duplicado: {taxon_id}")
        if label not in groups or not taxon["scientific_name"].strip():
            raise ValueError(f"Táxon fora do crosswalk: {taxon}")
        ids.add(taxon_id)
        taxon["taxon_id"] = taxon_id
        taxon["generic_label"] = label
        groups[label].append(taxon)
    if any(not group for group in groups.values()):
        raise ValueError("Toda label genérica deve ter ao menos um táxon")
    if any(len(group) > 5 for group in groups.values()):
        raise ValueError("Máximo de cinco táxons por label")
    return labels, groups


def observations_url(taxon_id, page, per_page):
    query = urlencode({"taxon_id": taxon_id, "place_id": 6878, "quality_grade": "research",
                       "captive": "false", "photos": "true", "photo_license": "any",
                       "per_page": per_page, "page": page, "order_by": "created_at", "order": "desc"})
    return f"{API_BASE}/observations?{query}"


def normalized_license(photo):
    value = str(photo.get("license_code") or photo.get("license") or "").upper().replace("_", "-").strip()
    return {"CC0-1.0": "CC0", "CC-BY-4.0": "CC-BY", "CC-BY-SA-4.0": "CC-BY-SA",
            "CC-BY-NC-4.0": "CC-BY-NC"}.get(value, value)


def photo_extension(url):
    extension = Path(urlsplit(url).path).suffix.lower().lstrip(".")
    return extension if extension in EXTENSIONS else None


def exclusion_sets(root):
    identifiers = excluded_identifiers(root)
    return {"photo_ids": identifiers["photo_ids"], "hashes": identifiers["image_sha256"],
            "stems": identifiers["stems"]}


def excluded_by_review(row, exclusions, root):
    # Candidato ainda sem bytes locais só se liga por photo_id/stem; hash exige linha no
    # manifesto ou arquivo em disco. Não inventar correspondência além desses vínculos.
    photo_id = str(row.get("photo_id", "")).strip()
    if photo_id in exclusions["photo_ids"] or photo_id in exclusions["stems"]:
        return True
    raw_path = str(row.get("raw_path", "")).strip()
    if raw_path and Path(raw_path).stem in exclusions["stems"]:
        return True
    if not exclusions["hashes"]:
        return False
    if any(str(row.get(field, "")).strip() in exclusions["hashes"]
           for field in ("sha256", "image_sha256")):
        return True
    if not raw_path:
        return False
    path = (root / raw_path).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        return False
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return False
    digest = hashlib.sha256()
    with os.fdopen(descriptor, "rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest() in exclusions["hashes"]


def _page_stop_reason(observations, candidate_count, pool, collect, args):
    if not observations:
        return "pagina_vazia"
    if candidate_count >= args.candidates:
        return "limite_candidatos"
    if pool >= collect:
        return "meta_com_margem"
    if len(observations) < args.per_page:
        return "pagina_incompleta"
    return None


def photo_candidates(taxon, args, generic_label="", available=0, candidate_base=0,
                     excluded_ids=frozenset()):
    collect = collect_target(args.target_images)
    candidates, found = [], set()
    for page in range(1, args.max_pages + 1):
        print(f"[download] consultando API label={generic_label} taxon={taxon['taxon_id']} page={page}",
              flush=True)
        observations = (fetch_json(observations_url(taxon["taxon_id"], page, args.per_page)) or {}).get("results", [])
        page_eligible = 0
        for observation in observations:
            if observation.get("quality_grade") != "research" or observation.get("captive") is not False:
                continue
            for photo in observation.get("photos") or []:
                photo_id = str(photo.get("id", ""))
                extension = photo_extension(photo.get("url", ""))
                if (not photo_id.isdigit() or photo_id in found or extension is None
                        or normalized_license(photo) not in LICENSES):
                    continue
                found.add(photo_id)
                if photo_id in excluded_ids:
                    print(f"[download] photo_id={photo_id} status=excluded; candidato ignorado",
                          flush=True)
                    continue
                candidates.append((observation, photo, extension))
                page_eligible += 1
                if len(candidates) >= args.candidates:
                    break
            if len(candidates) >= args.candidates:
                break
        print(f"[download] label={generic_label} taxon={taxon['taxon_id']} page={page} "
              f"observations={len(observations)} eligible_added={page_eligible} "
              f"candidates_total={len(candidates)} quota_available={available}/{args.target_images} "
              f"candidate_pool={available + candidate_base + len(candidates)}/{args.target_images}", flush=True)
        pool = available + candidate_base + len(candidates)
        reason = _page_stop_reason(observations, len(candidates), pool, collect, args)
        if reason is not None:
            print(f"[download] parada label={generic_label} taxon={taxon['taxon_id']} page={page} "
                  f"motivo={reason} pool={pool}/{collect}", flush=True)
            break
    return candidates


def manifest_row(observation, photo, taxon, extension):
    photo_id = str(photo["id"])
    slug = re.sub(r"[^a-z0-9]+", "-", taxon["scientific_name"].lower()).strip("-")
    photo_url = str(photo.get("url", ""))
    return {"photo_id": photo_id, "taxon_id": taxon["taxon_id"], "class_id": "",
            "taxon_name": taxon["scientific_name"], "scientific_name": taxon["scientific_name"],
            "preferred_common_name": taxon.get("preferred_common_name", "").strip(),
            "generic_label": taxon["generic_label"], "taxon_slug": slug,
            "observation_uuid": str(observation.get("uuid", "")),
            "observation_id": str(observation.get("id", "")), "photo_url": photo_url,
            "download_url": f"https://{S3_HOST}/photos/{photo_id}/large.{extension}",
            "raw_path": f"raw/{slug}/{photo_id}.{extension}", "license": normalized_license(photo),
            "status": "downloaded"}


@lru_cache(maxsize=None)
def _decodable_cached(path, size, mtime_ns):
    """Size and mtime are part of the key so a replaced file is decoded again."""
    return cv2.imread(path) is not None


def usable_photo(path):
    if not path.is_file():
        return False
    stat = path.stat()
    return stat.st_size > 0 and _decodable_cached(str(path), stat.st_size, stat.st_mtime_ns)


def download_photo(row, root):
    destination = root / row["raw_path"].strip()
    if usable_photo(destination):
        return "reused"
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=f".{destination.stem}.",
                                         suffix=destination.suffix, delete=False) as temporary:
            temporary_path = Path(temporary.name)
            request = Request(row["download_url"], headers={"User-Agent": "iNaturalist-dataset/1.0"})
            with urlopen(request, timeout=45) as response:
                while chunk := response.read(1024 * 1024):
                    temporary.write(chunk)
        if not usable_photo(temporary_path):
            raise ValueError(f"Imagem inválida para photo_id={row['photo_id']}")
        os.replace(temporary_path, destination)
        return "downloaded"
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def write_report(labels, groups, target, report_path, new_photo_ids, usable_by_taxon):
    """Relatório por táxon a partir do índice de fotos já validado em main.

    `usable_by_taxon` mapeia taxon_id para o set de photo_ids usáveis; nada é
    revalidado em disco aqui.
    """
    entries = []
    for label in labels:
        taxa = groups[label]
        label_total = len(set().union(*(usable_by_taxon.get(taxon["taxon_id"], set())
                                        for taxon in taxa)))
        shortfall = max(0, target - label_total)
        for taxon in taxa:
            photos = usable_by_taxon.get(taxon["taxon_id"], set())
            contributed = len(photos & new_photo_ids)
            total = len(photos)
            entries.append({"taxon_id": taxon["taxon_id"], "scientific_name": taxon["scientific_name"],
                            "generic_label": label, "target_contribution": total,
                            "reused_preexisting": total - contributed, "new_downloaded": contributed,
                            "total_usable": total,
                            "status": "target met" if not shortfall else f"shortfall {shortfall} for {label}"})
    report_path.parent.mkdir(parents=True, exist_ok=True)
    with report_path.open("w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=REPORT_FIELDS)
        writer.writeheader()
        writer.writerows(entries)


def candidates_by_taxon(taxa, args, label, available, excluded_ids=frozenset()):
    """Candidatos por táxon; label que já bateu a meta não consulta a API."""
    if available >= args.target_images:
        print(f"[download] label={label} já tem {available}/{args.target_images} fotos; "
              f"API não consultada", flush=True)
        return {taxon["taxon_id"]: [] for taxon in taxa}
    pools = {}
    candidate_base = 0
    for taxon in taxa:
        pools[taxon["taxon_id"]] = photo_candidates(
            taxon, args, generic_label=label, available=available, candidate_base=candidate_base,
            excluded_ids=excluded_ids,
        )
        candidate_base += len(pools[taxon["taxon_id"]])
    return pools


def download_locked(args, labels, groups):
    print("[download] lendo manifesto e validando fotos raw existentes", flush=True)
    manifest = read_manifest(MANIFEST)
    # A legacy class_id was a popularity rank, never a taxon identity.
    root = Path(os.environ.get("INAT_DATASET_ROOT", DATASET_DIR))
    report = root / "species_download_report.csv"
    approved_taxon_ids = {taxon["taxon_id"] for taxa in groups.values() for taxon in taxa}
    new_photo_ids = set()
    usable_by_taxon, global_photo_ids = {}, set()
    manifest_photo_ids = {(row.get("photo_id") or "").strip() for row in manifest}
    manifest_by_id = {(row.get("photo_id") or "").strip(): row for row in manifest}
    exclusions = exclusion_sets(root)
    excluded_ids = exclusions["photo_ids"] | exclusions["stems"]
    for row in manifest:
        photo_id = (row.get("photo_id") or "").strip()
        taxon_id = (row.get("taxon_id") or "").strip()
        raw_path = (row.get("raw_path") or "").strip()
        if not photo_id or not raw_path:
            continue
        if excluded_by_review(row, exclusions, root):
            print(f"[download] photo_id={photo_id} status=excluded; linha do manifesto ignorada",
                  flush=True)
            continue
        if taxon_id not in approved_taxon_ids:
            # Legacy rows still keep their photo_id out of the candidate pool, but deciding
            # that needs no decode: existing bytes are enough to skip a re-download.
            legacy = root / raw_path
            if legacy.is_file() and legacy.stat().st_size > 0:
                global_photo_ids.add(photo_id)
            continue
        if not usable_photo(root / raw_path):
            continue
        global_photo_ids.add(photo_id)
        usable_by_taxon.setdefault(taxon_id, set()).add(photo_id)
    attempted_photo_ids = set()
    for label in labels:
        taxa = groups[label]
        existing = {photo_id for taxon in taxa for photo_id in usable_by_taxon.get(taxon["taxon_id"], ())}
        print(f"[download] label={label} target={args.target_images} available={len(existing)}", flush=True)
        counts = {taxon["taxon_id"]: {"existing": 0, "downloaded": 0, "reused": 0,
                                      "failures": 0, "excluded": 0}
                  for taxon in taxa}
        for taxon in taxa:
            taxon_ids = usable_by_taxon.get(taxon["taxon_id"], set())
            counts[taxon["taxon_id"]]["existing"] = len(taxon_ids)
            print(f"[download] taxon={taxon['scientific_name']} taxon_id={taxon['taxon_id']} "
                  f"label={label} target={args.target_images} available={len(taxon_ids)} "
                  f"label_available={len(existing)}", flush=True)
        available = candidates_by_taxon(taxa, args, label, len(existing), frozenset(excluded_ids))
        totals = {"downloaded": 0, "reused": 0, "failures": 0, "excluded": 0}
        skipped_elsewhere = 0
        conclusions = 0
        while len(existing) < args.target_images:
            for taxon in taxa:
                pool = available[taxon["taxon_id"]]
                while pool:
                    observation, photo, extension = pool.pop(0)
                    photo_id = str(photo["id"])
                    if photo_id in existing:
                        continue
                    if photo_id in attempted_photo_ids:
                        continue
                    if photo_id in global_photo_ids:
                        # Foto já usada por outra label ou por linha fora do crosswalk.
                        attempted_photo_ids.add(photo_id)
                        skipped_elsewhere += 1
                        continue
                    attempted_photo_ids.add(photo_id)
                    row = manifest_row(observation, photo, taxon, extension)
                    stored_row = manifest_by_id.get(photo_id)
                    if (excluded_by_review(row, exclusions, root)
                            or (stored_row is not None
                                and excluded_by_review(stored_row, exclusions, root))):
                        print(f"[download] photo_id={photo_id} status=excluded; foto não gravada",
                              flush=True)
                        counts[taxon["taxon_id"]]["excluded"] += 1
                        totals["excluded"] += 1
                        break
                    try:
                        download_status = download_photo(row, root)
                    except (HTTPError, URLError, TimeoutError, OSError, IncompleteRead, ValueError):
                        counts[taxon["taxon_id"]]["failures"] += 1
                        totals["failures"] += 1
                    else:
                        row["status"] = download_status
                        if photo_id in manifest_photo_ids:
                            # A re-download replaces the row whose raw file went bad; keep photo_id unique.
                            manifest[:] = [entry for entry in manifest
                                           if (entry.get("photo_id") or "").strip() != photo_id]
                        manifest.append(row)
                        manifest_photo_ids.add(photo_id)
                        existing.add(photo_id)
                        global_photo_ids.add(photo_id)
                        usable_by_taxon.setdefault(taxon["taxon_id"], set()).add(photo_id)
                        if download_status == "downloaded":
                            new_photo_ids.add(photo_id)
                            counts[taxon["taxon_id"]]["downloaded"] += 1
                            totals["downloaded"] += 1
                        elif download_status == "reused":
                            counts[taxon["taxon_id"]]["reused"] += 1
                            totals["reused"] += 1
                    conclusions += 1
                    if conclusions % 25 == 0:
                        print(f"[download] progresso label={label} taxon={taxon['taxon_id']} "
                              f"downloaded={totals['downloaded']} reused={totals['reused']} "
                              f"failures={totals['failures']} quota={len(existing)}/{args.target_images}",
                              flush=True)
                    break
                if len(existing) >= args.target_images:
                    break
            # Candidatos tentados saem do pool, então pool vazio = nada não tentado restou.
            if not any(available[taxon["taxon_id"]] for taxon in taxa):
                break
        for taxon in taxa:
            item = counts[taxon["taxon_id"]]
            usable = item["existing"] + item["downloaded"] + item["reused"]
            print(f"[download] taxon concluído={taxon['scientific_name']} taxon_id={taxon['taxon_id']} "
                  f"available={item['existing']} downloaded={item['downloaded']} reused={item['reused']} "
                   f"failures={item['failures']} excluded={item['excluded']} total={usable}",
                   flush=True)
        deficit = max(0, args.target_images - len(existing))
        skipped_suffix = f" skipped_elsewhere={skipped_elsewhere}" if skipped_elsewhere else ""
        print(f"[download] label concluído={label} total={len(existing)}/{args.target_images} "
               f"downloaded={totals['downloaded']} reused={totals['reused']} failures={totals['failures']} "
               f"excluded={totals['excluded']} deficit={deficit}{skipped_suffix}", flush=True)
        write_manifest(MANIFEST, manifest)
    write_report(labels, groups, args.target_images, report, new_photo_ids, usable_by_taxon)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target-images", type=int, default=1200)
    parser.add_argument("--candidates", type=int, default=5000)
    parser.add_argument("--max-pages", type=int, default=25)
    parser.add_argument("--per-page", type=int, default=200)
    parser.add_argument("--dry-run", action="store_true", help="valida crosswalk e limites sem consultar API")
    args = parser.parse_args(argv)
    if min(args.target_images, args.candidates, args.max_pages, args.per_page) < 1 or args.per_page > 200:
        parser.error("limites positivos; per-page máximo 200")
    labels, groups = crosswalk()
    if args.dry_run:
        print(f"{len(labels)} labels, {sum(map(len, groups.values()))} táxons aprovados; nenhuma API consultada")
        return 0
    with manifest_lock(MANIFEST):
        return download_locked(args, labels, groups)


if __name__ == "__main__":
    raise SystemExit(main())

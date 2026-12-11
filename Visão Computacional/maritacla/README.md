# Maritacla

Treino, detecção e rastreamento de um detector YOLO para aves brasileiras.

Dataset baixado do iNaturalist e treinado com Ultralytics.

## Requisitos

Python >= 3.10

pip install -e .

(opcional) pip install -r requirements-rocm.txt

## Pesos base

`crop_birds.py` usa `yolo26x.pt` (COCO) na raiz do repositório; baixe antes de rodar o pipeline ou passe `--model <caminho>`. Os presets de `train_yolo.py` usam `yolo26n.pt`/`yolo26s.pt`, baixados automaticamente pelo Ultralytics.

## Pipeline

python scripts/pipeline.py --output-root <dir>

`--dry-run` mostra os comandos sem executar.

## Detecção e rastreamento

python detect.py --model <run> --video <arquivo.mp4>

`--model` é o nome do run em `dataset/runs/`. Opções: `--conf`, `--grid`, `--weights`.

## Resultados

Valores da melhor época.

| run          | modelo base | épocas | precision | recall | mAP50 | mAP50-95 |
| ------------ | ----------- | ------ | --------- | ------ | ----- | -------- |
| `nano-top`   | yolo26n     | 30     | 0,840     | 0,825  | 0,881 | 0,769    |
| `small-top`  | yolo26s     | 30     | 0,890     | 0,852  | 0,910 | 0,815    |
| `medium-top` | yolo26m     | 30     | 0,895     | 0,872  | 0,925 | 0,834    |

#!/usr/bin/env python3
"""Treina YOLO no dataset de aves com presets, retry de OOM e retomada."""

import argparse
import gc
import math
import os
import random
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from augmentation import processar_imagem
from ultralytics.models.yolo.detect import DetectionTrainer

SCRIPT_DIR = Path(__file__).resolve().parent
DATASET_DIR = SCRIPT_DIR.parent / "dataset"
RUNS_DIR = DATASET_DIR / "runs"
MIN_IMGSZ = 320
MAX_TENTATIVAS_EXTRA = 10

PRESETS = {
    "quick": {
        "model": "yolo26n.pt",
        "epochs": 12,
        "imgsz": 512,
        "batch": 0.8,
        "eta": "~1h",
    },
    "balanced": {
        "model": "yolo26n.pt",
        "epochs": 38,
        "imgsz": 640,
        "batch": 0.8,
        "eta": "~3h",
    },
    "small": {
        "model": "yolo26s.pt",
        "epochs": 20,
        "imgsz": 640,
        "batch": 12,
        "eta": "~4h",
    },
    "max": {
        "model": "yolo26n.pt",
        "epochs": 65,
        "imgsz": 640,
        "batch": 0.8,
        "eta": "~5h",
    },
}


@dataclass
class TrainConfig:
    preset: str
    model: str
    epochs: int
    imgsz: int
    batch: int | float
    device: str
    device_override: str | None
    workers: int
    cache: str | bool
    name: str
    amp: bool | str
    compile: bool
    resume: bool
    resume_checkpoint: Path | None
    warmup_epochs: int
    data: Path
    patience: int = 5
    project: Path = RUNS_DIR
    val: bool = True
    batch_override: int | float | None = None

    @property
    def output_dir(self):
        return self.project / self.name


@dataclass
class TrainOutcome:
    batch: int | float
    imgsz: int
    attempts: int


class OutOfMemoryAbort(RuntimeError):
    pass


class NonFiniteMetricsAbort(Exception):
    pass


def valor_e_finito(valor):
    """Testa finitude de escalares, tensores e sequências sem importar torch no módulo."""
    if valor is None:
        return True
    if hasattr(valor, "isfinite") and hasattr(valor, "all"):
        return bool(valor.isfinite().all())
    if isinstance(valor, dict):
        return all(valor_e_finito(item) for item in valor.values())
    if isinstance(valor, (list, tuple)):
        return all(valor_e_finito(item) for item in valor)
    try:
        return math.isfinite(valor)
    except (TypeError, ValueError):
        return True


class OnlineImageAugmentation:
    def __call__(self, labels):
        if random.random() < 0.1:
            labels["img"] = processar_imagem(labels["img"])
        return labels


class AugmentedDetectionTrainer(DetectionTrainer):
    def _add_online_augmentation(self, dataset):
        transforms = dataset.transforms.transforms
        if not any(
            isinstance(transform, OnlineImageAugmentation) for transform in transforms
        ):
            transforms.insert(-1, OnlineImageAugmentation())

    def build_dataset(self, img_path, mode="train", batch=None):
        dataset = super().build_dataset(img_path, mode, batch)
        if mode == "train":
            # A lista interna permite inserir antes de Format, enquanto a imagem ainda está em BGR/HWC.
            self._add_online_augmentation(dataset)
        return dataset

    def _close_dataloader_mosaic(self):
        super()._close_dataloader_mosaic()
        self._add_online_augmentation(self.train_loader.dataset)

    def save_metrics(self, metrics):
        valores = {
            "loss_items": getattr(self, "loss_items", None),
            "tloss": getattr(self, "tloss", None),
            "loss": getattr(self, "loss", None),
            **{f"metrics/{chave}": valor for chave, valor in (metrics or {}).items()},
            **{
                f"lr/{chave}": valor
                for chave, valor in (getattr(self, "lr", None) or {}).items()
            },
        }
        ruins = [chave for chave, valor in valores.items() if not valor_e_finito(valor)]
        if ruins:
            raise NonFiniteMetricsAbort(
                "configuração incompatível: valores não-finitos em "
                + ", ".join(ruins)
                + "; ajuste batch/amp/imgsz/lr"
            )
        super().save_metrics(metrics)

    def _handle_nan_recovery(self, *args, **kwargs):
        perda = getattr(self, "loss", None)
        fitness = getattr(self, "fitness", None)
        if (perda is not None and not valor_e_finito(perda)) or (
            fitness is not None and not valor_e_finito(fitness)
        ):
            raise NonFiniteMetricsAbort(
                "configuração incompatível: loss/fitness não-finito detectado; "
                "ajuste batch/amp/imgsz/lr"
            )
        return False

    def final_eval(self):
        super().final_eval()
        resultados = getattr(getattr(self, "metrics", None), "results_dict", None) or {}
        valores = {f"metrics/{chave}": item for chave, item in resultados.items()}
        ruins = [chave for chave, valor in valores.items() if not valor_e_finito(valor)]
        if ruins:
            raise NonFiniteMetricsAbort(
                "configuração incompatível: valores não-finitos na validação final em "
                + ", ".join(ruins)
                + "; ajuste batch/amp/imgsz/lr"
            )


def batch_label(batch):
    return "auto" if batch == -1 else str(batch)


def parse_batch(value):
    text = str(value).strip().lower()
    if text == "auto":
        return -1
    try:
        number = int(text)
    except ValueError:
        try:
            number = float(text)
        except ValueError:
            raise argparse.ArgumentTypeError(
                "batch deve ser inteiro positivo, fração entre 0 e 1, ou 'auto'"
            ) from None
        if not math.isfinite(number) or not 0 < number <= 1:
            raise argparse.ArgumentTypeError("batch fracionário deve estar entre 0 e 1")
        return number
    if number == -1 or number > 0:
        return number
    raise argparse.ArgumentTypeError("batch inteiro deve ser -1 ou positivo")


def parse_warmup(value):
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("warmup deve ser inteiro >= 0") from None
    if number < 0:
        raise argparse.ArgumentTypeError("warmup deve ser inteiro >= 0")
    return number


def clamp_warmup(epochs, warmup):
    return min(warmup, max(0, epochs - 1))


def build_parser():
    preset_help = "\n".join(
        f"  {name:<9} {cfg['model']:<12} {cfg['epochs']:>2} épocas  {cfg['imgsz']}px  "
        f"batch={cfg['batch']:<2}  {cfg['eta']} estimado"
        for name, cfg in PRESETS.items()
    )
    parser = argparse.ArgumentParser(
        description="Treina YOLO no dataset de aves com retry de OOM e retomada.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            f"Presets e durações estimadas (não garantidas):\n{preset_help}\n"
            "Patience=5 costuma não parar um benchmark de 5 épocas antes do fim."
        ),
    )
    parser.add_argument("--preset", choices=PRESETS, default="balanced")
    parser.add_argument(
        "--data",
        type=Path,
        required=True,
        help="obrigatório: use o data.yaml gerado pelo organize_dataset.py",
    )
    parser.add_argument(
        "--patience", type=int, default=5, help="épocas sem melhoria antes de parar"
    )
    parser.add_argument(
        "--model", default=None, help="pesos .pt; sobrescreve o modelo do preset"
    )
    parser.add_argument(
        "--epochs", type=int, default=None, help="sobrescreve as épocas do preset"
    )
    parser.add_argument(
        "--warmup", type=parse_warmup, default=1, help="épocas de warmup (default: 1)"
    )

    parser.add_argument(
        "--validation",
        action=argparse.BooleanOptionalAction,
        default=True,
    )
    parser.add_argument(
        "--watchdog",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="supervisiona o treino e retoma após falhas (default: ligado)",
    )

    parser.add_argument(
        "--imgsz",
        type=int,
        default=None,
        help="sobrescreve o tamanho de imagem do preset",
    )
    parser.add_argument(
        "--batch",
        type=parse_batch,
        default=None,
        help="sobrescreve o batch; aceite inteiro, fração positiva ou 'auto'",
    )
    parser.add_argument(
        "--batch-override", type=parse_batch, default=None, help=argparse.SUPPRESS
    )
    parser.add_argument(
        "--device", default=None, help="ex.: 0 ou cpu (default: GPU disponível ou cpu)"
    )
    parser.add_argument(
        "--workers", type=int, default=4, help="workers do DataLoader (default: 4)"
    )
    parser.add_argument("--compile", action="store_true")
    parser.add_argument(
        "--cache",
        choices=("false", "ram", "disk"),
        default="false",
        help="cache do dataset (default: false)",
    )
    parser.add_argument(
        "--name", default=None, help="nome da execução (default: <preset>-<timestamp>)"
    )
    parser.add_argument("--amp", help="liga AMP")
    parser.add_argument(
        "--resume",
        metavar="LAST_PT",
        default=None,
        help="retoma uma execução a partir do caminho completo para weights/last.pt",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="carrega o modelo e mostra config sem treinar",
    )
    return parser


def resolve_model(name):
    path = Path(name).expanduser()
    if path.is_absolute():
        return str(path)
    for base in (DATASET_DIR.parent, Path.cwd(), DATASET_DIR):
        candidate = base / path
        if candidate.exists():
            return str(candidate.resolve())
    return name


def has_cuda():
    try:
        import torch
    except ImportError:
        return False
    return torch.cuda.is_available()


def resolve_resume_checkpoint(value):
    checkpoint = Path(value).expanduser().resolve()
    if not checkpoint.is_file():
        raise ValueError(f"checkpoint não encontrado: {checkpoint}")
    if checkpoint.name != "last.pt" or checkpoint.parent.name != "weights":
        raise ValueError(
            "informe o checkpoint last.pt dentro da pasta weights da execução, "
            "por exemplo: runs/nome-da-execucao/weights/last.pt"
        )
    return checkpoint


def read_checkpoint_epoch(path):
    """Lê a época gravada no checkpoint pela CPU; None se ausente ou ilegível."""
    import torch

    try:
        return int(torch.load(path, map_location="cpu", weights_only=False)["epoch"])
    except Exception:
        return None


def read_checkpoint_train_args(path):
    """Lê train_args do checkpoint pela CPU para basear a degradação de batch."""
    import torch

    try:
        return torch.load(path, map_location="cpu", weights_only=False)["train_args"]
    except Exception:
        return {}


def resolve_free_run_name(base):
    """Resolve base, base-2, base-3... livre, na convenção do Ultralytics."""
    if not (RUNS_DIR / base).exists():
        return base
    for numero in range(2, 9999):
        candidato = f"{base}-{numero}"
        if not (RUNS_DIR / candidato).exists():
            return candidato
    raise RuntimeError(f"não foi possível resolver nome livre para {base}")


def decide_after_failure(
    exit_code, epoch_before, epoch_after, best_epoch, stale_failures
):
    """Decide a ação após falha do filho; retorna (ação, melhor_epoch, falhas)."""
    melhor = -1 if best_epoch is None else best_epoch
    anterior = -1 if epoch_before is None else epoch_before
    if exit_code == 0:
        return "success", melhor, stale_failures
    if exit_code in (2, 3):
        return "abort", melhor, stale_failures
    if epoch_after is None:
        return "abort", melhor, stale_failures
    if epoch_after > melhor:
        return "retry", epoch_after, 0
    falhas = stale_failures + 1
    base = max(melhor, anterior, epoch_after)
    if falhas >= 2:
        return "abort", base, falhas
    return "retry", base, falhas


def degradar_batch_checkpoint(batch):
    """Reduz pela metade o batch gravado no checkpoint; None se não há mais reduzir."""
    if batch is None or isinstance(batch, bool) or not isinstance(batch, (int, float)):
        return None
    if isinstance(batch, int):
        if batch > 1:
            return max(1, batch // 2)
        return None
    if 0 < batch <= 1:
        return max(0.1, batch / 2) if batch > 0.1 else None
    return None


def treino_concluido(run_dir, epoch_after):
    """Só considera concluído quando o checkpoint foi stripado no encerramento."""
    run_dir = Path(run_dir)
    return (
        read_checkpoint_epoch(run_dir / "weights" / "last.pt") == -1
        and (run_dir / "weights" / "best.pt").exists()
    )


def epocas_completas_sem_strip(run_dir, epoch_after):
    """Épocas terminaram, mas falta o encerramento; retomar aqui iniciaria run novo."""
    if epoch_after is None:
        return False
    run_dir = Path(run_dir)
    if read_checkpoint_epoch(run_dir / "weights" / "last.pt") == -1:
        return False
    epochs = read_checkpoint_train_args(run_dir / "weights" / "last.pt").get("epochs")
    if epochs is None:
        return False
    try:
        return epoch_after >= int(epochs) - 1
    except (TypeError, ValueError):
        return False


def encerramento_incompleto(run_dir, epoch_after):
    """Encerramento começou sem strip completo; retomar iniciaria treino novo."""
    run_dir = Path(run_dir)
    if read_checkpoint_epoch(run_dir / "weights" / "last.pt") == -1:
        return not (run_dir / "weights" / "best.pt").exists()
    return epocas_completas_sem_strip(run_dir, epoch_after)


def avisar_final_incompleto(prefixo="[watchdog] abortando: "):
    print(
        prefixo
        + "encerramento incompleto: --resume não é seguro aqui e --epochs também não "
        "resolve (a lib ignoraria epochs no resume e iniciaria treino novo, "
        "truncando o CSV); para mudar o número de épocas, faça um treino novo em "
        "outra pasta"
    )


def log_supervisor(watch_dir, mensagem):
    """Registra em supervisor.log as decisões do watchdog."""
    watch_dir.mkdir(parents=True, exist_ok=True)
    with (watch_dir / "supervisor.log").open("a", encoding="utf-8") as arquivo:
        arquivo.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {mensagem}\n")


def resolve_config(args, cuda_available=None, timestamp=None):
    base = PRESETS[args.preset]
    if cuda_available is None:
        cuda_available = False if str(args.device).lower() == "cpu" else has_cuda()

    stamp = timestamp or time.strftime("%Y%m%d-%H%M%S")
    resume_checkpoint = resolve_resume_checkpoint(args.resume) if args.resume else None

    if resume_checkpoint:
        # A estrutura padrão do Ultralytics é <project>/<name>/weights/last.pt.
        # Reutilizamos o project/name originais; não criamos uma nova execução.
        run_dir = resume_checkpoint.parent.parent
        project = run_dir.parent
        name = run_dir.name
        model = str(resume_checkpoint)
    else:
        project = RUNS_DIR
        name = args.name or f"{args.preset}-{stamp}"
        model = resolve_model(args.model or base["model"])

    epochs = args.epochs if args.epochs is not None else base["epochs"]
    return TrainConfig(
        preset=args.preset,
        model=model,
        epochs=epochs,
        imgsz=args.imgsz if args.imgsz is not None else base["imgsz"],
        batch=args.batch if args.batch is not None else base["batch"],
        device=args.device or ("0" if cuda_available else "cpu"),
        device_override=args.device,
        workers=args.workers,
        cache=False if args.cache == "false" else args.cache,
        name=name,
        amp=args.amp,
        compile=False,
        resume=resume_checkpoint is not None,
        resume_checkpoint=resume_checkpoint,
        warmup_epochs=clamp_warmup(epochs, args.warmup),
        project=project,
        data=args.data.expanduser().resolve(),
        patience=args.patience,
        val=args.validation,
        batch_override=getattr(args, "batch_override", None),
    )


def print_config(config):
    print("=== Configuração do treino ===")
    print(f"Preset: {config.preset}")

    if config.resume:
        print(f"Checkpoint: {config.resume_checkpoint}")
        print("Configurações: restauradas do checkpoint pelo Ultralytics")
        print("Patience: restaurada do checkpoint; --patience não altera retomada")
        if config.device_override is not None:
            print(f"Device override: {config.device_override}")
        print(f"Saída original: {config.output_dir}")
        print("Retry automático de OOM: ativado (batch/imagem do checkpoint)")
        return

    print(f"Modelo: {config.model}")
    print(f"Device: {config.device}")
    print(
        f"Épocas: {config.epochs} | imgsz: {config.imgsz} | batch: {batch_label(config.batch)} | "
        f"workers: {config.workers} | cache: {config.cache} | "
        f"AMP: {'ligado' if config.amp else 'desligado'}"
    )
    print(f"Warmup: {config.warmup_epochs} época(s)")
    print(f"Saída: {config.output_dir}")


def check_model(model):
    from ultralytics import YOLO

    net = YOLO(str(model))
    return len(getattr(net, "names", None) or {})


def is_oom_error(error):
    message = str(error).lower()
    return (isinstance(error, RuntimeError) and "out of memory" in message) or (
        "outofmemoryerror" in type(error).__name__.lower()
    )


def degrade_config(batch, imgsz):
    if batch > 1:
        return batch // 2, imgsz
    if batch == -1:
        return 1, imgsz
    if 0 < batch < 1:
        if imgsz > MIN_IMGSZ:
            return batch, max(MIN_IMGSZ, imgsz - 32)
        return None
    if imgsz > MIN_IMGSZ:
        return 1, max(MIN_IMGSZ, imgsz - 32)
    return None


def clear_gpu_cache():
    gc.collect()
    try:
        import torch
    except ImportError:
        return
    if torch.cuda.is_available():
        torch.cuda.empty_cache()


def train_with_oom_retry(
    train_fn, batch, imgsz, log=print, clear_cache=clear_gpu_cache, concluido=None
):
    attempts = 0
    while True:
        attempts += 1
        log(f"[treino] tentativa {attempts}: batch={batch_label(batch)} imgsz={imgsz}")
        try:
            train_fn(batch, imgsz)
            return TrainOutcome(batch, imgsz, attempts)
        except NonFiniteMetricsAbort:
            raise
        except Exception as error:
            if not is_oom_error(error):
                raise
            log(f"[treino] OOM na tentativa {attempts}: {error}")
            clear_cache()
            if concluido is not None and concluido():
                raise OutOfMemoryAbort(
                    "OOM durante o encerramento, após todas as épocas; não vou retomar "
                    "para não sobrescrever o run — os pesos e métricas já estão na pasta"
                ) from error
            next_config = degrade_config(batch, imgsz)
            if next_config is None:
                raise OutOfMemoryAbort(
                    "OOM no limite de retry; libere VRAM ou use outro device"
                ) from error
            batch, imgsz = next_config
            log(f"[treino] reduzindo para batch={batch_label(batch)} imgsz={imgsz}")


def run_training(config):
    from ultralytics import YOLO

    def train_attempt(batch, imgsz):
        if config.resume:
            # O checkpoint já traz arquitetura, dados, época, otimizador e scheduler.
            # save_dir explícito impede o Ultralytics de derivar a pasta do checkpoint
            # e de incrementar o nome com -2; exist_ok não é override aceito no resume.
            kwargs = {
                "trainer": AugmentedDetectionTrainer,
                "resume": True,
                "save_dir": str(config.output_dir),
                "batch": batch,
                "imgsz": imgsz,
            }
            if config.device_override is not None:
                kwargs["device"] = config.device_override
            model = YOLO(str(config.resume_checkpoint))
        else:
            kwargs = {
                "trainer": AugmentedDetectionTrainer,
                "data": str(config.data),
                "epochs": config.epochs,
                "warmup_epochs": config.warmup_epochs,
                "imgsz": imgsz,
                "batch": batch,
                "device": config.device,
                "workers": config.workers,
                "project": str(config.project),
                "name": config.name,
                "exist_ok": False,
                "cache": config.cache,
                "verbose": True,
                "amp": config.amp,
                "resume": False,
                "compile": True,
                "patience": config.patience,
                "val": config.val,
            }
            model = YOLO(str(config.model))
        model.train(**kwargs)

    if config.resume:
        train_args = read_checkpoint_train_args(config.resume_checkpoint)
        batch = (
            config.batch_override
            if config.batch_override is not None
            else train_args.get("batch", config.batch)
        )
        imgsz = train_args.get("imgsz", config.imgsz)
    else:
        batch, imgsz = config.batch, config.imgsz

    return train_with_oom_retry(
        train_attempt,
        batch,
        imgsz,
        concluido=lambda: treino_concluido(config.output_dir, None),
    )


def run_supervisor(args, argv, config):
    import subprocess
    import threading

    if config.resume:
        run_dir = config.output_dir
        child_argv = list(argv)
    else:
        base = args.name or f"{args.preset}-{time.strftime('%Y%m%d-%H%M%S')}"
        nome = resolve_free_run_name(base)
        consulta = argparse.Namespace(**vars(args))
        consulta.name = nome
        run_dir = resolve_config(consulta).output_dir
        child_argv = list(argv) + ["--name", nome]

    cmd_base = [sys.executable, sys.argv[0], *child_argv, "--no-watchdog"]
    env = dict(os.environ, PYTHONUNBUFFERED="1")
    watch_dir = run_dir / "watchdog"
    melhor_epoch = -1
    falhas_sem_progresso = 0
    batch_override = None
    tentativa = 0

    print(f"[watchdog] supervisor ativo; saída: {run_dir}")
    limite_tentativas = config.epochs + MAX_TENTATIVAS_EXTRA
    while True:
        tentativa += 1
        if tentativa > limite_tentativas:
            log_supervisor(
                watch_dir,
                f"tentativa={tentativa} decisao=abort motivo=limite_tentativas",
            )
            print(
                f"[watchdog] abortando: {tentativa} tentativas excedem o limite de "
                f"{limite_tentativas}"
            )
            return 4
        last_pt = run_dir / "weights" / "last.pt"
        epoch_before = read_checkpoint_epoch(last_pt)
        if epoch_before is not None:
            melhor_epoch = max(melhor_epoch, epoch_before)
        if treino_concluido(run_dir, epoch_before):
            print(
                "[watchdog] run já concluído: todas as épocas e a validação final "
                "já estão gravadas; sem relançar filho"
            )
            return 0
        if encerramento_incompleto(run_dir, epoch_before):
            avisar_final_incompleto()
            return 4
        cmd = list(cmd_base)
        if batch_override is not None:
            cmd += ["--batch-override", str(batch_override)]
        if tentativa > 1:
            cmd += ["--resume", str(last_pt)]
        print(
            f"[watchdog] tentativa {tentativa}: epoch antes={epoch_before} "
            f"melhor={melhor_epoch}"
        )

        # O log temporário fica fora da pasta da execução para que o filho ainda
        # veja o nome como livre e não incrementá-lo antes de criar a pasta.
        RUNS_DIR.mkdir(parents=True, exist_ok=True)
        temporario = RUNS_DIR / f".watchdog-{run_dir.name}-{tentativa:02d}.log"
        with temporario.open("w", encoding="utf-8") as arquivo:
            processo = subprocess.Popen(
                cmd,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            saida = processo.stdout
            assert saida is not None  # PIPE sempre cria o pipe de leitura
            interrompido = []
            finalizado = []

            def copiar_saida():
                try:
                    for linha in saida:
                        if finalizado:
                            break
                        arquivo.write(linha)
                        arquivo.flush()
                        print(linha, end="", flush=True)
                except KeyboardInterrupt:
                    interrompido.append(True)
                finally:
                    if not finalizado:
                        arquivo.flush()

            leitor = threading.Thread(target=copiar_saida, daemon=True)
            leitor.start()
            codigo = None
            try:
                while codigo is None:
                    try:
                        codigo = processo.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        if interrompido:
                            break
                leitor.join(timeout=10)
            except KeyboardInterrupt:
                interrompido.append(True)
            finalizado.append(True)
            if interrompido:
                processo.terminate()
                if codigo is None:
                    try:
                        processo.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        processo.kill()
                        processo.wait()
                leitor.join(timeout=10)
                log_supervisor(watch_dir, f"tentativa={tentativa} decisao=interrompido")
                temporario.unlink(missing_ok=True)
                print("[watchdog] interrompido; filho encerrado, sem retentar")
                return 130

        watch_dir.mkdir(parents=True, exist_ok=True)
        temporario.replace(watch_dir / f"attempt-{tentativa:02d}.log")
        epoch_after = read_checkpoint_epoch(last_pt)
        print(
            f"[watchdog] tentativa {tentativa}: exit={codigo} epoch depois={epoch_after}"
        )
        log_supervisor(
            watch_dir,
            f"tentativa={tentativa} epoch_antes={epoch_before} "
            f"epoch_depois={epoch_after} exit={codigo}",
        )

        if codigo == 0:
            log_supervisor(watch_dir, f"tentativa={tentativa} decisao=sucesso")
            print("[watchdog] treino concluído")
            return 0
        if codigo in (2, 3):
            motivo = "OOM" if codigo == 2 else "NaN"
            log_supervisor(
                watch_dir, f"tentativa={tentativa} decisao=abort motivo={motivo}"
            )
            print(f"[watchdog] abortando: {motivo}")
            return codigo
        if treino_concluido(run_dir, epoch_after):
            log_supervisor(
                watch_dir,
                f"tentativa={tentativa} decisao=sucesso motivo=epocas_concluidas",
            )
            print("[watchdog] todas as épocas completaram; falha no encerramento")
            print("[watchdog] treino concluído")
            return 0
        if encerramento_incompleto(run_dir, epoch_after):
            log_supervisor(
                watch_dir,
                f"tentativa={tentativa} decisao=abort motivo=encerramento_incompleto",
            )
            avisar_final_incompleto()
            return 4
        if codigo < 0 or codigo == 137:
            base_batch = (
                batch_override
                if batch_override is not None
                else read_checkpoint_train_args(last_pt).get("batch")
            )
            if base_batch is None:
                log_supervisor(
                    watch_dir,
                    f"tentativa={tentativa} decisao=abort motivo=oom_killer_sem_batch",
                )
                print(
                    "[watchdog] abortando: OOM-killer detectado, mas o checkpoint não "
                    "permite descobrir o batch atual. Reduza --batch manualmente e rode de novo."
                )
                return 2
            novo_batch = degradar_batch_checkpoint(base_batch)
            if novo_batch is None:
                log_supervisor(
                    watch_dir,
                    f"tentativa={tentativa} decisao=abort motivo=oom_killer_limite batch={batch_label(base_batch)}",
                )
                print(
                    f"[watchdog] abortando: OOM-killer com batch={batch_label(base_batch)} "
                    "no limite; reduza --batch ou libere VRAM"
                )
                return 2
            batch_override = novo_batch
            log_supervisor(
                watch_dir,
                f"tentativa={tentativa} oom_killer exit={codigo} "
                f"batch_degradado={batch_label(novo_batch)}",
            )
            print(f"[watchdog] OOM-killer; próximo batch={batch_label(novo_batch)}")
            continue
        if epoch_after is None:
            log_supervisor(
                watch_dir,
                f"tentativa={tentativa} decisao=abort motivo=checkpoint_ilegivel",
            )
            print(f"[watchdog] abortando: checkpoint não retomável em {last_pt}")
            return 4

        acao, melhor_epoch, falhas_sem_progresso = decide_after_failure(
            codigo, epoch_before, epoch_after, melhor_epoch, falhas_sem_progresso
        )
        log_supervisor(
            watch_dir,
            f"tentativa={tentativa} decisao={acao} melhor_epoch={melhor_epoch} "
            f"falhas_sem_progresso={falhas_sem_progresso}",
        )
        if acao == "abort":
            print(
                f"[watchdog] abortando: {falhas_sem_progresso} falhas consecutivas "
                "sem progresso"
            )
            return 4
        print(f"[watchdog] retentando (sem progresso={falhas_sem_progresso})")


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.patience < 0:
        parser.error("--patience deve ser >= 0")

    try:
        config = resolve_config(args)
    except ValueError as error:
        parser.error(str(error))

    if config.resume and args.name and args.name != config.name:
        print(
            f"AVISO: --name={args.name} ignorado na retomada; "
            f"a pasta vem do checkpoint: {config.output_dir}"
        )

    print_config(config)

    if args.watchdog and not args.dry_run:
        return run_supervisor(
            args, list(argv if argv is not None else sys.argv[1:]), config
        )

    if not config.resume and config.warmup_epochs != args.warmup:
        print(
            f"AVISO: warmup limitado a {config.warmup_epochs} (epochs={config.epochs})."
        )

    if args.dry_run:
        try:
            class_count = check_model(config.model)
        except Exception as error:
            print(f"ERRO: não foi possível carregar o modelo {config.model}: {error}")
            return 1
        print(f"Modelo OK: {config.model} ({class_count} classes de origem)")
        print("Dry-run: nenhum treino executado.")
        return 0

    if config.resume and treino_concluido(config.output_dir, None):
        print(
            "Run já concluído: todas as épocas e a validação final já estão gravadas; "
            "nada a fazer"
        )
        return 0
    if config.resume and encerramento_incompleto(config.output_dir, None):
        avisar_final_incompleto("[treino] abortando: ")
        return 4

    try:
        outcome = run_training(config)
    except NonFiniteMetricsAbort as error:
        print(f"ERRO: configuração incompatível (batch/amp/imgsz/lr): {error}")
        return 3
    except OutOfMemoryAbort as error:
        print(f"ERRO: {error}")
        return 2

    if config.resume:
        print(f"Retomada concluída: {config.output_dir}")
    else:
        print(
            f"Treino concluído: batch={batch_label(outcome.batch)} imgsz={outcome.imgsz} "
            f"tentativas={outcome.attempts}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())

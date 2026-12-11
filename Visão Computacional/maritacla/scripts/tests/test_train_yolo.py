import argparse
import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import torch

import train_yolo
from train_yolo import (
    MAX_TENTATIVAS_EXTRA,
    AugmentedDetectionTrainer,
    NonFiniteMetricsAbort,
    OutOfMemoryAbort,
    TrainConfig,
    decide_after_failure,
    degradar_batch_checkpoint,
    encerramento_incompleto,
    epocas_completas_sem_strip,
    main,
    read_checkpoint_epoch,
    read_checkpoint_train_args,
    resolve_config,
    resolve_free_run_name,
    run_supervisor,
    run_training,
    treino_concluido,
    valor_e_finito,
)


class TrainYoloTempTests(unittest.TestCase):
    """Base com tmp isolado: nada aqui aponta para dataset/runs real."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def save_checkpoint(self, path, epoch=1, train_args=None):
        path.parent.mkdir(parents=True, exist_ok=True)
        torch.save(
            {"epoch": epoch, "train_args": train_args or {}},
            path,
        )


class CheckpointReadTests(TrainYoloTempTests):
    def test_read_checkpoint_epoch_valor(self):
        path = self.root / "weights" / "last.pt"
        self.save_checkpoint(path, epoch=7)
        self.assertEqual(read_checkpoint_epoch(path), 7)

    def test_read_checkpoint_epoch_ausente_retorna_none(self):
        path = self.root / "weights" / "last.pt"
        self.assertIsNone(read_checkpoint_epoch(path))

    def test_read_checkpoint_epoch_corrompido_retorna_none(self):
        path = self.root / "weights" / "last.pt"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"lixo que nao e um checkpoint torch")
        self.assertIsNone(read_checkpoint_epoch(path))

    def test_read_checkpoint_train_args_batch_imgsz(self):
        path = self.root / "weights" / "last.pt"
        self.save_checkpoint(path, epoch=4, train_args={"batch": 0.8, "imgsz": 640})
        args = read_checkpoint_train_args(path)
        self.assertEqual(args["batch"], 0.8)
        self.assertEqual(args["imgsz"], 640)

    def test_read_checkpoint_train_args_ausente_retorna_dict_vazio(self):
        # Contrato novo (train_yolo.py:355-362): qualquer erro retorna {}.
        path = self.root / "weights" / "last.pt"
        self.assertEqual(read_checkpoint_train_args(path), {})

    def test_read_checkpoint_train_args_corrompido_retorna_dict_vazio(self):
        path = self.root / "weights" / "last.pt"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"lixo que nao e um checkpoint torch")
        self.assertEqual(read_checkpoint_train_args(path), {})


class ResolveFreeRunNameTests(TrainYoloTempTests):
    def test_nome_livre(self):
        base = self.root / "runs"
        base.mkdir()
        with patch.object(train_yolo, "RUNS_DIR", base):
            self.assertEqual(resolve_free_run_name("run-x"), "run-x")

    def test_base_existente_usa_sufixo_2(self):
        base = self.root / "runs"
        (base / "run-x").mkdir(parents=True)
        with patch.object(train_yolo, "RUNS_DIR", base):
            self.assertEqual(resolve_free_run_name("run-x"), "run-x-2")

    def test_base_e_sufixo_2_existentes_usam_sufixo_3(self):
        base = self.root / "runs"
        (base / "run-x").mkdir(parents=True)
        (base / "run-x-2").mkdir()
        with patch.object(train_yolo, "RUNS_DIR", base):
            self.assertEqual(resolve_free_run_name("run-x"), "run-x-3")


class DecideAfterFailureTests(unittest.TestCase):
    def test_exit_zero_sucesso(self):
        self.assertEqual(
            decide_after_failure(0, 3, 3, 2, 1), ("success", 2, 1)
        )

    def test_exit_2_oom_aborta_sem_retry(self):
        self.assertEqual(decide_after_failure(2, 3, 3, 2, 1), ("abort", 2, 1))

    def test_exit_3_nan_aborta_sem_retry(self):
        self.assertEqual(decide_after_failure(3, 3, 3, 2, 1), ("abort", 2, 1))

    def test_com_progresso_de_epoch_retry_e_contador_zero(self):
        self.assertEqual(
            decide_after_failure(1, 3, 5, 2, 1), ("retry", 5, 0)
        )

    def test_sem_progresso_primeira_falha_retry_contador_1(self):
        # best_epoch=3: epoch_after=3 não supera melhor nem epoch_before.
        self.assertEqual(
            decide_after_failure(1, 3, 3, 3, 0), ("retry", 3, 1)
        )

    def test_sem_progresso_segunda_falha_aborta(self):
        self.assertEqual(
            decide_after_failure(1, 3, 3, 3, 1), ("abort", 3, 2)
        )

    def test_epoch_after_none_aborta_imediatamente(self):
        self.assertEqual(
            decide_after_failure(1, 3, None, 2, 0), ("abort", 2, 0)
        )

    def test_epoch_before_none_e_tratado_como_menos_um(self):
        # Contrato novo (train_yolo.py:379): anterior=-1, sem abort.
        # Nota: código real devolve ("retry", 3, 0), não ("retry", 0, 0)
        # como descrito na solicitação — epoch_after é usado como novo melhor.
        self.assertEqual(
            decide_after_failure(1, None, 3, -1, 0), ("retry", 3, 0)
        )

    def test_epoch_before_none_com_progresso_real_zera_contador(self):
        self.assertEqual(
            decide_after_failure(1, None, 4, 3, 1), ("retry", 4, 0)
        )


class ValorEFinitoTests(unittest.TestCase):
    def test_float_finito_nan_inf_menos_inf(self):
        self.assertTrue(valor_e_finito(2.5))
        self.assertFalse(valor_e_finito(float("nan")))
        self.assertFalse(valor_e_finito(float("inf")))
        self.assertFalse(valor_e_finito(-float("inf")))

    def test_tensor_finito_e_tensor_com_nan(self):
        self.assertTrue(valor_e_finito(torch.tensor([1.0, 2.0])))
        self.assertFalse(valor_e_finito(torch.tensor([1.0, float("nan")])))
        self.assertFalse(valor_e_finito(torch.tensor([float("inf")])))

    def test_sequencias_aninhadas(self):
        self.assertTrue(valor_e_finito([1.0, (2.0, [3.0])]))
        self.assertFalse(valor_e_finito([1.0, (2.0, [float("nan")])]))
        self.assertFalse(valor_e_finito((1.0, float("inf"))))

    def test_none_e_valor_nao_numerico(self):
        self.assertTrue(valor_e_finito(None))
        # Contrato real: TypeError/ValueError de math.isfinite é tratado como finito.
        self.assertTrue(valor_e_finito("texto"))

    def test_dict_aninhado_com_nan_e_detectado(self):
        # Contrato novo (train_yolo.py:106-107): recursa em dict.values().
        self.assertFalse(valor_e_finito({"a": float("nan")}))
        self.assertFalse(valor_e_finito({"a": [1.0, float("inf")]}))
        self.assertFalse(valor_e_finito({"a": {"b": float("nan")}}))
        self.assertFalse(valor_e_finito({"a": torch.tensor([1.0, float("nan")])}))
        self.assertTrue(valor_e_finito({"a": 1.0, "b": {"c": [2.0]}}))

    def test_deteccao_de_nan_e_numerica_nao_textual(self):
        # train_yolo.py:104-113 usa only isfinite/math.isfinite: nunca compara
        # strings. "nan" do YOLO é minúsculo, mas repr não entra no critério.
        valor = float("nan")
        self.assertEqual(str(valor), "nan")
        self.assertFalse(valor_e_finito(valor))
        self.assertFalse(valor_e_finito(torch.tensor([valor])))
        # Prova de que o texto não é usado: a string "nan" cai no
        # except TypeError e é considerada finita.
        self.assertTrue(valor_e_finito(str(valor)))


class TrainerNanGuardTests(TrainYoloTempTests):
    def trainer_stub(self, **atributos):
        # __new__ evita construir o trainer real (que exigiria dataset/GPU).
        # Necessário porque save_metrics usa super() sem argumentos, que exige
        # uma instância real de AugmentedDetectionTrainer (SimpleNamespace falha).
        trainer = AugmentedDetectionTrainer.__new__(AugmentedDetectionTrainer)
        padrao = {
            "loss_items": torch.tensor(0.1),
            "tloss": torch.tensor(0.2),
            "loss": torch.tensor(0.3),
            "lr": {"lr0": 0.01},
            "fitness": 0.5,
        }
        padrao.update(atributos)
        for chave, valor in padrao.items():
            setattr(trainer, chave, valor)
        return trainer

    def test_save_metrics_nan_em_metrica_aborta_com_chave(self):
        trainer = self.trainer_stub()
        with patch("ultralytics.engine.trainer.BaseTrainer.save_metrics") as superior:
            with self.assertRaisesRegex(NonFiniteMetricsAbort, "metrics/map50"):
                AugmentedDetectionTrainer.save_metrics(
                    trainer, {"map50": float("nan")}
                )
        superior.assert_not_called()

    def test_save_metrics_nan_em_atributos_do_trainer_aborta_com_chave(self):
        for atributo in ("loss_items", "tloss", "loss"):
            with self.subTest(atributo=atributo):
                trainer = self.trainer_stub(**{atributo: float("nan")})
                with patch("ultralytics.engine.trainer.BaseTrainer.save_metrics") as superior:
                    with self.assertRaisesRegex(NonFiniteMetricsAbort, atributo):
                        AugmentedDetectionTrainer.save_metrics(
                            trainer, {"map50": 0.5}
                        )
                superior.assert_not_called()

    def test_save_metrics_nan_em_lr_aborta_com_chave(self):
        trainer = self.trainer_stub(lr={"lr0": float("inf")})
        with patch("ultralytics.engine.trainer.BaseTrainer.save_metrics") as superior:
            with self.assertRaisesRegex(NonFiniteMetricsAbort, "lr/lr0"):
                AugmentedDetectionTrainer.save_metrics(trainer, {"map50": 0.5})
        superior.assert_not_called()

    def test_save_metrics_tudo_finito_chama_super(self):
        trainer = self.trainer_stub()
        metricas = {"map50": 0.5, "map": 0.4}
        with patch("ultralytics.engine.trainer.BaseTrainer.save_metrics") as superior:
            AugmentedDetectionTrainer.save_metrics(trainer, metricas)
        superior.assert_called_once_with(metricas)

    def test_handle_nan_recovery_loss_nan_aborta(self):
        trainer = self.trainer_stub(loss=float("nan"))
        with self.assertRaisesRegex(NonFiniteMetricsAbort, "loss/fitness"):
            AugmentedDetectionTrainer._handle_nan_recovery(trainer)

    def test_handle_nan_recovery_fitness_nan_aborta(self):
        trainer = self.trainer_stub(fitness=float("inf"))
        with self.assertRaisesRegex(NonFiniteMetricsAbort, "loss/fitness"):
            AugmentedDetectionTrainer._handle_nan_recovery(trainer)

    def test_handle_nan_recovery_finito_retorna_false(self):
        trainer = self.trainer_stub()
        self.assertIs(
            AugmentedDetectionTrainer._handle_nan_recovery(trainer, 1, modo="x"),
            False,
        )

    def test_final_eval_metrica_nan_aborta_com_chave(self):
        trainer = self.trainer_stub(
            metrics=SimpleNamespace(results_dict={"map50": float("nan")})
        )
        with patch("ultralytics.engine.trainer.BaseTrainer.final_eval") as superior:
            with self.assertRaisesRegex(NonFiniteMetricsAbort, "metrics/map50"):
                AugmentedDetectionTrainer.final_eval(trainer)
        superior.assert_called_once_with()

    def test_final_eval_fitness_nan_no_results_dict_aborta(self):
        # Contrato novo: só results_dict é varrido (train_yolo.py:172-184).
        trainer = self.trainer_stub(
            metrics=SimpleNamespace(results_dict={"fitness": float("nan")})
        )
        with patch("ultralytics.engine.trainer.BaseTrainer.final_eval") as superior:
            with self.assertRaisesRegex(NonFiniteMetricsAbort, "metrics/fitness"):
                AugmentedDetectionTrainer.final_eval(trainer)
        superior.assert_called_once_with()

    def test_final_eval_self_fitness_nan_isolado_nao_aborta(self):
        trainer = self.trainer_stub(
            fitness=float("nan"),
            metrics=SimpleNamespace(results_dict={"map50": 0.5}),
        )
        with patch("ultralytics.engine.trainer.BaseTrainer.final_eval") as superior:
            AugmentedDetectionTrainer.final_eval(trainer)
        superior.assert_called_once_with()


class ResolveConfigResumeTests(TrainYoloTempTests):
    def test_resume_resolve_output_dir_para_pasta_do_checkpoint(self):
        checkpoint = self.root / "run-x" / "weights" / "last.pt"
        self.save_checkpoint(checkpoint, epoch=7, train_args={"batch": 8, "imgsz": 640})
        args = argparse.Namespace(
            preset="quick",
            data=self.root / "data.yaml",
            patience=5,
            model=None,
            epochs=None,
            warmup=1,
            validation=True,
            watchdog=True,
            imgsz=None,
            batch=None,
            device="cpu",
            workers=0,
            compile=False,
            cache="false",
            name=None,
            amp=None,
            resume=str(checkpoint),
            dry_run=False,
        )
        # Mock mínimo: RUNS_DIR global aponta para o tmp (resolve_config usa o
        # global apenas no ramo não-resume); cuda_available=False evita GPU.
        # Nenhum arquivo é escrito fora do tmp.
        with patch.object(train_yolo, "RUNS_DIR", self.root / "runs"):
            config = resolve_config(args, cuda_available=False, timestamp="fixo")

        self.assertEqual(config.output_dir, self.root / "run-x")
        self.assertEqual(config.project, self.root)
        self.assertEqual(config.name, "run-x")
        self.assertTrue(config.resume)
        self.assertEqual(config.model, str(checkpoint))


class DegradarBatchCheckpointTests(unittest.TestCase):
    def test_degradacao_de_batch_segundo_contrato_real(self):
        # Nome real: degradar_batch_checkpoint (train_yolo.py:395-403).
        casos = ((12, 6), (2, 1), (1, None), (0.8, 0.4), (0.1, None))
        for batch, esperado in casos:
            with self.subTest(batch=batch):
                self.assertEqual(degradar_batch_checkpoint(batch), esperado)


class TreinoConcluidoTests(TrainYoloTempTests):
    def test_epoch_menos_um_com_best_pt(self):
        run_dir = self.root / "run-x"
        self.save_checkpoint(run_dir / "weights" / "last.pt", epoch=-1)
        (run_dir / "weights" / "best.pt").write_bytes(b"fake")
        self.assertTrue(treino_concluido(run_dir, 3))

    def test_epoch_menos_um_sem_best_pt(self):
        run_dir = self.root / "run-x"
        self.save_checkpoint(run_dir / "weights" / "last.pt", epoch=-1)
        self.assertFalse(treino_concluido(run_dir, 3))

    def test_epoch_after_igual_a_ultima_epoca_nao_basta(self):
        # Contrato novo (train_yolo.py:407-412): sem strip, não está concluído.
        # Esse caso agora pertence a epocas_completas_sem_strip.
        run_dir = self.root / "run-x"
        self.save_checkpoint(
            run_dir / "weights" / "last.pt", epoch=2, train_args={"epochs": 5}
        )
        self.assertFalse(treino_concluido(run_dir, 4))

    def test_epoch_after_menor_que_ultima_epoca(self):
        run_dir = self.root / "run-x"
        self.save_checkpoint(
            run_dir / "weights" / "last.pt", epoch=2, train_args={"epochs": 5}
        )
        self.assertFalse(treino_concluido(run_dir, 3))

    def test_checkpoint_ausente(self):
        run_dir = self.root / "run-x"
        self.assertFalse(treino_concluido(run_dir, 4))


class EpocasCompletasSemStripTests(TrainYoloTempTests):
    def test_epoch_after_igual_a_ultima_epoca_sem_strip(self):
        run_dir = self.root / "run-x"
        self.save_checkpoint(
            run_dir / "weights" / "last.pt", epoch=2, train_args={"epochs": 5}
        )
        self.assertTrue(epocas_completas_sem_strip(run_dir, 4))

    def test_epoch_after_maior_que_a_ultima_epoca_sem_strip(self):
        run_dir = self.root / "run-x"
        self.save_checkpoint(
            run_dir / "weights" / "last.pt", epoch=2, train_args={"epochs": 5}
        )
        self.assertTrue(epocas_completas_sem_strip(run_dir, 7))

    def test_epoch_after_none(self):
        run_dir = self.root / "run-x"
        self.save_checkpoint(
            run_dir / "weights" / "last.pt", epoch=2, train_args={"epochs": 5}
        )
        self.assertFalse(epocas_completas_sem_strip(run_dir, None))

    def test_checkpoint_stripado(self):
        run_dir = self.root / "run-x"
        checkpoint = run_dir / "weights" / "last.pt"
        self.save_checkpoint(checkpoint, epoch=-1, train_args={"epochs": 5})
        (run_dir / "weights" / "best.pt").write_bytes(b"fake")
        self.assertFalse(epocas_completas_sem_strip(run_dir, 4))

    def test_epochs_ausente_do_checkpoint(self):
        run_dir = self.root / "run-x"
        self.save_checkpoint(run_dir / "weights" / "last.pt", epoch=2)
        self.assertFalse(epocas_completas_sem_strip(run_dir, 4))

    def test_epoch_after_menor_que_a_ultima_epoca(self):
        run_dir = self.root / "run-x"
        self.save_checkpoint(
            run_dir / "weights" / "last.pt", epoch=2, train_args={"epochs": 5}
        )
        self.assertFalse(epocas_completas_sem_strip(run_dir, 3))


class EncerramentoIncompletoTests(TrainYoloTempTests):
    def test_epoch_menos_um_sem_best_pt(self):
        run_dir = self.root / "run-x"
        self.save_checkpoint(run_dir / "weights" / "last.pt", epoch=-1)
        self.assertTrue(encerramento_incompleto(run_dir, 3))

    def test_epoch_menos_um_com_best_pt(self):
        run_dir = self.root / "run-x"
        self.save_checkpoint(run_dir / "weights" / "last.pt", epoch=-1)
        (run_dir / "weights" / "best.pt").write_bytes(b"fake")
        self.assertFalse(encerramento_incompleto(run_dir, 3))

    def test_epoch_after_igual_a_ultima_epoca_sem_strip(self):
        run_dir = self.root / "run-x"
        self.save_checkpoint(
            run_dir / "weights" / "last.pt", epoch=2, train_args={"epochs": 5}
        )
        self.assertTrue(encerramento_incompleto(run_dir, 4))

    def test_epoch_after_menor_que_a_ultima_epoca(self):
        run_dir = self.root / "run-x"
        self.save_checkpoint(
            run_dir / "weights" / "last.pt", epoch=2, train_args={"epochs": 5}
        )
        self.assertFalse(encerramento_incompleto(run_dir, 3))

    def test_checkpoint_ausente(self):
        run_dir = self.root / "run-x"
        self.assertFalse(encerramento_incompleto(run_dir, 4))


class StreamFake:
    """stdout com context manager; pode interromper a iteração (Ctrl+C)."""

    def __init__(self, linhas=(), interromper=False):
        self.linhas = list(linhas)
        self.interromper = interromper
        self.fechado = False

    def __iter__(self):
        if self.interromper:
            raise KeyboardInterrupt
        return iter(self.linhas)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.fechado = True
        return False


class ProcessoFake:
    """Substituto mínimo de Popen: stdout, wait, terminate e kill."""

    def __init__(self, codigo, linhas=(), interromper=False):
        self.codigo = codigo
        self.stdout = StreamFake(linhas, interromper)
        self.terminacoes = 0
        self.kills = 0
        self.esperas = []

    def wait(self, timeout=None):
        self.esperas.append(timeout)
        return self.codigo

    def terminate(self):
        self.terminacoes += 1

    def kill(self):
        self.kills += 1


class SupervisorIntegrationTests(TrainYoloTempTests):
    def supervisor_setup(self, train_args=None):
        run_dir = self.root / "runs" / "run-x"
        checkpoint = run_dir / "weights" / "last.pt"
        # Pré-cria last.pt para fixar epoch_before e train_args de batch/epochs.
        self.save_checkpoint(checkpoint, epoch=1, train_args=train_args)
        config = TrainConfig(
            preset="quick",
            model="yolo26n.pt",
            epochs=12,
            imgsz=512,
            batch=0.8,
            device="cpu",
            device_override=None,
            workers=0,
            cache=False,
            name="run-x",
            amp=False,
            compile=False,
            resume=True,
            resume_checkpoint=checkpoint,
            warmup_epochs=1,
            data=self.root / "data.yaml",
            project=self.root / "runs",
        )
        return config, checkpoint

    def respostas(self, checkpoint, sequencia):
        """Item: (exit, epoch|None, extras) ou 'ctrlc'. Extras: linhas, train_args, best_pt."""
        chamadas = []
        processos = []

        def fake_popen(cmd, **kwargs):
            indice = len(chamadas)
            chamadas.append(cmd)
            item = sequencia[indice]
            if item == "ctrlc":
                processo = ProcessoFake(0, interromper=True)
            else:
                codigo, epoch, *resto = item
                extras = resto[0] if resto else {}
                if epoch is not None:
                    self.save_checkpoint(
                        checkpoint, epoch=epoch, train_args=extras.get("train_args")
                    )
                if extras.get("best_pt"):
                    (checkpoint.parent / "best.pt").write_bytes(b"fake")
                processo = ProcessoFake(codigo, extras.get("linhas", ()))
            processos.append(processo)
            return processo

        return fake_popen, chamadas, processos

    def executar(self, config, sequencia):
        fake_popen, chamadas, processos = self.respostas(
            config.resume_checkpoint, sequencia
        )
        saida = io.StringIO()
        # Pontos reais de patch: subprocess.Popen (importado dentro da função),
        # RUNS_DIR global (logs temporários do watchdog) e stdout (tee).
        with patch("subprocess.Popen", side_effect=fake_popen), patch.object(
            train_yolo, "RUNS_DIR", self.root / "runs"
        ), contextlib.redirect_stdout(saida):
            codigo = run_supervisor(None, [], config)
        self.ultima_saida = saida.getvalue()
        return codigo, chamadas, processos

    @staticmethod
    def valor_opcao(cmd, opcao):
        return cmd[cmd.index(opcao) + 1]

    def test_supervisor_sucesso_primeira_tentativa(self):
        config, _ = self.supervisor_setup()
        codigo, chamadas, _ = self.executar(config, [(0, 2)])
        self.assertEqual(codigo, 0)
        self.assertEqual(len(chamadas), 1)
        self.assertNotIn("--resume", chamadas[0])
        self.assertNotIn("--batch-override", chamadas[0])

    def test_supervisor_falha_com_progresso_entao_sucesso(self):
        config, _ = self.supervisor_setup()
        codigo, chamadas, _ = self.executar(config, [(1, 3), (0, 3)])
        self.assertEqual(codigo, 0)
        self.assertEqual(len(chamadas), 2)
        self.assertIn("--resume", chamadas[1])

    def test_supervisor_duas_falhas_sem_progresso_aborta_sem_terceira(self):
        config, _ = self.supervisor_setup()
        codigo, chamadas, _ = self.executar(config, [(1, 1), (1, 1)])
        self.assertEqual(codigo, 4)
        self.assertEqual(len(chamadas), 2)

    def test_supervisor_exit_3_aborta_sem_retry(self):
        config, _ = self.supervisor_setup()
        codigo, chamadas, _ = self.executar(config, [(3, None)])
        self.assertEqual(codigo, 3)
        self.assertEqual(len(chamadas), 1)

    def test_supervisor_exit_2_aborta_sem_retry(self):
        config, _ = self.supervisor_setup()
        codigo, chamadas, _ = self.executar(config, [(2, None)])
        self.assertEqual(codigo, 2)
        self.assertEqual(len(chamadas), 1)

    def test_supervisor_keyboard_interrupt_retorna_130_sem_retry(self):
        config, _ = self.supervisor_setup()
        codigo, chamadas, processos = self.executar(config, ["ctrlc"])
        self.assertEqual(codigo, 130)
        self.assertEqual(len(chamadas), 1)
        self.assertEqual(processos[0].terminacoes, 1)
        self.assertEqual(processos[0].esperas, [10])

    def test_supervisor_oom_killer_9_relanca_com_batch_degradado(self):
        args = {"train_args": {"batch": 12}}
        config, checkpoint = self.supervisor_setup(train_args={"batch": 12})
        codigo, chamadas, _ = self.executar(config, [(-9, 1, args), (0, 2, args)])
        self.assertEqual(codigo, 0)
        self.assertEqual(len(chamadas), 2)
        self.assertNotIn("--batch-override", chamadas[0])
        self.assertEqual(self.valor_opcao(chamadas[1], "--batch-override"), "6")
        self.assertEqual(self.valor_opcao(chamadas[1], "--resume"), str(checkpoint))

    def test_supervisor_oom_killer_137_relanca_com_batch_degradado(self):
        args = {"train_args": {"batch": 0.8}}
        config, _ = self.supervisor_setup(train_args={"batch": 0.8})
        codigo, chamadas, _ = self.executar(config, [(137, 1, args), (0, 2, args)])
        self.assertEqual(codigo, 0)
        self.assertEqual(len(chamadas), 2)
        self.assertEqual(self.valor_opcao(chamadas[1], "--batch-override"), "0.4")
        self.assertIn("--resume", chamadas[1])

    def test_supervisor_segundo_oom_killer_sem_progresso_aborta_exit_2(self):
        args = {"train_args": {"batch": 2}}
        config, checkpoint = self.supervisor_setup(train_args={"batch": 2})
        codigo, chamadas, _ = self.executar(config, [(-9, 1, args), (-9, 1, args)])
        self.assertEqual(codigo, 2)
        self.assertEqual(len(chamadas), 2)
        self.assertEqual(self.valor_opcao(chamadas[1], "--batch-override"), "1")
        self.assertEqual(self.valor_opcao(chamadas[1], "--resume"), str(checkpoint))

    def test_supervisor_treino_concluido_por_best_pt_nao_relanca(self):
        config, _ = self.supervisor_setup()
        codigo, chamadas, _ = self.executar(config, [(1, -1, {"best_pt": True})])
        self.assertEqual(codigo, 0)
        self.assertEqual(len(chamadas), 1)
        self.assertNotIn("--resume", chamadas[0])

    def test_supervisor_epocas_concluidas_sem_strip_aborta_4_sem_relancar(self):
        # Contrato novo (train_yolo.py:780-786): sem strip, --resume iniciaria
        # run novo e truncaria o CSV; aborta com 4, sem 2ª chamada.
        config, _ = self.supervisor_setup(train_args={"epochs": 3})
        codigo, chamadas, _ = self.executar(
            config, [(1, 2, {"train_args": {"epochs": 3}})]
        )
        self.assertEqual(codigo, 4)
        self.assertEqual(len(chamadas), 1)
        self.assertNotIn("--resume", chamadas[0])
        self.assertIn("não é seguro", self.ultima_saida)

    def test_supervisor_tee_gravando_arquivo_e_stdout(self):
        config, _ = self.supervisor_setup()
        linhas = ["[yolo] epoch 1\n", "[yolo] metrica nan\n"]
        codigo, chamadas, _ = self.executar(
            config, [(0, 2, {"linhas": linhas})]
        )
        self.assertEqual(codigo, 0)
        self.assertEqual(len(chamadas), 1)
        log = self.root / "runs" / "run-x" / "watchdog" / "attempt-01.log"
        self.assertEqual(log.read_text(encoding="utf-8"), "".join(linhas))
        for linha in linhas:
            self.assertIn(linha.rstrip("\n"), self.ultima_saida)


    def test_supervisor_run_ja_concluido_nao_chama_popen_e_preserva_csv(self):
        config, checkpoint = self.supervisor_setup()
        run_dir = config.output_dir
        self.save_checkpoint(checkpoint, epoch=-1)
        (run_dir / "weights" / "best.pt").write_bytes(b"fake")
        csv = run_dir / "results.csv"
        csv.write_bytes(b"epoch,train/loss\n0,0.5\n1,0.4\n")
        antes = csv.read_bytes()

        codigo, chamadas, _ = self.executar(config, [])

        self.assertEqual(codigo, 0)
        self.assertEqual(chamadas, [])
        self.assertEqual(csv.read_bytes(), antes)
        self.assertIn("run já concluído", self.ultima_saida)

    def test_supervisor_oom_killer_degrada_12_6_3_1_e_aborta_2(self):
        args = {"train_args": {"batch": 12}}
        config, _ = self.supervisor_setup(train_args={"batch": 12})
        codigo, chamadas, _ = self.executar(config, [(-9, 1, args)] * 4)

        self.assertEqual(codigo, 2)
        self.assertEqual(len(chamadas), 4)
        self.assertNotIn("--batch-override", chamadas[0])
        for indice, esperado in ((1, "6"), (2, "3"), (3, "1")):
            self.assertIn("--batch-override", chamadas[indice])
            self.assertEqual(
                self.valor_opcao(chamadas[indice], "--batch-override"), esperado
            )

    def test_supervisor_oom_killer_nao_soma_falhas_sem_progresso(self):
        # OOM-killer usa continue (train_yolo.py:821): não passa por
        # decide_after_failure, então não incrementa falhas_sem_progresso.
        args = {"train_args": {"batch": 12}}
        config, _ = self.supervisor_setup(train_args={"batch": 12})
        codigo, chamadas, _ = self.executar(
            config, [(-9, 1, args), (1, 1, args), (1, 1, args)]
        )
        self.assertEqual(codigo, 4)
        self.assertEqual(len(chamadas), 3)

    def test_supervisor_encerramento_incompleto_sem_best_pt_aborta_4_sem_popen(self):
        config, checkpoint = self.supervisor_setup()
        run_dir = config.output_dir
        self.save_checkpoint(checkpoint, epoch=-1)
        self.assertFalse((run_dir / "weights" / "best.pt").exists())
        csv = run_dir / "results.csv"
        csv.write_bytes(b"epoch,train/loss\n0,0.5\n1,0.4\n")
        antes = csv.read_bytes()

        codigo, chamadas, _ = self.executar(config, [])

        self.assertEqual(codigo, 4)
        self.assertEqual(chamadas, [])
        self.assertEqual(csv.read_bytes(), antes)
        self.assertIn("encerramento incompleto", self.ultima_saida)

    def test_supervisor_teto_de_tentativas_com_progresso_constante(self):
        # progresso de 1 época por tentativa zera falhas_sem_progresso;
        # o limite é epochs + MAX_TENTATIVAS_EXTRA (train_yolo.py:681-693).
        config, checkpoint = self.supervisor_setup()
        config.epochs = 2
        self.save_checkpoint(checkpoint, epoch=0)
        limite = config.epochs + MAX_TENTATIVAS_EXTRA
        # Sequência maior que o limite: se o 13º Popen acontecer, fake estoura.
        sequencia = [(1, epoch) for epoch in range(1, limite + 8)]

        codigo, chamadas, _ = self.executar(config, sequencia)

        self.assertEqual(codigo, 4)
        self.assertEqual(len(chamadas), limite)
        self.assertIn("--resume", chamadas[1])
        self.assertIn(f"limite de {limite}", self.ultima_saida)


class RunConcluidoProtectionTests(TrainYoloTempTests):
    def run_setup(self):
        run_dir = self.root / "run-x"
        checkpoint = run_dir / "weights" / "last.pt"
        self.save_checkpoint(
            checkpoint, epoch=-1, train_args={"batch": 8, "imgsz": 640}
        )
        (run_dir / "weights" / "best.pt").write_bytes(b"fake")
        csv = run_dir / "results.csv"
        csv.write_bytes(b"epoch,train/loss\n0,0.5\n1,0.4\n")
        config = TrainConfig(
            preset="quick",
            model="yolo26n.pt",
            epochs=12,
            imgsz=640,
            batch=8,
            device="cpu",
            device_override="cpu",
            workers=0,
            cache=False,
            name="run-x",
            amp=False,
            compile=False,
            resume=True,
            resume_checkpoint=checkpoint,
            warmup_epochs=1,
            data=self.root / "data.yaml",
            project=self.root,
        )
        return run_dir, checkpoint, config, csv.read_bytes()

    def test_main_no_watchdog_run_concluido_nao_inicia_treino_e_preserva_csv(self):
        run_dir, checkpoint, _, antes = self.run_setup()
        modelo = MagicMock()
        modelo.train.side_effect = AssertionError("treino não deveria iniciar")
        with patch("ultralytics.YOLO", return_value=modelo) as yolo, patch.object(
            train_yolo, "RUNS_DIR", self.root / "runs"
        ), contextlib.redirect_stdout(io.StringIO()) as saida:
            codigo = main(
                ["--data", str(self.root / "data.yaml"),
                 "--resume", str(checkpoint), "--no-watchdog", "--device", "cpu"]
            )
        self.assertEqual(codigo, 0)
        yolo.assert_not_called()
        modelo.train.assert_not_called()
        self.assertEqual((run_dir / "results.csv").read_bytes(), antes)
        self.assertIn("Run já concluído", saida.getvalue())

    def test_main_no_watchdog_encerramento_incompleto_aborta_4_sem_treino(self):
        run_dir, checkpoint, _, antes = self.run_setup()
        (run_dir / "weights" / "best.pt").unlink()
        modelo = MagicMock()
        modelo.train.side_effect = AssertionError("treino não deveria iniciar")
        with patch("ultralytics.YOLO", return_value=modelo) as yolo, patch.object(
            train_yolo, "RUNS_DIR", self.root / "runs"
        ), contextlib.redirect_stdout(io.StringIO()) as saida:
            codigo = main(
                ["--data", str(self.root / "data.yaml"),
                 "--resume", str(checkpoint), "--no-watchdog", "--device", "cpu"]
            )
        self.assertEqual(codigo, 4)
        yolo.assert_not_called()
        modelo.train.assert_not_called()
        self.assertEqual((run_dir / "results.csv").read_bytes(), antes)
        self.assertIn("encerramento incompleto", saida.getvalue())

    def test_run_training_oom_no_final_stripado_nao_retoma_e_preserva_csv(self):
        run_dir, checkpoint, config, antes = self.run_setup()
        modelo = MagicMock()
        modelo.train.side_effect = RuntimeError("CUDA out of memory")
        # log=print é default vinculado em train_with_oom_retry: redirect_stdout
        # (não patch de builtins.print) contém as mensagens de retry.
        with patch("ultralytics.YOLO", return_value=modelo) as yolo, contextlib.redirect_stdout(
            io.StringIO()
        ), self.assertRaisesRegex(OutOfMemoryAbort, "não vou retomar"):
            run_training(config)
        # Uma única chamada: callback concluido() barra o retry (train_yolo.py:571-575).
        self.assertEqual(modelo.train.call_count, 1)
        yolo.assert_called_once_with(str(checkpoint))
        self.assertEqual(
            modelo.train.call_args.kwargs["save_dir"], str(config.output_dir)
        )
        self.assertEqual((run_dir / "results.csv").read_bytes(), antes)


if __name__ == "__main__":
    unittest.main()

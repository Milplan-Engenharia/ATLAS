"""Atualiza uma fonte de dados: dispositivos do Absolute, itens de contrato da EMC,
comprovantes de entrega da EMC (e-mail -> desktops no Envio à Obra), a view do Protheus
(licenças de software — Softwares > Contratados), as licenças do Microsoft 365
(Microsoft > Movimentações de Licenças) com as contas e o histórico de alterações
(Acompanhamentos > Microsoft) ou o snapshot diário do ambiente Microsoft
(Microsoft > Faturamento; tarefa "ATLAS - Snapshot Microsoft") ou o snapshot diário da API da EMC
(tarefa "ATLAS - Snapshot EMC"); nenhum snapshot é apagado por tempo.

Mesma sincronização do botão "Atualizar dados" das telas (`data_sync.sync_absolute` /
`data_sync.sync_emc`) e do "Ler comprovantes agora" do Envio à Obra
(`comprovantes_emc.process_receipts`), uma fonte por vez. O instalador registra as tarefas
agendadas "ATLAS - Absolute", "ATLAS - EMC", "ATLAS - Comprovantes", "ATLAS - Protheus" e "ATLAS - Licencas M365", que chamam este script
com `--agendado` a cada poucos minutos — e ele só atualiza na periodicidade configurada em
Configurações > Conexões.

Uso:
    venv\\Scripts\\python.exe scripts\\sync_fontes.py absolute              (atualiza agora)
    venv\\Scripts\\python.exe scripts\\sync_fontes.py emc --agendado        (só se estiver na hora)
    venv\\Scripts\\python.exe scripts\\sync_fontes.py comprovantes
    venv\\Scripts\\python.exe scripts\\sync_fontes.py nfs                 (NF-e de remessa de locação)
    venv\\Scripts\\python.exe scripts\\sync_fontes.py m365
    venv\\Scripts\\python.exe scripts\\sync_fontes.py snapshot
    venv\\Scripts\\python.exe scripts\\sync_fontes.py sophos              (Endpoint de Segurança)

Registro em logs/sync_fontes.log (só as execuções que atualizaram algo ou deram erro).
Códigos de saída: 0 ok (ou fora da hora); 1 erro; 2 fonte inválida.
"""
import logging
import os
import sys
from datetime import datetime
from logging.handlers import RotatingFileHandler

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from atlas import create_app  # noqa: E402
from atlas.acompanhamento_microsoft import MicrosoftPanelError, sync_accounts  # noqa: E402
from atlas.agendamento import SOURCES, claim, finish  # noqa: E402
from atlas.comprovantes_emc import process_receipts  # noqa: E402
from atlas.config import BASE_DIR  # noqa: E402
from atlas.data_sync import sync_absolute, sync_ei_computers, sync_emc  # noqa: E402
from atlas.emc_snapshots import EmcSnapshotError  # noqa: E402
from atlas.emc_snapshots import daily_snapshot as emc_daily_snapshot  # noqa: E402
from atlas.extensions import db  # noqa: E402
from atlas.faturamento import FaturamentoError, daily_snapshot  # noqa: E402
from atlas.m365 import refresh as refresh_m365  # noqa: E402
from atlas.timezone import BRASILIA  # noqa: E402

LOG_PATH = os.path.join(BASE_DIR, "logs", "sync_fontes.log")
FONTES = ("absolute", "emc", "comprovantes", "nfs", "m365", "snapshot", "emc_snapshot", "sophos")

log = logging.getLogger("sync_fontes")


def setup_logging() -> None:
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    fmt.converter = lambda ts: datetime.fromtimestamp(ts, BRASILIA).timetuple()
    file_handler = RotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=5, encoding="utf-8")
    file_handler.setFormatter(fmt)
    log.addHandler(file_handler)
    if sys.stderr is not None:
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
        console = logging.StreamHandler(sys.stderr)
        console.setFormatter(logging.Formatter("%(message)s"))
        log.addHandler(console)
    log.setLevel(logging.INFO)


def sync(fonte: str) -> tuple[bool, str]:
    performed_by = f"tarefa agendada ({os.environ.get('USERNAME', '?')})"
    if fonte == "comprovantes":
        result = process_receipts()
        if result.error:
            db.session.rollback()
            return False, result.error
        return True, result.summary
    if fonte == "nfs":
        # NF-e de remessa de locação (Dispositivos > Solicitar Locação).
        from atlas.nfs_emc import process_nfs

        result = process_nfs()
        if result.error:
            db.session.rollback()
            return False, result.error
        return True, result.summary
    if fonte == "m365":
        result = refresh_m365()
        ok, message = result.error is None, result.summary
        # Acompanhamentos > Microsoft: contas, caixas de e-mail, filiais e o histórico de alterações.
        try:
            contas = sync_accounts(performed_by)
            message += f" Contas: {contas.summary}"
        except MicrosoftPanelError as exc:
            db.session.rollback()
            ok, message = False, f"{message} Contas: {exc}"
        return ok, message
    if fonte == "snapshot":
        try:
            return True, daily_snapshot(performed_by)
        except FaturamentoError as exc:
            db.session.rollback()
            return False, str(exc)
    if fonte == "emc_snapshot":
        try:
            return True, emc_daily_snapshot(performed_by)
        except EmcSnapshotError as exc:
            db.session.rollback()
            return False, str(exc)
    if fonte == "sophos":
        # Endpoint de Segurança: só lê o Sophos Central (atlas/sophos.py).
        from atlas.sophos import sync as sync_sophos

        log_row = sync_sophos(performed_by)
        if log_row.status != "ok":
            return False, log_row.message or "falha ao sincronizar com o Sophos."
        return True, (f"{log_row.endpoints} máquina(s) no Sophos, {log_row.linked} ligada(s) ao Absolute "
                      f"({log_row.linked_mac} pelo MAC, {log_row.linked_hostname} pelo nome)"
                      + (f"; {log_row.message}" if log_row.message else "") + ".")
    if fonte == "absolute":
        count, _inactive, removed, error = sync_absolute(performed_by)
        message = error or f"{count} dispositivo(s) com agente ativo atualizados, {removed} removido(s) do cache."
        if error is None:
            # Nome e usuário das máquinas pelo Easy Inventory (fonte principal — data_sync.apply_device_names).
            ei_count, renamed, users, ei_error = sync_ei_computers()
            if ei_error:
                message += f" Easy Inventory (nomes e usuários): {ei_error}"
            elif ei_count is not None:
                message += (f" Easy Inventory: {ei_count} computador(es), {renamed} máquina(s) com nome novo,"
                            f" {users} com usuário novo.")
    else:
        count, removed, error = sync_emc(performed_by)
        message = error or f"{count} item(ns) de contrato atualizados, {removed} removido(s) do cache."
    if error:
        db.session.rollback()
    else:
        db.session.commit()
    if fonte == "emc" and error is None:
        # Andamento das devoluções (Dispositivos > Solicitar Devolução): view do Protheus + API da EMC.
        try:
            from atlas.devolucoes import check_status

            message += f" Devoluções: {check_status().summary}"
        except Exception as exc:
            db.session.rollback()
            log.exception("Devoluções: erro na conferência de status.")
            message += f" Devoluções: erro na conferência ({exc})."
        try:
            from atlas.locacoes import check_progress

            progress = check_progress()  # nota de movimentação sede -> obra (view do Protheus)
            if progress.checked or progress.error:
                message += f" {progress.summary}"
        except Exception:
            db.session.rollback()
            log.exception("Locações: erro na conferência do envio à obra.")
    return error is None, message


def run(fonte: str, agendado: bool) -> int:
    app = create_app()
    with app.app_context():
        if agendado and not claim(fonte):
            return 0
        label = SOURCES[fonte].label
        try:
            ok, message = sync(fonte)
        except Exception as exc:
            db.session.rollback()
            log.exception("%s: erro inesperado.", label)
            ok, message = False, f"Erro inesperado: {exc}"
        # Sininho das locações: avisa quem acompanha as vagas que andaram nesta execução.
        from atlas.locacoes import notify_watchers

        for line in notify_watchers():
            log.info("%s", line)
        (log.info if ok else log.error)("%s: %s", label, message)
        if agendado:
            finish(fonte, ok, message)
    return 0 if ok else 1


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if len(args) != 1 or args[0] not in FONTES:
        print(f"Uso: sync_fontes.py {{{'|'.join(FONTES)}}} [--agendado]", file=sys.stderr)
        return 2
    setup_logging()
    try:
        return run(args[0], "--agendado" in sys.argv[1:])
    except Exception:
        log.exception("Erro inesperado.")
        return 1


if __name__ == "__main__":
    sys.exit(main())

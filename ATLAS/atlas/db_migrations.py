"""Migrações leves para o SQLite local, sem Alembic.

`db.create_all()` só cria tabelas que ainda não existem — não adiciona colunas
novas a uma tabela já existente. Como o ATLAS já roda com dados reais, qualquer
coluna nova em um model existente precisa de um `ALTER TABLE` explícito aqui.
Cada migração é idempotente (verifica se a coluna já existe antes de adicionar).
"""
from atlas.extensions import db

# (tabela, coluna, definição SQL) — adicionar no fim da lista conforme necessário.
_COLUMNS = [
    ("devices", "os_name", "VARCHAR(255)"),
    ("devices", "os_build", "VARCHAR(20)"),
    ("devices", "last_connected_at", "DATETIME"),
    ("users", "first_name", "VARCHAR(80) NOT NULL DEFAULT ''"),
    ("users", "last_name", "VARCHAR(120) NOT NULL DEFAULT ''"),
    ("users", "email", "VARCHAR(255)"),
    ("users", "active", "BOOLEAN NOT NULL DEFAULT 1"),
    ("users", "updated_at", "DATETIME"),
    ("users", "updated_by", "VARCHAR(80)"),
    ("users", "is_admin", "BOOLEAN NOT NULL DEFAULT 0"),
    ("audit_log", "reverts_log_id", "INTEGER"),
    ("software_rule_log", "reverts_log_id", "INTEGER"),
    ("devices", "local_ip", "VARCHAR(64)"),
    ("devices", "public_ip", "VARCHAR(64)"),
    ("devices", "cpu_name", "VARCHAR(255)"),
    ("devices", "cpu_cores", "INTEGER"),
    ("devices", "cpu_threads", "INTEGER"),
    ("devices", "cpu_speed_mhz", "INTEGER"),
    ("devices", "ram_bytes", "BIGINT"),
    ("devices", "geo_city", "VARCHAR(120)"),
    ("devices", "geo_state", "VARCHAR(120)"),
    ("devices", "geo_country", "VARCHAR(120)"),
    ("devices", "geo_latitude", "FLOAT"),
    ("devices", "geo_longitude", "FLOAT"),
    ("devices", "geo_accuracy_m", "INTEGER"),
    ("devices", "geo_updated_at", "DATETIME"),
    ("sync_state", "unblocked_at", "DATETIME"),
    ("dispatch_items", "origem", "VARCHAR(20) NOT NULL DEFAULT 'mapa'"),
    ("dispatch_items", "receipt_id", "INTEGER"),
    ("devices", "chassis_type", "INTEGER"),
    ("sync_state", "unblocked_by", "VARCHAR(80)"),
    ("unlock_requests", "notified_at", "DATETIME"),
    ("inconformity_report_config", "grace_days", "INTEGER NOT NULL DEFAULT 0"),
    ("software_products", "notify_expiry", "BOOLEAN NOT NULL DEFAULT 0"),
    ("branch_contacts", "parent_filial", "VARCHAR(120)"),
    ("branch_contacts", "cc_prefix", "VARCHAR(20)"),
    ("employee_admissions", "centro_custo", "VARCHAR(30)"),
    ("m365_sku_history", "origin", "VARCHAR(20)"),
    ("m365_sku_history", "changed_by", "VARCHAR(120)"),
    ("m365_license_requests", "deleted_by", "VARCHAR(80)"),
    ("m365_license_requests", "deleted_at", "DATETIME"),
    ("m365_config", "snapshot_retention_days", "INTEGER NOT NULL DEFAULT 90"),
    ("users", "can_faturamento", "BOOLEAN NOT NULL DEFAULT 0"),
    ("users", "can_licencas", "BOOLEAN NOT NULL DEFAULT 0"),
    ("software_licenses", "product_id", "INTEGER"),
    ("software_licenses", "supplier_id", "INTEGER"),
    ("software_licenses", "codigo_legado", "VARCHAR(50)"),
    ("software_licenses", "perpetua", "BOOLEAN"),
    ("software_licenses", "valor_centavos", "INTEGER"),
    ("emc_credential", "snapshot_retention_days", "INTEGER NOT NULL DEFAULT 90"),
    ("users", "perfil", "VARCHAR(10) NOT NULL DEFAULT 'sede'"),
    ("return_requests", "deleted_at", "DATETIME"),
    ("return_requests", "deleted_by", "VARCHAR(80)"),
    ("return_request_items", "status_changed_at", "DATETIME"),
    ("users", "entra_oid", "VARCHAR(64)"),
    ("users", "access_status", "VARCHAR(10) NOT NULL DEFAULT 'aprovado'"),
    ("users", "access_requested_at", "DATETIME"),
    ("users", "access_decided_at", "DATETIME"),
    ("users", "access_decided_by", "VARCHAR(80)"),
    ("users", "last_login_at", "DATETIME"),
    ("unlock_requests", "origem", "VARCHAR(20) NOT NULL DEFAULT 'sharepoint'"),
    ("unlock_requests", "matricula", "VARCHAR(20)"),
    ("unlock_requests", "colaborador_nome", "VARCHAR(200)"),
    ("unlock_requests", "filial", "VARCHAR(120)"),
    ("unlock_requests", "termo_file", "VARCHAR(255)"),
    ("unlock_requests", "termo_original_name", "VARCHAR(255)"),
    ("unlock_requests", "termo_content_type", "VARCHAR(100)"),
    ("unlock_requests", "submitted_by_user_id", "INTEGER"),
    ("unlock_requests", "freeze_request_uid", "VARCHAR(64)"),
    ("emc_snapshots", "movimentos_em", "DATETIME"),
    ("software_license_assignments", "m365_upn", "VARCHAR(255)"),
    ("m365_snapshot_employees", "setor", "VARCHAR(120)"),
    ("users", "can_patch_notes", "BOOLEAN NOT NULL DEFAULT 0"),
    # Solicitar Locação (atlas/locacoes.py, atlas/nfs_emc.py).
    ("emc_contract_items", "nf_remessa", "VARCHAR(20)"),
    ("emc_contract_items", "data_troca", "VARCHAR(20)"),
    ("emc_credential", "locacao_emails", "TEXT"),
    ("emc_credential", "locacao_account_id", "INTEGER"),
    ("emc_credential", "locacao_subject_template", "VARCHAR(500)"),
    ("emc_credential", "locacao_body_template", "TEXT"),
    ("emc_credential", "locacao_template_updated_at", "DATETIME"),
    ("emc_credential", "locacao_template_updated_by", "VARCHAR(80)"),
    # Modelo do e-mail da Troca (solicitação só com vagas de Troca), editado à parte.
    ("emc_credential", "troca_subject_template", "VARCHAR(500)"),
    ("emc_credential", "troca_body_template", "TEXT"),
    ("emc_credential", "troca_template_updated_at", "DATETIME"),
    ("emc_credential", "troca_template_updated_by", "VARCHAR(80)"),
    # E-mail próprio da Troca na EMC e texto editável do {{ aviso_chamado }} de cada modelo.
    ("emc_credential", "troca_emails", "TEXT"),
    ("emc_credential", "locacao_aviso_template", "TEXT"),
    ("emc_credential", "troca_aviso_template", "TEXT"),
    ("emc_remessa_itens", "chamado", "VARCHAR(60)"),
    ("rental_slots", "perfil", "VARCHAR(20)"),
    # Acompanhamentos > EMC: orçamento de locação por obra (Configurações > EMC).
    ("emc_contract_branch", "orcamento_total", "FLOAT"),
    ("emc_contract_branch", "meses_previstos", "INTEGER"),
    ("emc_contract_branch", "inicio_previsto", "DATE"),
    ("emc_contract_branch", "fim_previsto", "DATE"),
    ("rental_slots", "justificativa", "VARCHAR(500)"),
    ("emc_remessa_itens", "chamado_nota", "VARCHAR(300)"),
    ("emc_remessa_itens", "comprovante_at", "DATETIME"),
    ("emc_receipt_config", "nf_sender", "VARCHAR(255)"),
    ("emc_receipt_config", "nf_subject_contains", "VARCHAR(255)"),
    ("emc_receipt_config", "nf_emitente_cnpj", "VARCHAR(20)"),
    ("emc_receipt_config", "nf_process_since", "DATETIME"),
    ("emc_receipt_config", "nf_last_checked_at", "DATETIME"),
    ("emc_receipt_config", "nf_last_error", "TEXT"),
    ("devices", "absolute_device_name", "VARCHAR(255)"),
    ("devices", "name_source", "VARCHAR(20)"),
    ("easy_inventory_computers", "host_name", "VARCHAR(255)"),
    ("easy_inventory_computers", "asset_name", "VARCHAR(255)"),
    ("easy_inventory_computers", "logon_name", "VARCHAR(255)"),
    ("devices", "absolute_username", "VARCHAR(255)"),
    # Sessões de widget: qual widget abriu (Licenças ou Consulta de Colaboradores).
    ("m365_api_tokens", "app", "VARCHAR(20) NOT NULL DEFAULT 'licencas'"),
    # Envio à Obra com registro manual dos notebooks (dez/2026).
    ("dispatch_items", "envio_id", "INTEGER"),
    ("emc_receipts", "items_saved", "BOOLEAN NOT NULL DEFAULT 0"),
    ("lattine_billings", "storage_rules_json", "TEXT"),
    # Endpoint de Segurança (Sophos): MACs do Easy Inventory ligam as máquinas do Sophos (dez/2026).
    ("easy_inventory_computers", "macs", "TEXT"),
]


def run_light_migrations():
    inspector = db.inspect(db.engine)
    existing_tables = set(inspector.get_table_names())

    for table, column, definition in _COLUMNS:
        if table not in existing_tables:
            continue  # tabela ainda não existe: será criada já com a coluna pelo create_all
        existing_columns = {c["name"] for c in inspector.get_columns(table)}
        if column in existing_columns:
            continue
        with db.engine.begin() as conn:
            conn.execute(db.text(f"ALTER TABLE {table} ADD COLUMN {column} {definition}"))
            if (table, column) == ("users", "is_admin"):
                # Antes do perfil, todo usuário acessava tudo: para ninguém ficar sem acesso a
                # Usuários/Configurações, o usuário ativo mais antigo vira administrador.
                conn.execute(db.text(
                    "UPDATE users SET is_admin = 1 WHERE id = "
                    "(SELECT MIN(id) FROM users WHERE active = 1)"
                ))

    # SQLite não aceita ADD COLUMN com UNIQUE: a unicidade do e-mail em bancos antigos
    # vem deste índice (NULLs não conflitam entre si). Em bancos novos o create_all já
    # cria a constraint; o índice extra é inofensivo.
    if "users" in existing_tables:
        with db.engine.begin() as conn:
            conn.execute(db.text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_email_unique ON users (email)"))
            conn.execute(db.text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_entra_oid_unique ON users (entra_oid)"))

    if "software_license_assignments" in existing_tables:
        with db.engine.begin() as conn:
            conn.execute(db.text("CREATE INDEX IF NOT EXISTS ix_software_license_assignments_m365_upn "
                                 "ON software_license_assignments (m365_upn)"))

    if "emc_contract_items" in existing_tables:
        with db.engine.begin() as conn:
            conn.execute(db.text("CREATE INDEX IF NOT EXISTS ix_emc_contract_items_nf_remessa "
                                 "ON emc_contract_items (nf_remessa)"))

    _rename_sami_values(existing_tables)
    _run_once("admins_login_microsoft_2026_11", _seed_microsoft_admins)
    _run_once("m365_contratados_mapa_2026_11", _seed_m365_product_map)
    _run_once_if("envio_obra_mapas_historico_2026_12", _import_maps_history)
    _run_once_if("m365_contas_historico_2026_12", _import_m365_accounts_history)
    _run_once("sophos_relatorio_inconformidades_2026_12", _add_sophos_to_reports)
    _run_once("locacao_em_entrega_2026_12", _recompute_rental_requests)
    _run_once("protheus_api_patrimonios_2026_12", _protheus_api_to_assets)
    _run_once("protheus_api_rota_v1_2026_12", _protheus_api_to_assets)


def _run_once_if(name: str, fn) -> None:
    """Como `_run_once`, mas só registra quando `fn` devolve True (senão tenta na próxima subida)."""
    from atlas.models import DataMigration

    if db.session.get(DataMigration, name) is not None:
        return
    if fn():
        db.session.add(DataMigration(name=name))
        db.session.commit()


def _import_maps_history() -> bool:
    """Envio à Obra (dez/2026): os notebooks passaram a ser registrados no ATLAS, que gera os mapas.
    Última leitura dos mapas .xls da pasta: os itens (origem "mapa") ficam no banco como histórico e
    a pasta não é mais lida. Pasta inacessível ou nenhum mapa legível: os itens já importados ficam
    como estão e a importação é tentada de novo na próxima subida do ATLAS."""
    import logging
    from datetime import datetime

    from flask import current_app

    from atlas.data_sync import sync_despachos

    log = logging.getLogger(__name__)
    pasta = current_app.config["MAPAS_DIR"]
    desde = datetime.strptime(current_app.config["MAPAS_DESDE"], "%Y-%m-%d")
    try:
        result = sync_despachos("ATLAS (importação do histórico)", pasta, desde)
    except Exception:  # noqa: BLE001 — não pode impedir o ATLAS de subir
        db.session.rollback()
        log.exception("Envio à Obra: falha ao importar o histórico dos mapas")
        return False
    # Sem mapas, ou algum mapa ilegível (aberto, só online no OneDrive): é a última leitura, então
    # nada é perdido — mantém o histórico que já está no banco e tenta de novo na próxima subida.
    if result.error or not result.map_count or result.falhas:
        db.session.rollback()
        motivo = result.error or (f"{len(result.falhas)} mapa(s) ilegível(is)" if result.falhas else "nenhum mapa encontrado")
        log.warning("Envio à Obra: histórico dos mapas não importado (%s); nova tentativa na próxima subida.", motivo)
        return False
    db.session.commit()
    log.info("Envio à Obra: histórico importado — %s patrimônio(s) de %s mapa(s).", result.count, result.map_count)
    return True


def _import_m365_accounts_history() -> bool:
    """Acompanhamentos > Microsoft (dez/2026): histórico de contas e licenças do Power BI até
    07/12/2026 e o estado das contas nessa data (atlas/acompanhamento_microsoft.py)."""
    import logging

    from atlas.acompanhamento_microsoft import import_history
    from atlas.models import M365Account

    log = logging.getLogger(__name__)
    try:
        # Se a carga falhou numa subida anterior e a tarefa já leu as contas, o estado inicial não serve mais.
        summary = import_history(with_accounts=M365Account.query.first() is None)
        db.session.flush()
    except Exception:  # noqa: BLE001 — não pode impedir o ATLAS de subir
        db.session.rollback()
        log.exception("Acompanhamento Microsoft: falha ao importar o histórico do Power BI")
        return False
    log.info("Acompanhamento Microsoft: histórico importado — %s.", summary)
    return True


def _seed_m365_product_map() -> None:
    """Mapeamento SKU -> software inicial da sincronização Microsoft 365 -> Contratados
    (atlas/licencas_m365.py): Project Plan 3 (sigla PROJEC, já no catálogo) e Copilot Business
    (software criado aqui se não existir). Os SKUs *_DEPT ficam de fora (configuráveis depois)."""
    from atlas.licencas_m365 import seed_default_map

    seed_default_map()


# Valores gravados pelo sistema quando ainda se chamava SAMI (nov/2026: SAMI -> ATLAS).
# Idempotente: depois da primeira execução nenhuma linha casa mais.
_RENAMED_VALUES = [
    ("software_licenses", "origin", "sami", "atlas"),
    ("protheus_api_config", "licenses_path", "/api/sami/v1/softwares", "/api/atlas/v1/softwares"),
    ("unlock_request_log", "performed_by", "SAMI (formulário)", "ATLAS (formulário)"),
    ("email_log", "triggered_by", "SAMI (formulário)", "ATLAS (formulário)"),
]


def _rename_sami_values(existing_tables):
    inspector = db.inspect(db.engine)
    for table, column, old, new in _RENAMED_VALUES:
        if table not in existing_tables or column not in {c["name"] for c in inspector.get_columns(table)}:
            continue
        with db.engine.begin() as conn:
            conn.execute(db.text(f"UPDATE {table} SET {column} = :new WHERE {column} = :old"), {"new": new, "old": old})


def _add_sophos_to_reports() -> None:
    """Endpoint de Segurança (dez/2026): entra no relatório de inconformidades das filiais que já
    recebem o Windows 10 (a máquina só aparece depois do prazo em Conexões > Sophos)."""
    from atlas.models import InconformityReportBranch

    order = ("modulo1", "modulo4", "sophos", "modulo6", "licencas", "telefonia")
    for branch in InconformityReportBranch.query.all():
        modules = branch.module_list
        if "modulo4" in modules and "sophos" not in modules:
            branch.modules = ",".join(m for m in order if m in modules or m == "sophos")


def _recompute_rental_requests() -> None:
    """Dez/2026: "Atendida"/"Encerrada com saldo" passaram a exigir todas as vagas concluídas; as
    que ainda têm equipamento a caminho da obra viram "Em entrega à obra"."""
    from atlas import locacoes
    from atlas.models import RentalRequest

    for req in RentalRequest.query.filter(RentalRequest.status.in_(
            (RentalRequest.STATUS_ATENDIDA, RentalRequest.STATUS_ENCERRADA)), RentalRequest.deleted_at.is_(None)).all():
        locacoes.recompute_status(req)


def _protheus_api_to_assets() -> None:
    """Dez/2026: a API REST do Protheus deixou de ser para as licenças (ZZY) e passou a registrar os
    patrimônios na ZZ4 (atlas/protheus_patrimonios.py). A rota padrão das licenças, que nunca existiu
    no Protheus, vira a rota padrão dos patrimônios; uma rota já trocada pelo usuário fica como está.
    Também corrige a primeira rota padrão dos patrimônios (/api/atlas/v1/...), que não existe: a da
    API é /api/v1/patrimonio (testada em 11/12/2026)."""
    from atlas.models import ProtheusApiConfig

    for cfg in ProtheusApiConfig.query.all():
        if cfg.endpoint_path in ("/api/atlas/v1/softwares", "/api/sami/v1/softwares", "/api/atlas/v1/patrimonio"):
            cfg.endpoint_path = ProtheusApiConfig.DEFAULT_ENDPOINT


def _run_once(name: str, fn) -> None:
    """Ajuste de dados que roda uma única vez por banco (registro em `data_migrations`)."""
    from atlas.models import DataMigration

    if db.session.get(DataMigration, name) is not None:
        return
    fn()
    db.session.add(DataMigration(name=name))
    db.session.commit()


# Administradores do login com conta Microsoft (nov/2026): já entram aprovados, como administradores.
MICROSOFT_ADMINS = ("luis.kara@milplan.com.br", "maikon.bonomi@milplan.com.br")


def _seed_microsoft_admins() -> None:
    """Garante os administradores iniciais do login Microsoft. Usuário já existente com o e-mail
    (ou com o login igual à parte antes do @) é aproveitado, para manter o histórico dele; senão
    é criado. A conta Microsoft é vinculada pelo e-mail no primeiro login (atlas/entra_login.py)."""
    import secrets

    from atlas.entra_login import unique_username
    from atlas.models import User

    for email in MICROSOFT_ADMINS:
        local = email.split("@")[0]
        user = User.query.filter(db.func.lower(User.email) == email).first()
        if user is None:
            user = User.query.filter(db.func.lower(User.username) == local, User.email.is_(None)).first()
        if user is None:
            first, _, last = local.partition(".")
            user = User(username=unique_username(email), first_name=first.title(), last_name=last.title())
            user.set_password(secrets.token_urlsafe(32))  # sem senha utilizável: entra pela Microsoft
            db.session.add(user)
        user.email = email
        user.is_admin = True
        user.active = True
        user.perfil = User.PERFIL_SEDE
        user.access_status = User.ACCESS_APPROVED
    db.session.commit()

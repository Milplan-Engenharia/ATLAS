import os
import secrets
from datetime import datetime, timedelta

import click
from flask import Flask, request

from atlas.catalog import MENU_GROUPS, visible_categories
from atlas.config import Config, INSTANCE_DIR
from atlas.extensions import db, login_manager
from atlas.timezone import format_brasilia


def create_app(config_class=Config):
    os.makedirs(INSTANCE_DIR, exist_ok=True)

    app = Flask(__name__)
    app.config.from_object(config_class)
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(minutes=app.config["SESSION_IDLE_MINUTES"])
    # Muda a cada início do servidor: sessões abertas antes de um reinício deixam de valer
    # (atlas/auth.py), então reabrir o ATLAS depois de reiniciado sempre pede login.
    app.config["BOOT_ID"] = secrets.token_hex(16)

    db.init_app(app)
    login_manager.init_app(app)

    with app.app_context():
        # Quem está gravando no banco, para o logs/banco_ocupado.log do "database is locked".
        from atlas import db_atividade

        db_atividade.install(app, db.engine)
        from atlas import models  # noqa: F401  (registra os models antes do create_all)
        from atlas.db_migrations import run_light_migrations

        # Cria só as tabelas que ainda não existem (ex.: dispatch_items do Módulo 5);
        # colunas novas em tabelas existentes continuam em db_migrations.
        db.create_all()
        run_light_migrations()
        # Implementações do pacote instalado (CHANGELOG_PACOTE.json) para as Novidades.
        from atlas.patch_notes import import_package_changelog

        import_package_changelog()

    from atlas import auth
    from atlas.blueprints import (
        acompanhamento_emc,
        acompanhamento_microsoft,
        avisos,
        colaborador,
        colaboradores_api,
        contratados,
        dashboard,
        desbloqueio,
        devolucao,
        faturamento,
        geral,
        locacao,
        m365,
        m365_api,
        modulo1,
        modulo4,
        modulo5,
        modulo6,
        notificacoes,
        novidades,
        registro,
        settings,
        sophos,
        telefonia,
        usuarios,
    )

    app.register_blueprint(auth.bp)
    app.register_blueprint(dashboard.bp)
    app.register_blueprint(settings.bp)
    app.register_blueprint(notificacoes.bp)
    app.register_blueprint(geral.bp)
    app.register_blueprint(modulo1.bp)
    app.register_blueprint(modulo4.bp)
    app.register_blueprint(sophos.bp)
    app.register_blueprint(modulo5.bp)
    app.register_blueprint(devolucao.bp)
    app.register_blueprint(locacao.bp)
    app.register_blueprint(desbloqueio.bp)
    app.register_blueprint(modulo6.bp)
    app.register_blueprint(contratados.bp)
    app.register_blueprint(m365.bp)
    app.register_blueprint(m365_api.bp)
    app.register_blueprint(colaboradores_api.bp)
    app.register_blueprint(faturamento.bp)
    app.register_blueprint(telefonia.bp)
    app.register_blueprint(registro.bp)
    app.register_blueprint(usuarios.bp)
    app.register_blueprint(novidades.bp)
    app.register_blueprint(novidades.editor_bp)
    app.register_blueprint(avisos.bp)
    app.register_blueprint(colaborador.bp)
    app.register_blueprint(acompanhamento_emc.bp)
    app.register_blueprint(acompanhamento_microsoft.bp)

    @app.context_processor
    def inject_catalog():
        # atlas_test_mode: selo "Modo de teste" no topo (várias telas passam o próprio `config`).
        from flask_login import current_user

        return {"tool_categories": visible_categories(current_user), "menu_groups": MENU_GROUPS,
                "atlas_test_mode": app.config["TEST_MODE"]}

    # Datas do banco (UTC) sempre exibidas no horário de Brasília: {{ dt|brt }}.
    app.add_template_filter(format_brasilia, "brt")
    # Valor em reais sem o símbolo: 1234.5 -> "1.234,50" (campos de Configurações > EMC).
    from atlas.acompanhamento_emc import brl_plain

    app.add_template_filter(brl_plain, "brl_plain")
    # Número de série da API da EMC: sempre só os últimos 8 dígitos na tela (regra de
    # atlas/emc_lookup.py; o banco guarda a série completa).
    from atlas.emc_lookup import normalize_serial_key

    app.add_template_filter(normalize_serial_key, "emc_serie")
    # Linha telefônica só com dígitos -> (31) 99999-9999.
    from atlas.telefonia import _phone

    app.add_template_filter(lambda line: _phone(line or ""), "telefone")
    # Contadores do Absolute (ativos x agente desativado) — templates/_listagem.html (absolute_device_counts).
    from atlas.models import Device

    app.add_template_global(Device.agent_status_counts, "absolute_device_counts")
    # Nome da tela de uma linha do audit_log (coluna "Última ação" de Dispositivos > Geral).
    from atlas.catalog import MODULE_LABELS

    app.add_template_global(lambda module: MODULE_LABELS.get(module, module or ""), "module_label")
    # Login com conta Microsoft (atlas/entra_login.py): "Alterar senha" só com login por senha
    # valendo; contador de pedidos de acesso no menu Usuários (administradores).
    from atlas import entra_login
    from atlas.models import User

    app.add_template_global(entra_login.password_login_allowed, "password_login_allowed")
    app.add_template_global(lambda: User.query.filter_by(access_status=User.ACCESS_PENDING).count(),
                            "pending_access_count")
    # Megafone das Novidades no cabeçalho (base.html): edições não lidas e rascunhos para revisar.
    from atlas import patch_notes

    app.add_template_global(patch_notes.shows_megaphone, "novidades_visivel")
    app.add_template_global(patch_notes.unread_count, "novidades_nao_lidas")
    app.add_template_global(patch_notes.pending_drafts_count, "novidades_rascunhos")
    app.add_template_global(patch_notes.enabled, "novidades_ativas")
    # Sininho do cabeçalho (atlas/avisos.py): notificações do usuário (todo e-mail que o ATLAS manda).
    from atlas import avisos as avisos_rules

    app.add_template_global(avisos_rules.unread_count, "avisos_nao_lidas")
    app.add_template_global(avisos_rules.recent, "avisos_recentes")

    @app.after_request
    def locacao_avisos(response):
        # Sininho das locações: as mudanças de vaga desta requisição viram e-mail/aviso agora,
        # depois do commit (atlas/locacoes.py::notify_watchers; nunca levanta erro).
        from atlas import locacoes

        if locacoes.pending_notifications():
            locacoes.notify_watchers()
        return response

    @app.after_request
    def no_store(response):
        # Páginas do ATLAS não ficam no cache do navegador: depois de sair (ou da sessão
        # expirar), "Voltar"/reabrir a aba não mostra dados sem passar pelo login.
        if request.endpoint != "static":
            response.headers["Cache-Control"] = "no-store"
        # Cabeçalhos de segurança (ATLAS publicado na internet — DEPLOY.md, passo 13).
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        if request.is_secure:
            # Navegador passa a usar só HTTPS neste endereço por 1 ano. is_secure vem do
            # X-Forwarded-Proto do IIS, aceito só do proxy confiável (serve.py).
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        return response

    register_cli(app)

    return app


def register_cli(app: Flask):
    @app.cli.command("init-db")
    def init_db():
        """Cria as tabelas do banco local (SQLite)."""
        with app.app_context():
            db.create_all()
        click.echo("Banco de dados inicializado em instance/sami.db")

    @app.cli.command("create-user")
    @click.argument("username")
    @click.password_option()
    @click.option("--admin", is_flag=True, help="Marca o usuário como administrador (Usuários e Configurações).")
    def create_user(username, password, admin):
        """Cria (ou redefine a senha de) um usuário do ATLAS.

        Com --admin também dá o perfil de administrador — caminho para recuperar o acesso a
        Usuários/Configurações se nenhum administrador conseguir entrar."""
        from atlas.models import User

        with app.app_context():
            user = User.query.filter_by(username=username).first()
            if user is None:
                user = User(username=username)
                db.session.add(user)
                click.echo(f"Criando usuário '{username}'.")
            else:
                click.echo(f"Usuário '{username}' já existe, redefinindo senha.")
            user.set_password(password)
            if admin:
                user.is_admin = True
                user.active = True
                click.echo(f"'{username}' marcado como administrador.")
            db.session.commit()

    @app.cli.command("mfa")
    @click.option("--desligar", is_flag=True, help="Desliga a verificação por e-mail no login.")
    def mfa_command(desligar):
        """Mostra (ou desliga) a verificação em duas etapas do login (atlas/mfa.py).

        Recuperação: se a conta que envia os códigos parar de funcionar, ninguém consegue
        entrar — `mfa --desligar` libera o login só com usuário e senha até ela ser corrigida
        em Configurações > Contas de E-mail."""
        from atlas import mfa

        with app.app_context():
            cfg = mfa.get_config()
            if desligar:
                cfg.enabled = False
                cfg.updated_at = datetime.utcnow()
                cfg.updated_by = "linha de comando"
                db.session.commit()
                click.echo("Verificação por e-mail no login DESLIGADA.")
                return
            account = cfg.account.display if cfg.account else "nenhuma"
            click.echo(f"Verificação por e-mail: {'ligada' if cfg.enabled else 'desligada'}; "
                       f"conta de envio: {account}; validade: {cfg.validity_days} dias.")

    @app.cli.command("login-microsoft")
    @click.option("--desligar", is_flag=True, help="Volta a aceitar o login por usuário e senha.")
    def login_microsoft_command(desligar):
        """Mostra (ou desliga) a exigência de login com conta Microsoft (atlas/entra_login.py).

        Recuperação: se o login Microsoft parar (aplicativo do Entra ID, segredo vencido), ninguém
        entra — `login-microsoft --desligar` volta a aceitar usuário e senha. Quem não tem senha
        conhecida recebe uma com `create-user <login> --admin`."""
        from atlas import entra_login

        with app.app_context():
            cfg = entra_login.get_config()
            if desligar:
                cfg.enabled = False
                cfg.updated_at = datetime.utcnow()
                cfg.updated_by = "linha de comando"
                db.session.commit()
                click.echo("Login só com conta Microsoft DESLIGADO: usuário e senha voltam a valer.")
                return
            app_label = "o de Conexões > SharePoint" if cfg.use_sharepoint_app else f"próprio ({cfg.client_id or 'sem client ID'})"
            click.echo(f"Login Microsoft: {'obrigatório' if cfg.enabled else 'opcional (senha também vale)'}; "
                       f"configurado: {'sim' if entra_login.is_configured() else 'não'}; aplicativo: {app_label}.")

    @app.cli.command("rename-user")
    @click.argument("old_username")
    @click.argument("new_username")
    @click.option("--yes", is_flag=True, help="Não pede confirmação.")
    def rename_user(old_username, new_username, yes):
        """Renomeia o login de um usuário, inclusive no histórico.

        O login é gravado como texto em todas as colunas "quem fez" (*_by: performed_by,
        updated_by, decided_by, triggered_by...), por isso a tela Usuários não permite
        alterá-lo. Este comando troca o login no cadastro e em todas essas colunas, numa
        única transação. Rodar com o serviço do ATLAS parado.
        """
        from atlas.blueprints.usuarios import USERNAME_RE
        from atlas.models import User

        # submitted_by é o e-mail/nome de quem enviou o formulário no SharePoint, não um login do ATLAS.
        skip_columns = {"submitted_by"}

        with app.app_context():
            user = User.query.filter_by(username=old_username).first()
            if user is None:
                raise click.ClickException(f"Usuário '{old_username}' não encontrado.")
            if not USERNAME_RE.match(new_username):
                raise click.ClickException(
                    "Login inválido: use de 3 a 80 caracteres entre letras, números, ponto, hífen e sublinhado."
                )
            if User.query.filter(db.func.lower(User.username) == new_username.lower(), User.id != user.id).first():
                raise click.ClickException(f"Já existe um usuário com o login '{new_username}'.")

            columns = [
                (table, column)
                for table in db.metadata.sorted_tables
                for column in table.columns
                if column.name.endswith("_by") and column.name not in skip_columns
            ]
            counts = {}
            for table, column in columns:
                n = db.session.execute(
                    db.select(db.func.count()).select_from(table).where(column == old_username)
                ).scalar()
                if n:
                    counts[f"{table.name}.{column.name}"] = n

            click.echo(f"Renomear '{old_username}' -> '{new_username}' ({user.full_name or 'sem nome'}).")
            click.echo("Registros de histórico a atualizar:")
            for name, n in counts.items():
                click.echo(f"  {name}: {n}")
            if not counts:
                click.echo("  (nenhum)")
            if not yes:
                click.confirm("Confirmar?", abort=True)

            try:
                user.username = new_username
                for table, column in columns:
                    db.session.execute(table.update().where(column == old_username).values({column.name: new_username}))
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise
            click.echo(f"Login renomeado para '{new_username}'. A senha continua a mesma.")

    @app.cli.command("delete-user")
    @click.argument("username")
    @click.option("--yes", is_flag=True, help="Não pede confirmação.")
    def delete_user(username, yes):
        """Exclui um usuário sem registros no ATLAS (atlas/usuarios_exclusao.py).

        Ter entrado no ATLAS não impede. Recusa se o login aparece em qualquer histórico ou se é o
        único administrador ativo — para esses, desativar o usuário na tela Usuários (ou, se for a
        mesma pessoa com outra conta, trocar o e-mail no cadastro)."""
        from atlas import usuarios_exclusao
        from atlas.models import User

        with app.app_context():
            user = User.query.filter(db.func.lower(User.username) == username.lower()).first()
            if user is None:
                raise click.ClickException(f"Usuário '{username}' não encontrado.")
            result = usuarios_exclusao.check(user)
            label = f"'{user.username}' ({user.full_name or 'sem nome'}, {user.email or 'sem e-mail'}, {user.access_status})"
            if not result.allowed:
                click.echo(f"{label} NÃO pode ser excluído:")
                for reason in result.blockers:
                    click.echo(f"  - {reason}")
                raise click.ClickException("Para tirar o acesso, desative o usuário na tela Usuários.")
            click.echo(f"{label} não tem registros no histórico do ATLAS.")
            if result.removed_with_user:
                click.echo("Apagado junto: " + "; ".join(result.removed_with_user) + ".")
            if not yes:
                click.confirm("Excluir definitivamente?", abort=True)
            usuarios_exclusao.delete(user)
            click.echo(f"Usuário '{user.username}' excluído.")

    @app.cli.command("m365-importar-historico")
    @click.argument("arquivo", required=False, type=click.Path(exists=True, dir_okay=False))
    def m365_import_history(arquivo):
        """Refaz a importação do histórico de licenças anterior à coleta (linha do tempo de
        Microsoft > Movimentações de Licenças). Sem ARQUIVO, usa atlas/data/m365_historico_licencas.csv.
        Normalmente não é preciso: a primeira leitura do Graph importa sozinha."""
        from atlas import m365
        from atlas.models import M365SkuHistory

        with app.app_context():
            if not M365SkuHistory.query.filter(M365SkuHistory.origin.is_(None)).first():
                result = m365.refresh()
                if result.error:
                    raise click.ClickException(f"Sem leitura do Microsoft 365 para ancorar o histórico: {result.error}")
            items = None
            client = m365.client_for(m365.get_config())
            if client is not None:
                try:
                    items = client.subscribed_skus()
                except Exception as exc:
                    click.echo(f"Graph indisponível ({exc}); licenças pela coluna sku do arquivo.")
            click.echo(m365.import_history(arquivo or m365.HISTORY_SEED, items))

    @app.cli.command("licencas-copiar-protheus")
    @click.option("--aplicar", is_flag=True, help="Grava a cópia (sem esta opção só mostra a prévia).")
    @click.option("--cache", "usar_cache", is_flag=True, help="Usa a cópia antiga já sincronizada em vez de ler a view.")
    @click.option("--usuario", default="cli", show_default=True, help="Login registrado como autor da cópia.")
    def licencas_copiar_protheus(aplicar, usar_cache, usuario):
        """Cópia única da VIEW_BI_TI_SOFT (licenças) para o ATLAS, com padronização
        (atlas/licencas_migracao.py). Mesma rotina do botão em Softwares > Contratados."""
        from atlas import licencas_migracao as M

        with app.app_context():
            cfg = M.get_config()
            if cfg.migrated_at is not None:
                raise click.ClickException(f"a cópia já foi feita em {cfg.migrated_at:%d/%m/%Y %H:%M} (UTC) por {cfg.migrated_by}")
            try:
                result = M.plan(prefer_cache=usar_cache)
            except M.MigrationError as exc:
                raise click.ClickException(str(exc)) from exc
            for line in M.summary_lines(result):
                click.echo(line)
            for p in result.licenses:
                r = p.record
                venc = "perpétua" if r.get("perpetua") else (f"{r['data_fim']:%d/%m/%Y}" if r.get("data_fim") else "a definir")
                click.echo(f"  {p.codigo}  {r.get('descricao') or ''}  {venc}  {r.get('colaborador') or ''}")
            if not aplicar:
                db.session.rollback()
                click.echo("Prévia apenas. Rode de novo com --aplicar para gravar.")
                return
            try:
                summary = M.apply(result, usuario)
            except M.MigrationError as exc:
                db.session.rollback()
                raise click.ClickException(str(exc)) from exc
            db.session.commit()
            click.echo(f"Cópia gravada: {summary['licencas']} licença(s).")

    @app.cli.command("patchnotes-importar")
    @click.argument("arquivo", type=click.Path(exists=True, dir_okay=False))
    def patchnotes_import(arquivo):
        """Importa um CHANGELOG_PACOTE.json para as implementações das Novidades (idempotente:
        commits já importados são ignorados). Implantado em = data desta importação."""
        from atlas.patch_notes import enabled, import_changelog

        with app.app_context():
            if not enabled():
                raise click.ClickException("Novidades descontinuadas (ATLAS_NOVIDADES desligado).")
            try:
                new, existing = import_changelog(arquivo, "flask patchnotes-importar")
            except (ValueError, OSError) as exc:
                raise click.ClickException(f"Arquivo inválido: {exc}") from exc
            click.echo(f"{new} implementação(ões) importada(s); {existing} já existia(m).")

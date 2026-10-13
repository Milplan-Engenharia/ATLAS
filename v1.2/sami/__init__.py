import os
import secrets
from datetime import timedelta

import click
from flask import Flask, request

from sami.catalog import TOOL_CATEGORIES
from sami.config import Config, INSTANCE_DIR
from sami.extensions import db, login_manager
from sami.timezone import format_brasilia


def create_app(config_class=Config):
    os.makedirs(INSTANCE_DIR, exist_ok=True)

    app = Flask(__name__)
    app.config.from_object(config_class)
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(minutes=app.config["SESSION_IDLE_MINUTES"])
    # Muda a cada início do servidor: sessões abertas antes de um reinício deixam de valer
    # (sami/auth.py), então reabrir o SAMI depois de reiniciado sempre pede login.
    app.config["BOOT_ID"] = secrets.token_hex(16)

    db.init_app(app)
    login_manager.init_app(app)

    with app.app_context():
        from sami import models  # noqa: F401  (registra os models antes do create_all)
        from sami.db_migrations import run_light_migrations

        # Cria só as tabelas que ainda não existem (ex.: dispatch_items do Módulo 5);
        # colunas novas em tabelas existentes continuam em db_migrations.
        db.create_all()
        run_light_migrations()

    from sami import auth
    from sami.blueprints import (
        contratados,
        dashboard,
        geral,
        modulo1,
        modulo4,
        modulo5,
        modulo6,
        notificacoes,
        registro,
        settings,
        usuarios,
    )

    app.register_blueprint(auth.bp)
    app.register_blueprint(dashboard.bp)
    app.register_blueprint(settings.bp)
    app.register_blueprint(notificacoes.bp)
    app.register_blueprint(geral.bp)
    app.register_blueprint(modulo1.bp)
    app.register_blueprint(modulo4.bp)
    app.register_blueprint(modulo5.bp)
    app.register_blueprint(modulo6.bp)
    app.register_blueprint(contratados.bp)
    app.register_blueprint(registro.bp)
    app.register_blueprint(usuarios.bp)

    @app.context_processor
    def inject_catalog():
        return {"tool_categories": TOOL_CATEGORIES}

    # Datas do banco (UTC) sempre exibidas no horário de Brasília: {{ dt|brt }}.
    app.add_template_filter(format_brasilia, "brt")
    # Contadores do Absolute (ativos x agente desativado) — templates/_listagem.html (absolute_device_counts).
    from sami.models import Device

    app.add_template_global(Device.agent_status_counts, "absolute_device_counts")

    @app.after_request
    def no_store(response):
        # Páginas do SAMI não ficam no cache do navegador: depois de sair (ou da sessão
        # expirar), "Voltar"/reabrir a aba não mostra dados sem passar pelo login.
        if request.endpoint != "static":
            response.headers["Cache-Control"] = "no-store"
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
        """Cria (ou redefine a senha de) um usuário do SAMI.

        Com --admin também dá o perfil de administrador — caminho para recuperar o acesso a
        Usuários/Configurações se nenhum administrador conseguir entrar."""
        from sami.models import User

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

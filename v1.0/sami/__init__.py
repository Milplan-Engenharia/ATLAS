import os

import click
from flask import Flask

from sami.config import Config, INSTANCE_DIR
from sami.extensions import db, login_manager


def create_app(config_class=Config):
    os.makedirs(INSTANCE_DIR, exist_ok=True)

    app = Flask(__name__)
    app.config.from_object(config_class)

    db.init_app(app)
    login_manager.init_app(app)

    with app.app_context():
        from sami.db_migrations import run_light_migrations

        run_light_migrations()

    from sami import auth
    from sami.blueprints import dashboard, modulo1, modulo4, registro, settings

    app.register_blueprint(auth.bp)
    app.register_blueprint(dashboard.bp)
    app.register_blueprint(settings.bp)
    app.register_blueprint(modulo1.bp)
    app.register_blueprint(modulo4.bp)
    app.register_blueprint(registro.bp)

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
    def create_user(username, password):
        """Cria (ou redefine a senha de) um usuário do SAMI."""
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
            db.session.commit()

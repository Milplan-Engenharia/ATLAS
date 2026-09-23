import os

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
INSTANCE_DIR = os.path.join(BASE_DIR, "instance")


class Config:
    SECRET_KEY = os.environ.get("SAMI_FLASK_SECRET_KEY", "dev-only-change-me")
    SQLALCHEMY_DATABASE_URI = "sqlite:///" + os.path.join(INSTANCE_DIR, "sami.db")
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    ENCRYPTION_KEY_PATH = os.path.join(INSTANCE_DIR, "secret.key")

    # Regra de negócio (Documentação/Abertura de Projeto - SAMI: seção 7.1): intervalo
    # mínimo entre atualizações do cache local, para não sobrecarregar Absolute/Protheus.
    MIN_SYNC_INTERVAL_MINUTES = 30

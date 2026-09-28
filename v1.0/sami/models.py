from datetime import datetime

from flask_login import UserMixin
from werkzeug.security import check_password_hash, generate_password_hash

from sami.extensions import db


class User(UserMixin, db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def set_password(self, password: str) -> None:
        self.password_hash = generate_password_hash(password)

    def check_password(self, password: str) -> bool:
        return check_password_hash(self.password_hash, password)


class AbsoluteCredential(db.Model):
    """Configuração de acesso à API do Absolute (Documentação: seção 6).

    Linha única (id=1). O client_secret fica sempre cifrado em repouso.
    """

    __tablename__ = "absolute_credential"

    id = db.Column(db.Integer, primary_key=True)
    region = db.Column(db.String(20), nullable=False, default="absolute")
    token_id = db.Column(db.String(255), nullable=False, default="")
    secret_key_encrypted = db.Column(db.Text, nullable=False, default="")
    expires_at = db.Column(db.Date, nullable=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    updated_by = db.Column(db.String(80), nullable=True)

    def is_configured(self) -> bool:
        return bool(self.token_id and self.secret_key_encrypted)


class ProtheusCredential(db.Model):
    """Configuração de acesso à view SQL Server do Protheus (Documentação: seção 6)."""

    __tablename__ = "protheus_credential"

    id = db.Column(db.Integer, primary_key=True)
    server = db.Column(db.String(255), nullable=False, default="")
    database = db.Column(db.String(255), nullable=False, default="")
    username = db.Column(db.String(255), nullable=False, default="")
    password_encrypted = db.Column(db.Text, nullable=False, default="")
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    updated_by = db.Column(db.String(80), nullable=True)

    def is_configured(self) -> bool:
        return bool(self.server and self.username)


class EmcCredential(db.Model):
    """Configuração de acesso à API de Itens de Contrato da EMC (fornecedor do Absolute).

    Usada para saber se a máquina ainda está contratada e a qual filial (via
    número de contrato) ela pertence. Linha única (id=1).
    """

    __tablename__ = "emc_credential"

    id = db.Column(db.Integer, primary_key=True)
    cnpj = db.Column(db.String(20), nullable=False, default="")
    api_key_encrypted = db.Column(db.Text, nullable=False, default="")
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    updated_by = db.Column(db.String(80), nullable=True)

    def is_configured(self) -> bool:
        return bool(self.cnpj and self.api_key_encrypted)


class EmcContractBranch(db.Model):
    """Mapeamento entre número de contrato EMC e a filial correspondente no SAMI.

    A EMC identifica os equipamentos por número de contrato; a empresa usa sua
    própria nomenclatura de filiais, então o analista mantém esse de-para aqui.
    """

    __tablename__ = "emc_contract_branch"

    id = db.Column(db.Integer, primary_key=True)
    numero_contrato = db.Column(db.String(50), unique=True, nullable=False)
    filial = db.Column(db.String(120), nullable=False)


class EmcContractItem(db.Model):
    """Cache local dos itens de contrato retornados pela EMC (GET /v1/itenscontrato).

    Mesma lógica de cache do Absolute: upsert por chave estável (`serie`, o número
    de série completo do item) a cada sincronização.
    """

    __tablename__ = "emc_contract_items"

    serie = db.Column(db.String(100), primary_key=True)
    # Chave de conciliação com o Absolute/Protheus: últimos 8 dígitos de `serie`.
    serial_key = db.Column(db.String(8), nullable=True, index=True)
    numero_contrato = db.Column(db.String(50), nullable=True, index=True)
    imobilizado = db.Column(db.String(50), nullable=True)
    modelo = db.Column(db.String(255), nullable=True)
    valor = db.Column(db.Float, nullable=True)
    data_inicio = db.Column(db.String(20), nullable=True)
    cnpj = db.Column(db.String(20), nullable=True)
    last_synced_at = db.Column(db.DateTime, default=datetime.utcnow)


class SyncState(db.Model):
    """Data/hora da última atualização do cache local por fonte (Documentação: seção 7.1)."""

    __tablename__ = "sync_state"

    id = db.Column(db.Integer, primary_key=True)
    source = db.Column(db.String(20), unique=True, nullable=False)  # "absolute" | "emc" | "protheus"
    last_synced_at = db.Column(db.DateTime, nullable=True)
    last_synced_by = db.Column(db.String(80), nullable=True)
    device_count = db.Column(db.Integer, default=0)


class Device(db.Model):
    """Cache local dos dispositivos retornados pelo Absolute (GET /v3/reporting/devices)."""

    __tablename__ = "devices"

    # agentStatus do Absolute: "A" = agente ativo, "D" = agente desativado
    # (únicos dois valores observados nos dados reais).
    AGENT_STATUS_ACTIVE = "A"

    device_uid = db.Column(db.String(64), primary_key=True)
    esn = db.Column(db.String(64), nullable=True, index=True)
    device_name = db.Column(db.String(255), nullable=True, index=True)
    serial_number = db.Column(db.String(255), nullable=True, index=True)
    current_username = db.Column(db.String(255), nullable=True)
    agent_status = db.Column(db.String(20), nullable=True)
    device_status = db.Column(db.String(50), nullable=True)
    # operatingSystem.name / .build (ex.: "Microsoft Windows 10 Pro" / "19045").
    os_name = db.Column(db.String(255), nullable=True, index=True)
    os_build = db.Column(db.String(20), nullable=True)
    # lastConnectedDateTimeUtc — última conexão/sincronização do agente com o Absolute.
    last_connected_at = db.Column(db.DateTime, nullable=True)
    last_synced_at = db.Column(db.DateTime, default=datetime.utcnow)

    @classmethod
    def active_query(cls):
        """Query base para todas as telas de listagem do SAMI: só considera
        máquinas com o agente ativo no Absolute (agentStatus == "A")."""
        return cls.query.filter_by(agent_status=cls.AGENT_STATUS_ACTIVE)


class AuditLog(db.Model):
    """Log de auditoria de bloqueio/desbloqueio (Documentação: seção 8)."""

    __tablename__ = "audit_log"

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    module = db.Column(db.String(20), nullable=False)  # "modulo1" | "modulo2" | "modulo3" | "modulo4"
    action = db.Column(db.String(20), nullable=False)  # "freeze" | "remove-freeze"
    device_uid = db.Column(db.String(64), nullable=False, index=True)
    device_name = db.Column(db.String(255), nullable=True)
    serial_number = db.Column(db.String(255), nullable=True)
    performed_by = db.Column(db.String(80), nullable=False)
    status = db.Column(db.String(20), nullable=False)  # "success" | "failed"
    absolute_request_uid = db.Column(db.String(64), nullable=True)
    error_message = db.Column(db.Text, nullable=True)

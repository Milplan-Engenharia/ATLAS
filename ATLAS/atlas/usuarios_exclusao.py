"""Exclusão de usuário que nunca usou o ATLAS (comando `flask --app run.py delete-user <login>`).

O cadastro não tem exclusão porque o login fica gravado como texto no histórico (colunas *_by).
Este comando é a exceção para cadastros que nunca foram usados — ex.: criado por engano, ou um
pedido de acesso pela conta Microsoft que não vai ser aprovado. Só exclui se não achar nenhum
sinal de uso:

- o login em qualquer coluna "quem fez" (*_by) de qualquer tabela — varre o model inteiro, então
  tabelas futuras entram sozinhas. Fora: `submitted_by` (e-mail de quem preencheu o formulário do
  SharePoint, não um login) e os avisos do próprio pedido de acesso no log de e-mails;
- login registrado (`last_login_at`) de usuário aprovado — as tentativas de quem ainda aguarda
  aprovação não contam, porque ele nunca entrou;
- linhas ligadas ao id que só existem com uso: sessões do Widget de Licenças, navegadores
  liberados na verificação por e-mail e preferências de tela.

Configuração feita por um administrador para o usuário (obras do perfil Obra, papel no Widget de
Licenças) e códigos de verificação pendentes não são uso: saem junto com o cadastro.
"""
from dataclasses import dataclass, field

from atlas.extensions import db
from atlas.models import EmailLog, User

SKIP_BY_COLUMNS = {"submitted_by"}
# Tabelas com user_id: as de uso impedem a exclusão; as demais são apagadas junto.
USAGE_TABLES = {
    "m365_api_tokens": "sessões do Widget de Licenças",
    "mfa_trusted_devices": "navegadores liberados na verificação por e-mail",
    "user_preferences": "preferências de tela gravadas",
}


@dataclass
class DeletionCheck:
    user: User
    blockers: list[str] = field(default_factory=list)  # motivos que impedem a exclusão
    removed_with_user: list[str] = field(default_factory=list)  # configuração apagada junto

    @property
    def allowed(self) -> bool:
        return not self.blockers


def _user_fk_tables():
    for table in db.metadata.sorted_tables:
        for column in table.columns:
            if any(fk.column.table.name == "users" for fk in column.foreign_keys):
                yield table, column


def check(user: User, acting_username: str | None = None) -> DeletionCheck:
    result = DeletionCheck(user)
    if acting_username and user.username == acting_username:
        result.blockers.append("é o seu próprio usuário")
    if user.is_admin and user.active:
        others = User.query.filter(User.is_admin.is_(True), User.active.is_(True), User.id != user.id).count()
        if not others:
            result.blockers.append("é o único administrador ativo")
    if user.is_approved and user.last_login_at:
        result.blockers.append(f"já entrou no ATLAS (último login em {user.last_login_at:%d/%m/%Y %H:%M} UTC)")

    for table in db.metadata.sorted_tables:
        for column in table.columns:
            if not column.name.endswith("_by") or column.name in SKIP_BY_COLUMNS:
                continue
            query = db.select(db.func.count()).select_from(table).where(column == user.username)
            if table.name == EmailLog.__tablename__:
                query = query.where(table.c.kind != EmailLog.KIND_ACESSO)
            n = db.session.execute(query).scalar()
            if n:
                result.blockers.append(f"{n} registro(s) em {table.name}.{column.name}")

    for table, column in _user_fk_tables():
        n = db.session.execute(db.select(db.func.count()).select_from(table).where(column == user.id)).scalar()
        if not n:
            continue
        if table.name in USAGE_TABLES:
            result.blockers.append(f"{n} em {table.name} ({USAGE_TABLES[table.name]})")
        else:
            result.removed_with_user.append(f"{n} em {table.name}")
    return result


def delete(user: User) -> None:
    """Apaga o usuário e a configuração ligada a ele. Só chamar com `check(user).allowed`."""
    try:
        for table, column in _user_fk_tables():
            if table.name not in USAGE_TABLES:
                db.session.execute(table.delete().where(column == user.id))
        db.session.delete(user)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

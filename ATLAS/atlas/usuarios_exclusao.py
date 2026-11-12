"""Exclusão de usuário sem registros no ATLAS (comando `flask --app run.py delete-user <login>`).

O cadastro não tem exclusão porque o login fica gravado como texto no histórico (colunas *_by).
Este comando é a exceção para cadastros sem nenhum registro de trabalho — ex.: criado por engano,
entrou com a conta Microsoft errada, ou um pedido de acesso que não vai ser aprovado.

Impede a exclusão:
- o login em qualquer coluna "quem fez" (*_by) de qualquer tabela — varre o model inteiro, então
  tabelas futuras entram sozinhas. Fora: `submitted_by` (e-mail de quem preencheu o formulário do
  SharePoint, não um login), as linhas que saem junto com o usuário (abaixo) e, no log de e-mails,
  os envios gerados só pelo login dele (pedido de acesso, código de verificação);
- ser o seu próprio usuário ou o único administrador ativo.

Ter entrado no ATLAS não impede. Sai junto com o cadastro tudo o que é só do login ou da
configuração dele: as linhas ligadas ao id (sessões do Widget de Licenças, navegadores liberados
na verificação por e-mail, preferências de tela, códigos pendentes, obras do perfil Obra, papel no
widget), além do vínculo com a conta Microsoft e da data do último login, que ficam no próprio cadastro.
"""
from dataclasses import dataclass, field

from atlas.extensions import db
from atlas.models import EmailLog, User

SKIP_BY_COLUMNS = {"submitted_by"}
# Envios disparados só por alguém entrar (não são trabalho no ATLAS).
LOGIN_EMAIL_KINDS = (EmailLog.KIND_ACESSO, EmailLog.KIND_VERIFICACAO)


@dataclass
class DeletionCheck:
    user: User
    blockers: list[str] = field(default_factory=list)  # motivos que impedem a exclusão
    removed_with_user: list[str] = field(default_factory=list)  # o que é apagado junto

    @property
    def allowed(self) -> bool:
        return not self.blockers


def _user_fk_columns() -> dict:
    """{tabela: coluna com chave estrangeira para users.id}."""
    found = {}
    for table in db.metadata.sorted_tables:
        for column in table.columns:
            if table.name != User.__tablename__ and any(fk.column.table.name == "users" for fk in column.foreign_keys):
                found[table] = column
    return found


def check(user: User, acting_username: str | None = None) -> DeletionCheck:
    result = DeletionCheck(user)
    if acting_username and user.username == acting_username:
        result.blockers.append("é o seu próprio usuário")
    if user.is_admin and user.active:
        others = User.query.filter(User.is_admin.is_(True), User.active.is_(True), User.id != user.id).count()
        if not others:
            result.blockers.append("é o único administrador ativo")

    owned = _user_fk_columns()
    for table in db.metadata.sorted_tables:
        for column in table.columns:
            if not column.name.endswith("_by") or column.name in SKIP_BY_COLUMNS:
                continue
            query = db.select(db.func.count()).select_from(table).where(column == user.username)
            if table in owned:  # linhas do próprio usuário (ex.: sessão do widget que ele encerrou) saem junto
                query = query.where(owned[table] != user.id)
            if table.name == User.__tablename__:
                query = query.where(table.c.id != user.id)
            if table.name == EmailLog.__tablename__:
                query = query.where(table.c.kind.notin_(LOGIN_EMAIL_KINDS))
            n = db.session.execute(query).scalar()
            if n:
                result.blockers.append(f"{n} registro(s) em {table.name}.{column.name}")

    for table, column in owned.items():
        n = db.session.execute(db.select(db.func.count()).select_from(table).where(column == user.id)).scalar()
        if n:
            result.removed_with_user.append(f"{n} em {table.name}")
    if user.entra_oid:
        result.removed_with_user.append("vínculo com a conta Microsoft")
    return result


def delete(user: User) -> None:
    """Apaga o usuário e o que é só dele. Só chamar com `check(user).allowed`."""
    try:
        for table, column in _user_fk_columns().items():
            db.session.execute(table.delete().where(column == user.id))
        db.session.delete(user)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

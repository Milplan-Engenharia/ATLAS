"""Acesso ao SQL Server do Protheus (Configurações > Conexões > Protheus).

Conexão pelo `pymssql` (driver TDS embutido no pacote — o servidor do ATLAS não precisa de
driver ODBC instalado), com as credenciais de `ProtheusCredential`.

Cada funcionalidade do ATLAS que lê o Protheus (FEATURES) tem uma view configurável
(`ProtheusView.view_name`) e, se necessário, uma consulta SQL própria (`custom_sql`) que
substitui o padrão `SELECT * FROM <view>`. No SQL, o marcador {{ view }} vira o nome da
view configurada.

Somente leitura: só aceita uma instrução SELECT (ou WITH ... SELECT), sem comandos de
alteração, e toda consulta termina com ROLLBACK. Ainda assim, o usuário do banco
informado deve ter só permissão de leitura nas views.
"""
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

from atlas.extensions import db
from atlas.models import ProtheusCredential, ProtheusView
from atlas.security import decrypt_secret

LOGIN_TIMEOUT = 10  # segundos para conectar
QUERY_TIMEOUT = 60  # segundos por consulta
PREVIEW_ROWS = 50
MAX_CELL = 200  # caracteres exibidos por célula na prévia

VIEW_MARKER_RE = re.compile(r"\{\{\s*view\s*\}\}", re.IGNORECASE)
# [esquema.]nome, com ou sem colchetes (ex.: dbo.VW_ATLAS_ATIVOS, [dbo].[VW ATLAS]).
VIEW_NAME_RE = re.compile(r"^(\[[^\[\]]+\]|[A-Za-z_][\w$#@]*)(\.(\[[^\[\]]+\]|[A-Za-z_][\w$#@]*)){0,2}$")
# Comandos que alteram dados/estrutura ou executam código — recusados no SQL personalizado.
FORBIDDEN_RE = re.compile(
    r"\b(insert|update|delete|merge|drop|alter|create|truncate|exec|execute|grant|revoke|deny|"
    r"backup|restore|dbcc|shutdown|kill|bulk|openrowset|opendatasource|openquery|xp_\w+|sp_\w+|into|use)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Feature:
    id: str
    label: str
    description: str
    default_view: str = ""  # sugerido ao criar a configuração (o administrador pode trocar)


# Funcionalidades que buscam dados no Protheus (ids = módulos de atlas/catalog.py).
FEATURES: dict[str, Feature] = {
    f.id: f
    for f in (
        Feature("modulo2", "User Login", "Colaborador responsável por cada máquina (usuário logado x responsável)."),
        Feature("modulo3", "Registros Ativo", "Patrimônios com registro ativo no ativo fixo do Protheus."),
        Feature(
            "contratados",
            "Softwares contratados",
            "Licenças de software (tabela ZZY). Usada só na cópia única para o ATLAS (Softwares > Contratados), "
            "que passou a ser a fonte das licenças.",
            "VIEW_BI_TI_SOFT",
        ),
        Feature(
            "colaboradores",
            "Cadastro de colaboradores",
            "Colaboradores (FILIAL, MAT, NOME, ADMISSA, DEMISSA, FUNCAO, SETOR): aviso de novos admitidos às TIs de obra.",
            "VIEW_BI_TI_SRA",
        ),
        Feature(
            "faturamento",
            "Faturamento Microsoft",
            "Colaboradores (FILIAL, MAT, NOME, ADMISSA, DEMISSA, CENTRO_CUSTO, SITUACAO, EMAIL): filial que paga "
            "as licenças de cada conta do Microsoft 365.",
        ),
        Feature(
            "telefonia",
            "Faturamento Telefonia",
            "Movimentação das linhas telefônicas (RA_FILIAL, RA_MAT, RA_NOME, ZAC_NUMERO, ZAC_OPERAD, ZAC_STATUS, "
            "ZZ4_DTINI, ZZ4_DTFIM, ZZ4_DESCPT...): quem usou cada linha no período do rateio da conta da operadora.",
        ),
        Feature(
            "devolucao",
            "Movimentação de dispositivos",
            "Notas de movimentação dos itens locados (C6_DATFAT, C6_NOTA, C6_SERIE, C6_DESCRI, A2_NOME, ORIGEM, "
            "DESTINO): andamento da Solicitar Devolução (nota da obra para a sede e nota de devolução à EMC) e "
            "\"Enviado à obra\" da Solicitar Locação (nota da sede, ORIGEM 0001, para a obra).",
            "VIEW_BI_TI_MOV_LOCADO",
        ),
    )
}


class ProtheusError(Exception):
    pass


# --- configuração ----------------------------------------------------------------------


def get_credential() -> ProtheusCredential:
    cred = db.session.get(ProtheusCredential, 1)
    if cred is None:
        cred = ProtheusCredential(id=1)
        db.session.add(cred)
        db.session.commit()
    return cred


def get_views() -> dict[str, ProtheusView]:
    """Uma linha por funcionalidade (criada vazia na primeira vez)."""
    views = {v.feature: v for v in ProtheusView.query.all()}
    created = False
    for feature_id in FEATURES:
        if feature_id not in views:
            views[feature_id] = ProtheusView(feature=feature_id, view_name=FEATURES[feature_id].default_view or None)
            db.session.add(views[feature_id])
            created = True
    if created:
        db.session.commit()
    return {feature_id: views[feature_id] for feature_id in FEATURES}


def view_name_error(name: str) -> str | None:
    if not name:
        return None
    if len(name) > 255 or not VIEW_NAME_RE.match(name):
        return f"nome de view inválido: \"{name}\" (use esquema.nome, ex.: dbo.VW_ATLAS_ATIVOS)"
    return None


def _strip_comments(sql: str) -> str:
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    return re.sub(r"--[^\n]*", " ", sql)


def _strip_literals(sql: str) -> str:
    """Remove textos entre aspas, para as palavras proibidas não pegarem conteúdo de filtro."""
    return re.sub(r"'(?:[^']|'')*'", "''", sql)


def sql_error(sql: str) -> str | None:
    """Valida o SQL personalizado: uma única consulta de leitura."""
    if not sql or not sql.strip():
        return None
    code = _strip_literals(_strip_comments(sql)).strip().rstrip(";").strip()
    if ";" in code:
        return "use uma única consulta (sem \";\" separando comandos)"
    if not re.match(r"^(select|with)\b", code, re.IGNORECASE):
        return "a consulta deve começar com SELECT (ou WITH ... SELECT)"
    match = FORBIDDEN_RE.search(code)
    if match:
        return f"comando não permitido na consulta: {match.group(0).upper()} (o ATLAS só lê dados)"
    return None


def build_query(view_name: str, custom_sql: str | None) -> str:
    """Consulta que o ATLAS executa para a funcionalidade."""
    if custom_sql and custom_sql.strip():
        if VIEW_MARKER_RE.search(custom_sql) and not view_name:
            raise ProtheusError("a consulta usa {{ view }}, mas o nome da view não foi informado")
        sql = VIEW_MARKER_RE.sub(lambda _m: view_name, custom_sql).strip()
        return sql[:-1].rstrip() if sql.endswith(";") else sql
    if not view_name:
        raise ProtheusError("informe o nome da view")
    return f"SELECT * FROM {view_name}"


# --- conexão ---------------------------------------------------------------------------


def _server_and_port(server: str) -> tuple[str, str | None]:
    """"HOST\\INSTANCIA,1433" -> ("HOST\\INSTANCIA", "1433"); "HOST:1433" também é aceito."""
    server = server.strip()
    if "," in server:
        host, _, port = server.rpartition(",")
        return host.strip(), port.strip() or None
    if ":" in server and "\\" not in server:
        host, _, port = server.rpartition(":")
        return host.strip(), port.strip() or None
    return server, None


def connect(cred: ProtheusCredential | None = None):
    import pymssql  # importado aqui: só as telas/rotinas do Protheus precisam do driver

    cred = cred or get_credential()
    if not cred.is_configured():
        raise ProtheusError("informe e salve o servidor, o usuário e a senha do Protheus")
    host, port = _server_and_port(cred.server)
    kwargs = {
        "server": host,
        "user": cred.username,
        "password": decrypt_secret(cred.password_encrypted),
        "database": cred.database or "",
        "login_timeout": LOGIN_TIMEOUT,
        "timeout": QUERY_TIMEOUT,
        "appname": "ATLAS",
        "charset": "UTF-8",
    }
    if port:
        kwargs["port"] = port
    try:
        return pymssql.connect(**kwargs)
    except pymssql.Error as exc:
        raise ProtheusError(f"não foi possível conectar em {cred.server}: {_db_message(exc)}") from exc


def _db_message(exc: Exception) -> str:
    """Mensagem legível do pymssql (que vem como tupla com bytes)."""
    args = getattr(exc, "args", ())
    if args and isinstance(args[0], tuple) and len(args[0]) == 2:
        code, detail = args[0]
        detail = detail.decode("utf-8", "replace") if isinstance(detail, bytes) else str(detail)
        # O texto útil vem antes ou depois dos cabeçalhos "DB-Lib error message N, severity N:".
        parts = re.split(r"DB-Lib error message \d+(?:, severity \d+:)?|\n", detail)
        useful = [p.strip() for p in parts if p.strip() and not p.strip().startswith("Net-Lib")]
        return f"{useful[0] if useful else detail.strip()} (código {code})"
    text = str(exc)
    return text.splitlines()[0] if text else exc.__class__.__name__


def test_connection() -> str:
    """Conecta e devolve "SQL Server <versão>, banco <nome>"."""
    conn = connect()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT CAST(SERVERPROPERTY('ProductVersion') AS varchar(50)), DB_NAME()")
        version, database = cursor.fetchone()
        conn.rollback()
    except Exception as exc:
        raise ProtheusError(_db_message(exc)) from exc
    finally:
        conn.close()
    return f"SQL Server {version}, banco {database}"


# --- prévia ----------------------------------------------------------------------------


@dataclass
class Preview:
    query: str
    columns: list[str] = field(default_factory=list)
    rows: list[list[str | None]] = field(default_factory=list)
    has_more: bool = False
    elapsed_ms: int = 0


def _cell(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.strftime("%d/%m/%Y %H:%M:%S")
    if isinstance(value, date):
        return value.strftime("%d/%m/%Y")
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (bytes, bytearray)):
        return "0x" + bytes(value[:32]).hex() + ("…" if len(value) > 32 else "")
    text = str(value).rstrip()  # campos CHAR do Protheus vêm completados com espaços
    return text if len(text) <= MAX_CELL else text[:MAX_CELL] + "…"


def preview(view_name: str, custom_sql: str | None, limit: int = PREVIEW_ROWS) -> Preview:
    """As primeiras `limit` linhas que o ATLAS enxerga com essa view/consulta."""
    error = view_name_error(view_name) or sql_error(custom_sql or "")
    if error:
        raise ProtheusError(error)
    query = build_query(view_name, custom_sql)
    result = Preview(query=query)
    conn = connect()
    started = time.monotonic()
    try:
        cursor = conn.cursor()
        cursor.execute(query)
        result.columns = [col[0] or f"(coluna {i + 1})" for i, col in enumerate(cursor.description or [])]
        rows = cursor.fetchmany(limit + 1)
        result.has_more = len(rows) > limit
        result.rows = [[_cell(v) for v in row] for row in rows[:limit]]
    except ProtheusError:
        raise
    except Exception as exc:
        raise ProtheusError(f"erro na consulta: {_db_message(exc)}") from exc
    finally:
        result.elapsed_ms = int((time.monotonic() - started) * 1000)
        try:
            conn.rollback()  # somente leitura: nada do que a consulta fizer é gravado
        finally:
            conn.close()
    return result

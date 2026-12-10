"""Microsoft > Faturamento — rateio da fatura mensal da Lattine (revenda Microsoft) entre as
obras/filiais e a sede.

Mesmas regras validadas na planilha `Documentação/Faturamento Lattine/gerar_rateio_lattine.py`:

Snapshot (foto do ambiente num dia, escolhida para fechar a competência; a tarefa
"ATLAS - Snapshot Microsoft" tira um por dia, às 18:00 por padrão; nenhum é apagado por tempo)
- contas e licenças atribuídas: Graph GET /users (assignedLicenses) + /subscribedSkus;
- armazenamento de cada site: GET /reports/getSharePointSiteUsageDetail(period='D7'), com a URL
  e o nome de GET /sites/getAllSites (o relatório esconde as URLs quando o tenant oculta nomes);
- colaboradores: view do Protheus da funcionalidade "faturamento" (ou o CSV da view).
  Tudo é gravado no banco: o rateio de uma competência fechada não muda depois.

Licenças
1. Valor de cada grupo = soma das linhas do pedido (anual, mensal e adições proporcionais);
   valor unitário = valor ÷ licenças do grupo contratadas no tenant na data do snapshot (prepaidUnits;
   nunca menos que as atribuídas). Contratadas sem conta: sede. Cada grupo fecha no valor do pedido.
2. Licenças do mesmo grupo (E3 no Teams + Business Standard no Teams) dividem o valor entre todas
   as licenças contratadas de uma ou de outra.
3. Filial que paga = e-mail fixo (Configurações > Licenças M365); senão, código da filial no
   e-mail (setor.m446@, mob0447@); senão, a
   última filial do Protheus cujo EMAIL é o mail ou o UPN da conta: o registro
   com DEMISSA em branco (vários: admissão mais recente); só demitidos, o da DEMISSA mais recente.
   Não encontrado ou sem centro de custo: sede. M.001 e M.018 somam no total da sede.
   Aglomeração de custos da competência: a filial destino absorve o custo da filial origem.
4. Licenças contratadas sem conta (ou grupo do pedido sem nenhuma conta): sede.

Armazenamento (OFFICE 365 EXTRA FILE STORAGE)
5. Filial do site = site fixo (Configurações > Licenças M365 > Faturamento); senão, só sites de obra
   (código M.xxx e "obra" no nome ou na URL). Depois vale a aglomeração da competência.
   A sede não paga armazenamento: os sites dela e os das filiais que ela absorve saem da conta e o
   custo se dilui entre as obras. Preço por GB = custo ÷ GB dos sites que pagam; valor de cada site =
   GB × preço, arredondado; a diferença de centavos vai para o site com mais GB.
   Fechar grava as regras do armazenamento na competência (storage_rules): mudar os sites fixos
   depois não altera o que já fechou.

Total
6. Filial = licenças + licenças sobrando (sede) + armazenamento, arredondado; a diferença de
   centavos para o total do pedido sem o consumo Azure vai para a sede.
"""
import csv
import io
import json
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from atlas.extensions import db
from atlas.models import (
    LattineBilling,
    LattineBillingItem,
    LattineSkuMap,
    M365Snapshot,
    M365FixedAccount,
    M365FixedSite,
    M365SnapshotEmployee,
    M365SnapshotLicense,
    M365SnapshotSite,
    M365SnapshotSku,
    SharePointConfig,
)
from atlas.security import decrypt_secret
from atlas.sharepoint_client import SharePointClient, SharePointError

LOGO_PATH = str(Path(__file__).parent / "static" / "adminlte" / "img" / "milplan-logo.png")

SEDE = "M.002"
SEDE_GROUP = ("M.001", "M.018")  # somadas à sede no rateio

# Total pago por mês antes do ATLAS fechar os faturamentos (gráfico do PDF). Daqui em diante os
# valores saem dos faturamentos fechados no ATLAS.
HISTORICO = {
    "2026-01": 124525.79, "2026-02": 84936.89, "2026-03": 127752.01, "2026-04": 122088.62,
    "2026-05": 132611.10, "2026-06": 133228.44, "2026-07": 129069.07, "2026-08": 129916.57,
    "2026-09": 134423.40, "2026-10": 145844.16,
}

# Regras do rateio em texto: janela "Regras do faturamento" e aba Resumo da planilha. Mudou a regra
# no código, mude aqui também.
RULES = (
    ("Licenças", (
        "Valor de cada grupo de licenças = soma das linhas do pedido da Lattine (anual, mensal e adições "
        "proporcionais). O consumo do Azure fica fora do rateio.",
        "Valor unitário = valor do grupo ÷ licenças do grupo contratadas no tenant na data do snapshot "
        "(se houver mais atribuídas que contratadas, divide pelas atribuídas).",
        "E3 no Teams e Business Standard no Teams formam um grupo (dividem o valor entre todas as licenças "
        "contratadas de um ou de outro). Os grupos ficam no Mapa de licenças.",
        "Licenças contratadas que não estão atribuídas a nenhuma conta: sede (M.002). Assim cada grupo fecha "
        "exatamente no valor do pedido.",
    )),
    ("Quem paga cada conta (nesta ordem)", (
        "E-mails fixos de Configurações > Licenças M365: pagam sempre o centro de custo informado lá (ex.: "
        "contas sem colaborador ativo no Protheus).",
        "Senão, o código da filial no e-mail: contas de setor das obras (suprimentos.m446@ → M.446, "
        "comissionamento.m449@ → M.449) e contas mob (mob0447@ → M.447).",
        "Senão, a última filial da conta no Protheus (VIEW_BI_TI_SRA, EMAIL igual ao e-mail ou ao UPN): o "
        "registro sem data de demissão; mais de um, o de admissão mais recente.",
        "Só registros com demissão: a filial da demissão mais recente — a sede não paga contas de demitidos "
        "das obras.",
        "E-mail que não está no Protheus ou registro sem centro de custo: sede (M.002).",
        "M.001 e M.018 somam no total da sede (M.002).",
        "Aglomeração de custos (botão na competência): a filial destino absorve todo o custo da filial origem "
        "naquele mês. A conta continua mostrando a filial dela. Exceção: o armazenamento absorvido pela sede é "
        "diluído entre as demais obras.",
    )),
    ("Armazenamento (Office 365 Extra File Storage)", (
        "Sites fixos de Configurações > Licenças M365 > Faturamento: pagam pelo centro de custo informado lá, "
        "mesmo que não sejam sites de obra.",
        "Senão, só os sites de obra (código M.xxx e \"obra\" no nome ou no endereço) pagam.",
        "A sede não paga armazenamento: o custo dos sites dela e das filiais que ela absorve na aglomeração é "
        "diluído entre as demais obras, na proporção dos GB de cada uma.",
        "Preço por GB = custo do armazenamento ÷ GB dos sites que pagam; valor de cada site = GB × preço, "
        "arredondado. A diferença de centavos vai para o site com mais GB.",
    )),
    ("Snapshot e fechamento", (
        "O rateio usa um snapshot do ambiente (contas, licenças e sites do Microsoft 365 e a view de "
        "colaboradores do Protheus) — tirado à mão ou o diário das 18:00.",
        "Centavos de diferença no total: sede.",
        "Fechar trava o pedido e o snapshot do faturamento; reabrir libera para conferência.",
    )),
)
GIB = 1024 ** 3
PROTHEUS_FEATURE = "faturamento"
MAX_UPLOAD = 20 * 1024 * 1024

# De-para inicial (planilha validada em 10/2026). Editável na tela: Mapa de licenças.
DEFAULT_MAP = [
    ("EXCHANGE ONLINE (PLAN 1)", "EXCHANGESTANDARD", LattineSkuMap.TIPO_USUARIO, None),
    ("EXCHANGE ONLINE KIOSK", "EXCHANGEDESKLESS", LattineSkuMap.TIPO_USUARIO, None),
    ("MICROSOFT 365 BUSINESS STANDARD (NO TEAMS)", "MICROSOFT_365_BUSINESS_STANDARD_NO_TEAMS",
     LattineSkuMap.TIPO_USUARIO, "E3 + BUSINESS STANDARD"),
    ("MICROSOFT 365 F1", "M365_F1_COMM", LattineSkuMap.TIPO_USUARIO, None),
    ("OFFICE 365 E3 (NO TEAMS)", "Office_365_E3_(no_Teams)", LattineSkuMap.TIPO_USUARIO, "E3 + BUSINESS STANDARD"),
    ("OFFICE 365 EXTRA FILE STORAGE", "SHAREPOINTSTORAGE", LattineSkuMap.TIPO_ARMAZENAMENTO, None),
    ("ONEDRIVE FOR BUSINESS (PLAN 2)", "WACONEDRIVEENTERPRISE", LattineSkuMap.TIPO_USUARIO, None),
    ("PLANNER AND PROJECT PLAN 3", "PROJECTPROFESSIONAL", LattineSkuMap.TIPO_USUARIO, None),
    ("PROJECT PLAN 3", "PROJECTPROFESSIONAL", LattineSkuMap.TIPO_USUARIO, None),
    ("POWER APPS PREMIUM", "POWERAPPS_PER_USER", LattineSkuMap.TIPO_USUARIO, None),
    ("POWER APPS PER USER PLAN", "POWERAPPS_PER_USER", LattineSkuMap.TIPO_USUARIO, None),
    ("POWER BI PREMIUM PER USER", "PBI_PREMIUM_PER_USER", LattineSkuMap.TIPO_USUARIO, None),
    ("POWER BI PRO", "POWER_BI_PRO", LattineSkuMap.TIPO_USUARIO, None),
    ("AZURE PLAN - FABRIC", "", LattineSkuMap.TIPO_CONSUMO, None),
]

MESES = ("JANEIRO", "FEVEREIRO", "MARCO", "ABRIL", "MAIO", "JUNHO", "JULHO", "AGOSTO", "SETEMBRO", "OUTUBRO",
         "NOVEMBRO", "DEZEMBRO")


class FaturamentoError(Exception):
    pass


def _plain(text: str) -> str:
    """Maiúsculo e sem acentos (comparação de nomes do pedido)."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    return " ".join("".join(ch for ch in decomposed if not unicodedata.combining(ch)).upper().split())


def ensure_default_map() -> None:
    if LattineSkuMap.query.first() is not None:
        return
    for name, sku, tipo, grupo in DEFAULT_MAP:
        db.session.add(LattineSkuMap(order_name=name, sku=sku, tipo=tipo, grupo=grupo))
    db.session.commit()


def map_by_name() -> dict[str, LattineSkuMap]:
    ensure_default_map()
    return {_plain(m.order_name): m for m in LattineSkuMap.query.all()}


def filial_fmt(codigo: str | None) -> str:
    """Filial do Protheus (451, 0451) no formato do ATLAS (M.451)."""
    codigo = (codigo or "").strip()
    return f"M.{int(codigo):03d}" if codigo.isdigit() else ""


def competencia_label(competencia: str) -> str:
    year, month = competencia.split("-")
    return f"{MESES[int(month) - 1].capitalize().replace('Marco', 'Março')}/{year}"


# --- Graph ------------------------------------------------------------------------------------


class GraphClient(SharePointClient):
    """Leituras do Graph para o snapshot (permissões de aplicativo: Directory.Read.All ou
    User.Read.All + Organization.Read.All, Reports.Read.All e Sites.Read.All)."""

    PERMISSION_HINT = (
        "o aplicativo precisa das permissões de aplicativo User.Read.All (ou Directory.Read.All), "
        "Organization.Read.All, Reports.Read.All e Sites.Read.All, com consentimento do administrador"
    )

    def _all(self, url: str, max_pages: int = 200) -> list[dict]:
        items = []
        for _ in range(max_pages):
            body = self._get(url)
            items.extend(body.get("value", []))
            url = body.get("@odata.nextLink")
            if not url:
                break
        return items

    def _get_text(self, url: str) -> str:
        import requests

        try:
            # O relatório responde com redirecionamento para o CSV (o requests não reenvia o token
            # para o outro domínio, e o link de download já vem autorizado).
            response = requests.get(url if url.startswith("http") else "https://graph.microsoft.com/v1.0" + url,
                                    headers={"Authorization": f"Bearer {self._get_token()}"}, timeout=self.timeout * 4)
        except requests.RequestException as exc:
            raise SharePointError(f"Falha de conexão com o Microsoft Graph: {exc}") from exc
        if response.status_code >= 400:
            message = f"HTTP {response.status_code}"
            try:
                message = (response.json().get("error") or {}).get("message") or message
            except ValueError:
                pass
            if response.status_code in (401, 403):
                message += f" ({self.PERMISSION_HINT})"
            raise SharePointError(f"Microsoft Graph: {message}")
        return response.content.decode("utf-8-sig")

    def skus(self) -> list[dict]:
        return self._all("/subscribedSkus")

    def users(self) -> list[dict]:
        return self._all("/users?$select=id,displayName,mail,userPrincipalName,accountEnabled,userType,"
                         "assignedLicenses&$top=999")

    def storage_report(self) -> list[dict]:
        text = self._get_text("/reports/getSharePointSiteUsageDetail(period='D7')")
        return list(csv.DictReader(io.StringIO(text)))

    def all_sites(self) -> list[dict]:
        return self._all("/sites/getAllSites?$select=id,webUrl,displayName&$top=999")


def _graph_client() -> GraphClient:
    from atlas import m365

    creds = m365.credentials(m365.get_config())
    if creds is None:
        raise FaturamentoError("Conexão com o Microsoft 365 não configurada (Configurações > Microsoft).")
    return GraphClient(*creds)


def _sites_from_sharepoint_app() -> list[dict] | None:
    """Lista de sites pelo aplicativo de Conexões > SharePoint (quando o do Microsoft 365 não tem Sites.Read.All)."""
    sp = db.session.get(SharePointConfig, 1)
    if sp is None or not sp.is_configured():
        return None
    client = GraphClient(sp.tenant_id, sp.client_id, decrypt_secret(sp.client_secret_encrypted))
    return client.all_sites()


# --- snapshot ---------------------------------------------------------------------------------


def _bool(value) -> bool | None:
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    return True if text == "true" else False if text == "false" else None


def _date(value) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text or set(text) <= {"0", " ", "/", "-"}:
        return None
    for fmt in ("%d/%m/%Y", "%Y%m%d", "%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%d/%m/%Y %H:%M:%S", "%d/%m/%y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _text(value, size: int | None = None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return (text[:size] if size else text) or None


def _employees_from_rows(rows: list[dict]) -> list[dict]:
    """Registros da view de colaboradores (colunas por nome, sem diferenciar maiúsculas)."""
    result = []
    for raw in rows:
        row = {str(k or "").strip().upper(): v for k, v in raw.items()}
        if "EMAIL" not in row:
            raise FaturamentoError("A view de colaboradores não tem a coluna EMAIL.")
        result.append({
            "filial": _text(row.get("FILIAL"), 10),
            "matricula": _text(row.get("MAT"), 20),
            "nome": _text(row.get("NOME"), 120),
            "admissao": _date(row.get("ADMISSA")),
            "demissao": _date(row.get("DEMISSA")),
            "centro_custo": _text(row.get("CENTRO_CUSTO"), 30),
            "situacao": _text(row.get("SITUACAO"), 30),
            "email": (_text(row.get("EMAIL"), 255) or "").lower() or None,
            "setor": _text(row.get("SETOR"), 120),  # opcional (Softwares > Contratados)
        })
    return result


def read_protheus_csv(data: bytes) -> list[dict]:
    """CSV da view de colaboradores (separador ';' ou ',')."""
    text = _decode(data)
    sample = text[:4096]
    delimiter = ";" if sample.count(";") >= sample.count(",") else ","
    return _employees_from_rows(list(csv.DictReader(io.StringIO(text), delimiter=delimiter)))


def read_protheus_view() -> list[dict]:
    from atlas import protheus  # pymssql só é carregado quando o Protheus é usado

    view = protheus.get_views().get(PROTHEUS_FEATURE)
    if view is None or not (view.view_name or view.custom_sql):
        raise FaturamentoError("Informe a view de colaboradores em Configurações > Conexões > Protheus "
                               "(funcionalidade \"Faturamento Microsoft\") ou importe o CSV da view.")
    try:
        query = protheus.build_query(view.view_name or "", view.custom_sql)
        conn = protheus.connect()
    except protheus.ProtheusError as exc:
        raise FaturamentoError(f"Protheus: {exc}") from exc
    try:
        cursor = conn.cursor()
        cursor.execute(query)
        columns = [col[0] or "" for col in cursor.description or []]
        rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
    except Exception as exc:
        raise FaturamentoError(f"Protheus: erro na consulta: {protheus._db_message(exc)}") from exc
    finally:
        try:
            conn.rollback()
        finally:
            conn.close()
    return _employees_from_rows(rows)


def protheus_view_ready() -> bool:
    from atlas import protheus

    view = protheus.get_views().get(PROTHEUS_FEATURE)
    return bool(view and (view.view_name or view.custom_sql) and protheus.get_credential().is_configured())


def _site_rows(report: list[dict], sites_by_collection: dict[str, dict]) -> list[dict]:
    rows = []
    for line in report:
        site = sites_by_collection.get((line.get("Site Id") or "").strip())
        url = (line.get("Site URL") or "").strip()
        if site and not url.lower().startswith("http"):
            url = site.get("webUrl") or url
        rows.append({
            "site_id": _text(line.get("Site Id"), 64),
            "url": _text(url, 500),
            "name": _text((site or {}).get("displayName"), 255),
            "storage_bytes": int(line.get("Storage Used (Byte)") or 0),
            "is_deleted": _bool(line.get("Is Deleted")) or False,
            "template": _text(line.get("Root Web Template"), 60),
        })
    return rows


def _save_snapshot(username: str, source: str, collected_on: date | None, storage_date: date | None,
                   skus: list[dict], licenses: list[dict], sites: list[dict], employees: list[dict],
                   protheus_source: str | None, note: str | None) -> M365Snapshot:
    """Grava o snapshot já lido. Banco ocupado: grava de novo, até 5 tentativas (atlas/db_retry.py),
    sem ler a Microsoft e o Protheus outra vez."""
    from atlas.db_retry import with_lock_retry

    return with_lock_retry(lambda: _save_snapshot_once(username, source, collected_on, storage_date, skus, licenses,
                                                       sites, employees, protheus_source, note),
                           "Gravação do snapshot do Faturamento Microsoft")


def _save_snapshot_once(username, source, collected_on, storage_date, skus, licenses, sites, employees,
                        protheus_source, note) -> M365Snapshot:
    snap = M365Snapshot(
        taken_by=username, source=source, collected_on=collected_on, storage_report_date=storage_date,
        protheus_source=protheus_source, note=(note or "").strip()[:255] or None,
        accounts_count=len({lic["user_id"] for lic in licenses}), assignments_count=len(licenses),
        sites_count=len(sites), employees_count=len(employees),
    )
    db.session.add(snap)
    db.session.flush()
    db.session.bulk_insert_mappings(M365SnapshotSku, [{**s, "snapshot_id": snap.id} for s in skus])
    db.session.bulk_insert_mappings(M365SnapshotLicense, [{**lic, "snapshot_id": snap.id} for lic in licenses])
    db.session.bulk_insert_mappings(M365SnapshotSite, [{**s, "snapshot_id": snap.id} for s in sites])
    db.session.bulk_insert_mappings(M365SnapshotEmployee, [{**e, "snapshot_id": snap.id} for e in employees])
    db.session.commit()
    return snap


def capture_snapshot(username: str, protheus_csv: tuple[str, bytes] | None = None, note: str | None = None,
                     source: str = M365Snapshot.SOURCE_GRAPH) -> M365Snapshot:
    """Snapshot agora: Graph (contas, licenças, armazenamento) + Protheus (view ou CSV enviado)."""
    employees = read_protheus_csv(protheus_csv[1]) if protheus_csv else read_protheus_view()
    client = _graph_client()
    try:
        sku_items = client.skus()
        users = client.users()
        report = client.storage_report()
    except SharePointError as exc:
        raise FaturamentoError(str(exc)) from exc
    try:
        site_list = client.all_sites()
    except SharePointError:
        try:
            site_list = _sites_from_sharepoint_app()
        except SharePointError:
            site_list = None
    sites_by_collection = {}
    for site in site_list or []:
        parts = str(site.get("id", "")).split(",")
        if len(parts) >= 2:
            sites_by_collection.setdefault(parts[1], site)
    sites = _site_rows(report, sites_by_collection)
    hidden = [s for s in sites if not (s["url"] or "").lower().startswith("http")]
    if hidden and not sites_by_collection:
        raise FaturamentoError(
            f"{len(hidden)} de {len(sites)} sites sem URL: o relatório do Graph oculta os nomes e a lista de sites "
            "(getAllSites) não foi lida. Dê a permissão Sites.Read.All ao aplicativo do Microsoft 365 ou ao de "
            "Conexões > SharePoint."
        )
    for s in hidden:
        # Sites que o getAllSites não devolve (excluídos e de sistema: Tenant Admin, My Site Host,
        # Video Portal...): ficam sem URL e nunca são de obra — não entram no rateio.
        s["url"] = None
        s["name"] = "(sem URL" + (f" — {s['template']}" if s["template"] else "") + (", excluído" if s["is_deleted"] else "") + ")"

    sku_names = {str(s.get("skuId")).lower(): s.get("skuPartNumber") for s in sku_items}
    skus = [{"sku": s.get("skuPartNumber") or str(s.get("skuId")),
             "total": int((s.get("prepaidUnits") or {}).get("enabled") or 0),
             "consumed": int(s.get("consumedUnits") or 0)} for s in sku_items]
    licenses = []
    for user in users:
        for assigned in user.get("assignedLicenses") or []:
            sku_id = str(assigned.get("skuId") or "").lower()
            licenses.append({
                "user_id": user.get("id"), "display_name": _text(user.get("displayName"), 255),
                "mail": _text(user.get("mail"), 255), "upn": _text(user.get("userPrincipalName"), 255),
                "enabled": user.get("accountEnabled"), "user_type": _text(user.get("userType"), 20),
                "sku": sku_names.get(sku_id) or sku_id,
            })
    report_date = _date((report[0] if report else {}).get("Report Refresh Date"))
    from atlas.timezone import now_brasilia

    return _save_snapshot(username, source, now_brasilia().date(), report_date, skus, licenses,
                          sites, employees, protheus_csv[0] if protheus_csv else "view", note)


def daily_snapshot(performed_by: str) -> str:
    """Tarefa "ATLAS - Snapshot Microsoft": snapshot do dia (Graph + view do Protheus); nenhum é
    apagado por tempo. Levanta FaturamentoError se o snapshot falhar."""
    from atlas import licencas_m365

    snap = capture_snapshot(performed_by, source=M365Snapshot.SOURCE_SCHEDULED)
    # Softwares > Contratados espelha os SKUs mapeados (Copilot, Project) sobre este snapshot.
    contratados = licencas_m365.after_snapshot(snap)
    return (f"{snap.label}: {snap.accounts_count} conta(s), {snap.assignments_count} licença(s), "
            f"{snap.sites_count} site(s), {snap.employees_count} registro(s) do Protheus. {contratados}")


def _decode(data: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise FaturamentoError("Arquivo com codificação desconhecida (salve em UTF-8).")


def _csv_rows(data: bytes, required: set[str], what: str) -> list[dict]:
    rows = list(csv.DictReader(io.StringIO(_decode(data))))
    missing = required - set((rows[0] if rows else {}).keys())
    if not rows or missing:
        raise FaturamentoError(f"{what}: arquivo vazio ou sem as colunas {', '.join(sorted(missing or required))}.")
    return rows


def import_snapshot(username: str, licencas: tuple[str, bytes], skus_file: tuple[str, bytes] | None,
                    armazenamento: tuple[str, bytes], protheus_csv: tuple[str, bytes] | None,
                    note: str | None = None) -> M365Snapshot:
    """Snapshot a partir dos arquivos das coletas (Coletar-LicencasM365.ps1 e
    Coletar-ArmazenamentoSharePoint.ps1) e do CSV da view do Protheus (ou da própria view)."""
    lic_rows = _csv_rows(licencas[1], {"user_id", "mail", "upn", "sku"}, "Licenças")
    licenses = [{
        "user_id": r["user_id"].strip(), "display_name": _text(r.get("nome"), 255), "mail": _text(r.get("mail"), 255),
        "upn": _text(r.get("upn"), 255), "enabled": _bool(r.get("conta_ativa")), "user_type": _text(r.get("tipo"), 20),
        "sku": (r.get("sku") or r.get("sku_id") or "").strip(),
    } for r in lic_rows]
    skus = []
    if skus_file:
        skus = [{"sku": r["sku"].strip(), "total": int(r.get("compradas") or 0), "consumed": int(r.get("atribuidas") or 0)}
                for r in _csv_rows(skus_file[1], {"sku", "compradas", "atribuidas"}, "Quantidades das licenças")]
    site_rows = _csv_rows(armazenamento[1], {"site_url", "storage_used_bytes"}, "Armazenamento")
    sites = [{
        "site_id": _text(r.get("site_id"), 64), "url": _text(r.get("site_url"), 500), "name": _text(r.get("nome_site"), 255),
        "storage_bytes": int(r.get("storage_used_bytes") or 0), "is_deleted": _bool(r.get("is_deleted")) or False,
        "template": _text(r.get("root_web_template"), 60),
    } for r in site_rows]
    employees = read_protheus_csv(protheus_csv[1]) if protheus_csv else read_protheus_view()
    collected = _date(lic_rows[0].get("data_coleta"))
    storage_date = _date(site_rows[0].get("report_refresh_date"))
    return _save_snapshot(username, M365Snapshot.SOURCE_FILES, collected, storage_date, skus, licenses, sites,
                          employees, protheus_csv[0] if protheus_csv else "view", note)


def delete_snapshot(snap: M365Snapshot) -> None:
    if LattineBilling.query.filter_by(snapshot_id=snap.id).first():
        raise FaturamentoError("Snapshot em uso por um faturamento: troque o snapshot do faturamento antes de excluir.")
    for model in (M365SnapshotSku, M365SnapshotLicense, M365SnapshotSite, M365SnapshotEmployee):
        model.query.filter_by(snapshot_id=snap.id).delete()
    db.session.delete(snap)
    db.session.commit()


# --- pedido da Lattine ------------------------------------------------------------------------


@dataclass
class OrderRow:
    linha: int
    secao: str
    nome: str
    contrato: str | None
    quantidade: float | None
    preco: float | None
    valor: float


def read_order(filename: str, data: bytes) -> tuple[list[OrderRow], str | None]:
    """Linhas do pedido da Lattine ('PEDIDOS MILPLAN - <MÊS>_<AA>.xlsx') e a competência (AAAA-MM).

    A aba tem blocos com o cabeçalho 'Nome da assinatura'; cada bloco termina numa linha de total
    cujo rótulo (coluna B) diz a seção: 'ANUAL /MENSAL - PARC x/12', 'MENSAL', 'ADIÇÕES NO PERIODO',
    'TOTAL CONSUMO'. O valor de cada linha é a coluna E (sem valor salvo: Qtde × Preço).
    """
    from openpyxl import load_workbook

    if not filename.lower().endswith(".xlsx"):
        raise FaturamentoError("Envie a planilha do pedido da Lattine em .xlsx.")
    try:
        wb = load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    except Exception as exc:
        raise FaturamentoError(f"Não foi possível abrir a planilha: {exc}") from exc
    ws = wb.worksheets[0]
    rows, block = [], []
    for number, values in enumerate(ws.iter_rows(min_row=1, max_col=5, values_only=True), start=1):
        a, b, c, d, e = (list(values) + [None] * 5)[:5]
        if isinstance(a, str) and a.strip().lower() == "nome da assinatura":
            block = []
        elif a not in (None, ""):
            qty = c if isinstance(c, (int, float)) else None
            price = d if isinstance(d, (int, float)) else None
            value = e if isinstance(e, (int, float)) else (qty or 0) * (price or 0)
            block.append(OrderRow(number, "", str(a).strip(), _text(b, 60), qty, price, round(float(value), 2)))
        elif isinstance(b, str) and block:
            label = _plain(b)
            secao = ("ANUAL" if "ANUAL" in label else "ADICOES" if "ADI" in label
                     else "CONSUMO" if "CONSUMO" in label else "MENSAL")
            for row in block:
                row.secao = secao
            rows += block
            block = []
    title = _plain(f"{ws.title} {filename}")
    wb.close()
    month = next((i for i, m in enumerate(MESES, start=1) if m in title), None)
    year = re.search(r"_(\d{4}|\d{2})\b", filename)
    competencia = f"{int(year.group(1)) % 100 + 2000}-{month:02d}" if month and year else None
    return rows, competencia


def import_order(filename: str, data: bytes, username: str, competencia: str | None = None) -> tuple[LattineBilling, list[str]]:
    """Grava o pedido como faturamento da competência (substitui o pedido de um faturamento em
    conferência). Devolve o faturamento e os avisos da leitura."""
    if len(data) > MAX_UPLOAD:
        raise FaturamentoError("Arquivo maior que 20 MB.")
    rows, found = read_order(filename, data)
    competencia = competencia or found
    if not rows:
        raise FaturamentoError("Nenhuma linha de licença encontrada (a planilha tem os blocos \"Nome da assinatura\"?).")
    if not competencia or not re.match(r"^\d{4}-(0[1-9]|1[0-2])$", competencia):
        raise FaturamentoError("Não foi possível descobrir o mês do pedido pelo nome do arquivo: informe a competência.")
    billing = LattineBilling.query.filter_by(competencia=competencia).first()
    if billing and billing.is_closed:
        raise FaturamentoError(f"O faturamento de {competencia_label(competencia)} está fechado: reabra antes de reimportar.")
    if billing is None:
        billing = LattineBilling(competencia=competencia)
        db.session.add(billing)
        latest = M365Snapshot.query.order_by(M365Snapshot.taken_at.desc()).first()
        billing.snapshot_id = latest.id if latest else None
    billing.items = [LattineBillingItem(linha=r.linha, secao=r.secao, nome=r.nome, contrato=r.contrato,
                                        quantidade=r.quantidade, preco=r.preco, valor=r.valor) for r in rows]
    billing.file_name = filename[:255]
    billing.imported_at = billing.updated_at = datetime.utcnow()
    billing.imported_by = billing.updated_by = username
    db.session.commit()

    mapping = map_by_name()
    warnings = [f"Linha {r.linha}: \"{r.nome}\" não está no mapa de licenças." for r in rows if _plain(r.nome) not in mapping]
    if not any(r.secao == "ANUAL" for r in rows):
        warnings.append("Nenhum bloco ANUAL encontrado no pedido.")
    return billing, warnings


# --- cálculo ----------------------------------------------------------------------------------


def obra_code(name: str | None, url: str | None) -> str:
    path = re.sub(r"^https?://[^/]+", "", url or "")
    m = re.search(r"M\.?\s?(\d{3})\b", f"{name or ''} {path}", re.I)
    return f"M.{m.group(1)}" if m else ""


def is_obra(name: str | None, url: str | None) -> bool:
    path = re.sub(r"^https?://[^/]+", "", url or "")
    return bool(obra_code(name, url)) and bool(re.search(r"obra", f"{name or ''} {path}", re.I))


def branch_from_email(keys: set[str]) -> tuple[str, str] | None:
    """(filial, regra) pelo código no endereço: "suprimentos.m446@..." -> M.446 (contas de setor
    das obras) e "mob0447@..." -> M.447 (contas mob). None se nenhum e-mail tem código."""
    for key in sorted(keys):
        local = key.split("@")[0]
        if m := re.fullmatch(r"mob(\d{3,4})", local):
            return filial_fmt(m.group(1)), f"Conta mob ({local})"
        if m := re.search(r"[._-]m(\d{3})$", local):
            return filial_fmt(m.group(1)), f"Código da obra no e-mail ({local})"
    return None


def fixed_accounts() -> dict[str, str]:
    """E-mail (minúsculo) -> centro de custo fixo (Configurações > Licenças M365)."""
    return {f.email: f.cost_center for f in M365FixedAccount.query.all()}


def site_key(text: str | None) -> str:
    """Chave de comparação do site: endereço sem protocolo nem barra final, ou nome sem acentos; maiúsculo."""
    return _plain(re.sub(r"^https?://", "", (text or "").strip(), flags=re.I).rstrip("/"))


def fixed_sites() -> dict[str, str]:
    """Nome ou endereço do site (site_key) -> centro de custo fixo (Configurações > Licenças M365)."""
    return {f.site_key: f.cost_center for f in M365FixedSite.query.all()}


def storage_rules(billing: LattineBilling) -> dict:
    """Regras do armazenamento da competência: as de agora, ou as gravadas ao fechar."""
    if not billing.is_closed:
        return {"diluir_sede": True, "sites": fixed_sites()}
    if billing.storage_rules_json:
        return json.loads(billing.storage_rules_json)
    return {"diluir_sede": False, "sites": {}}


def site_name(site: M365SnapshotSite) -> str:
    path = re.sub(r"^https?://[^/]+", "", site.url or "") or "/"
    return site.name or path.rstrip("/").rsplit("/", 1)[-1] or "(raiz)"


def resolve_branch(keys: set[str], by_email: dict[str, list],
                   fixed: dict[str, str] | None = None) -> tuple[M365SnapshotEmployee | None, str, str]:
    """(registro escolhido, filial que paga, regra) para os e-mails de uma conta. Nesta ordem:
    e-mail fixo das Configurações; código da filial no endereço (conta de setor de obra ou mob);
    a última filial da conta no Protheus."""
    chosen, filial, rule = _protheus_branch(keys, by_email)
    for key in sorted(keys):
        if fixed and key in fixed:
            return chosen, fixed[key], f"E-mail fixo nas Configurações ({key})"
    coded = branch_from_email(keys)
    if coded:
        return chosen, coded[0], coded[1]
    return chosen, filial, rule


def _protheus_branch(keys: set[str], by_email: dict[str, list]) -> tuple[M365SnapshotEmployee | None, str, str]:
    """Filial pelo Protheus: a do registro sem demissão (vários: admissão mais recente); só
    demitidos, a da demissão mais recente — a sede não fica com contas de demitidos das obras."""
    found = list({id(e): e for k in keys for e in by_email.get(k, [])}.values())
    if not found:
        return None, SEDE, "Não encontrado no Protheus"
    active = sorted((e for e in found if not e.demissao), key=lambda e: e.admissao or date.min, reverse=True)
    if active:
        chosen = active[0]
        rule = ("Encontrado" if len(found) == 1 else
                f"Duplicado ({len(found)} registros): sem demissão" + (", admissão mais recente" if len(active) > 1 else ""))
    else:
        chosen = max(found, key=lambda e: (e.demissao, e.admissao or date.min))
        rule = f"Demitido ({chosen.demissao:%d/%m/%Y}): última filial"
    if not chosen.centro_custo:
        return chosen, SEDE, "Sem centro de custo no Protheus"
    return chosen, filial_fmt(chosen.filial) or SEDE, rule


@dataclass
class Group:
    key: str
    skus: list[str]
    valor: float = 0.0
    qtde_pedido: float = 0.0
    atribuidas: int = 0
    compradas: int | None = None

    @property
    def divisor(self) -> int:
        """Licenças contratadas no snapshot (nunca menos que as atribuídas, para não passar do pedido)."""
        return max(self.compradas or 0, self.atribuidas)

    @property
    def unitario(self) -> float:
        return self.valor / self.divisor if self.divisor else 0.0

    @property
    def nao_atribuidas(self) -> int:
        return self.divisor - self.atribuidas

    @property
    def sobrando(self) -> float:
        """Valor das licenças contratadas sem conta (vai para a sede)."""
        if not self.atribuidas:
            return self.valor
        rest = self.valor - self.unitario * self.atribuidas
        return rest if abs(rest) >= 0.005 else 0.0


@dataclass
class Branch:
    filial: str
    contas: set = field(default_factory=set)
    licencas: float = 0.0
    por_grupo: dict = field(default_factory=lambda: defaultdict(float))
    sobrando: float = 0.0
    absorvidas: set = field(default_factory=set)  # filiais aglomeradas nesta
    sites: int = 0
    gb: float = 0.0
    armazenamento_calc: float = 0.0
    armazenamento_ajuste: float = 0.0
    ajuste: float = 0.0

    @property
    def armazenamento(self) -> float:
        return round(self.armazenamento_calc + self.armazenamento_ajuste, 2)

    @property
    def calculado(self) -> float:
        return round(self.licencas + self.sobrando + self.armazenamento, 2)

    @property
    def total(self) -> float:
        return round(self.calculado + self.ajuste, 2)

    @property
    def licencas_total(self) -> float:
        """Licenças da filial com as sem conta e os centavos da sede: licenças + armazenamento = total."""
        return round(self.total - self.armazenamento, 2)


@dataclass
class Result:
    billing: LattineBilling
    snapshot: M365Snapshot | None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    total_pedido: float = 0.0
    consumo: float = 0.0
    custo_armazenamento: float = 0.0
    gb_total: float = 0.0
    gb_obras: float = 0.0
    items: list[dict] = field(default_factory=list)
    groups: list[Group] = field(default_factory=list)
    accounts: list[dict] = field(default_factory=list)
    sites: list[dict] = field(default_factory=list)
    branches: list[Branch] = field(default_factory=list)
    rules: dict = field(default_factory=dict)

    @property
    def total_sem_consumo(self) -> float:
        return round(self.total_pedido - self.consumo, 2)

    @property
    def preco_gb(self) -> float:
        return self.custo_armazenamento / self.gb_obras if self.gb_obras else 0.0

    @property
    def total_rateado(self) -> float:
        return round(sum(b.total for b in self.branches), 2)

    @property
    def licencas_total(self) -> float:
        return round(sum(g.valor for g in self.groups), 2)

    @property
    def nf_diferenca(self) -> float | None:
        if self.billing.nf_valor is None:
            return None
        return round(float(self.billing.nf_valor) - self.total_sem_consumo, 2)

    @property
    def ok(self) -> bool:
        return not self.errors


def calculate(billing: LattineBilling) -> Result:
    snap = billing.snapshot
    result = Result(billing=billing, snapshot=snap)
    mapping = map_by_name()
    groups: dict[str, Group] = {}
    sku_group: dict[str, str] = {}
    for m in mapping.values():
        if m.tipo == LattineSkuMap.TIPO_USUARIO and m.sku:
            sku_group[m.sku.lower()] = m.group_key
            groups.setdefault(m.group_key, Group(m.group_key, []))
            if m.sku not in groups[m.group_key].skus:
                groups[m.group_key].skus.append(m.sku)

    # Pedido
    for item in billing.items:
        valor = float(item.valor or 0)
        result.total_pedido += valor
        m = mapping.get(_plain(item.nome))
        row = {"item": item, "map": m, "grupo": m.group_key if m and m.tipo == LattineSkuMap.TIPO_USUARIO else ""}
        result.items.append(row)
        if m is None:
            result.errors.append(f"Linha {item.linha} do pedido: \"{item.nome}\" sem licença no mapa "
                                 f"(R$ {valor:,.2f}). Cadastre no Mapa de licenças.")
        elif m.tipo == LattineSkuMap.TIPO_CONSUMO:
            result.consumo += valor
        elif m.tipo == LattineSkuMap.TIPO_ARMAZENAMENTO:
            result.custo_armazenamento += valor
        else:
            group = groups[m.group_key]
            group.valor += valor
            if item.secao in ("ANUAL", "MENSAL"):
                group.qtde_pedido += float(item.quantidade or 0)
    result.total_pedido = round(result.total_pedido, 2)
    result.consumo = round(result.consumo, 2)
    result.custo_armazenamento = round(result.custo_armazenamento, 2)
    if not billing.items:
        result.errors.append("Importe a planilha do pedido da Lattine.")
    if snap is None:
        result.errors.append("Escolha o snapshot do ambiente Microsoft para o rateio.")
        result.groups = sorted((g for g in groups.values() if g.valor), key=lambda g: -g.valor)
        return result

    branches: dict[str, Branch] = {SEDE: Branch(SEDE)}

    merges = {m.origem: m.destino for m in billing.merges}

    def branch(code: str) -> Branch:
        # Aglomeração da competência; M.001 e M.018 entram no total da sede. A conta continua
        # mostrando a filial dela.
        paying = merges.get(code, code)
        paying = SEDE if paying in SEDE_GROUP else paying
        b = branches.setdefault(paying, Branch(paying))
        if code in merges:
            b.absorvidas.add(code)
        return b

    # Licenças por conta
    for s in M365SnapshotSku.query.filter_by(snapshot_id=snap.id).all():
        key = sku_group.get(s.sku.lower())
        if key:
            groups[key].compradas = (groups[key].compradas or 0) + s.total
    fixed = fixed_accounts()
    by_email: dict[str, list] = defaultdict(list)
    for e in M365SnapshotEmployee.query.filter_by(snapshot_id=snap.id).all():
        if e.email:
            by_email[e.email.lower()].append(e)
    if not by_email:
        result.errors.append("O snapshot não tem a view de colaboradores do Protheus.")
    licenses = M365SnapshotLicense.query.filter_by(snapshot_id=snap.id).order_by(M365SnapshotLicense.display_name).all()
    resolved = {}
    for lic in licenses:
        key = sku_group.get(lic.sku.lower(), lic.sku)
        groups.setdefault(key, Group(key, [lic.sku]))
        groups[key].atribuidas += 1
        if lic.user_id not in resolved:
            keys = {(lic.mail or "").strip().lower(), (lic.upn or "").strip().lower()} - {""}
            resolved[lic.user_id] = resolve_branch(keys, by_email, fixed)
    rules = defaultdict(int)
    for user_id, (_, _, rule) in resolved.items():
        rules[rule.split(" (")[0]] += 1
    result.rules = dict(sorted(rules.items(), key=lambda kv: -kv[1]))
    for lic in licenses:
        key = sku_group.get(lic.sku.lower(), lic.sku)
        employee, filial, rule = resolved[lic.user_id]
        valor = groups[key].unitario
        b = branch(filial)
        b.contas.add(lic.user_id)
        b.licencas += valor
        b.por_grupo[key] += valor
        result.accounts.append({
            "lic": lic, "grupo": key, "filial": filial, "regra": rule, "valor": valor,
            "matricula": employee.matricula if employee else "",
            "centro_custo": employee.centro_custo if employee else "",
            # Filial em que a conta está registrada na VIEW_BI_TI_SRA (registro escolhido acima).
            "filial_registro": (filial_fmt(employee.filial) or employee.filial or "") if employee else "",
        })
    result.groups = sorted((g for g in groups.values() if g.valor or g.atribuidas), key=lambda g: (-g.valor, g.key))
    for g in result.groups:
        if g.sobrando:
            branches[SEDE].sobrando += g.sobrando
            if g.atribuidas:
                result.warnings.append(f"{g.key}: {g.nao_atribuidas} licença(s) contratada(s) sem conta "
                                       f"(R$ {g.sobrando:,.2f}) — vai para a sede.")
            else:
                result.warnings.append(f"{g.key}: R$ {g.valor:,.2f} no pedido sem nenhuma conta com a licença — vai para a sede.")
    free = [g.key for g in result.groups if g.atribuidas and not g.valor]
    if free:
        result.warnings.append(f"Licenças atribuídas que não estão no pedido (cobradas R$ 0,00): {', '.join(free)}.")

    # Armazenamento
    sites = M365SnapshotSite.query.filter_by(snapshot_id=snap.id).all()
    storage = storage_rules(billing)
    found_sites = set()
    for s in sites:
        gb = round((s.storage_bytes or 0) / GIB, 2)
        name = site_name(s)
        obra = obra_code(name, s.url)
        match = next((k for k in (site_key(s.url), site_key(name)) if k in storage["sites"]), None)
        if match:
            found_sites.add(match)
            filial, regra = storage["sites"][match], "Site fixo nas Configurações"
        elif is_obra(name, s.url):
            filial, regra = obra, "Site de obra"
        else:
            filial, regra = "", "Não é site de obra: diluído entre as obras"
        paga = branch(filial).filial if filial else ""
        if paga and filial in merges:
            regra += f"; {filial} absorvida por {paga}"
        if paga == SEDE and storage["diluir_sede"]:
            paga = ""
            regra += ("" if filial in merges else " da sede") + ": diluído entre as obras"
        cobravel = bool(paga)
        result.sites.append({"site": s, "nome": name, "gb": gb, "obra": obra, "filial": filial, "paga": paga,
                             "regra": regra, "cobravel": cobravel, "valor_calc": 0.0, "ajuste": 0.0})
        result.gb_total += gb
        if cobravel:
            result.gb_obras += gb
    result.gb_total = round(result.gb_total, 2)
    result.gb_obras = round(result.gb_obras, 2)
    result.sites.sort(key=lambda r: -r["gb"])
    for key in sorted(set(storage["sites"]) - found_sites):
        result.warnings.append(f"Site fixo não encontrado no snapshot: {key} ({storage['sites'][key]}).")
    chargeable = [r for r in result.sites if r["cobravel"]]
    if result.custo_armazenamento and not chargeable:
        result.errors.append("Há custo de armazenamento no pedido, mas nenhum site no snapshot para pagar por ele "
                             "(a sede não paga armazenamento).")
    for r in chargeable:
        r["valor_calc"] = round(r["gb"] * result.preco_gb, 2)
    if chargeable:
        biggest = chargeable[0]
        biggest["ajuste"] = round(result.custo_armazenamento - sum(r["valor_calc"] for r in chargeable), 2)
        for r in chargeable:
            b = branches[r["paga"]]
            b.sites += 1
            b.gb += r["gb"]
            b.armazenamento_calc += r["valor_calc"]
            b.armazenamento_ajuste += r["ajuste"]

    merged = set().union(*(b.absorvidas for b in branches.values()))
    for origem in sorted(set(merges) - merged):
        result.warnings.append(f"Aglomeração: {origem} não tem custo nesta competência.")

    # Total por filial: centavos para a sede
    branches[SEDE].ajuste = round(result.total_sem_consumo - sum(b.calculado for b in branches.values()), 2)
    result.branches = sorted(branches.values(), key=lambda b: b.filial)
    if abs(result.total_rateado - result.total_sem_consumo) > 0.005:
        result.errors.append(f"O rateio (R$ {result.total_rateado:,.2f}) não fecha com o pedido sem consumo "
                             f"(R$ {result.total_sem_consumo:,.2f}).")
    if result.nf_diferenca:
        result.warnings.append(f"A NF difere do pedido sem consumo em R$ {result.nf_diferenca:,.2f}.")
    if snap.collected_on and snap.collected_on.strftime("%Y-%m") < billing.competencia:
        result.warnings.append("O snapshot é anterior ao mês da competência.")
    return result


# --- exportação -------------------------------------------------------------------------------


def export_xlsx(result: Result) -> bytes:
    """Planilha do rateio: total por filial, licenças por filial, armazenamento por obra e detalhes."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.properties import PageSetupProperties

    font, bold = Font(name="Arial", size=10), Font(name="Arial", size=10, bold=True)
    head_font = Font(name="Arial", size=10, bold=True, color="FFFFFF")
    head_fill, total_fill = PatternFill("solid", fgColor="1F4E78"), PatternFill("solid", fgColor="F2F2F2")
    thin = Side(style="thin", color="BFBFBF")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    money, money4, gb_fmt, int_fmt, pct = '"R$" #,##0.00', '"R$" #,##0.0000', "#,##0.00", "#,##0", "0.00%"

    wb = Workbook()
    billing, snap = result.billing, result.snapshot

    def sheet(title, headers, widths, rows, formats, total_cols=()):
        ws = wb.create_sheet(title)
        for c, (h, w) in enumerate(zip(headers, widths), start=1):
            cell = ws.cell(1, c, h)
            cell.font, cell.fill, cell.border = head_font, head_fill, border
            cell.alignment = Alignment(wrap_text=True, vertical="center")
            ws.column_dimensions[get_column_letter(c)].width = w
        for r, values in enumerate(rows, start=2):
            for c, v in enumerate(values, start=1):
                cell = ws.cell(r, c, v)
                cell.font, cell.border = font, border
                if formats[c - 1]:
                    cell.number_format = formats[c - 1]
        if total_cols and rows:
            last = len(rows) + 1
            ws.cell(last + 1, 1, "TOTAL").font = bold
            for c in range(1, len(headers) + 1):
                cell = ws.cell(last + 1, c)
                cell.fill, cell.border = total_fill, border
                if c in total_cols:
                    col = get_column_letter(c)
                    cell.value = f"=SUM({col}2:{col}{last})"
                    cell.font, cell.number_format = bold, formats[c - 1]
        ws.freeze_panes = "B2"
        return ws

    # Resumo
    ws = wb.active
    ws.title = "Resumo"
    ws.column_dimensions["A"].width, ws.column_dimensions["B"].width = 46, 40
    ws.cell(1, 1, f"Rateio da fatura Lattine — {competencia_label(billing.competencia)}").font = Font(name="Arial", size=14, bold=True)
    lines = [
        ("Competência", billing.competencia, None),
        ("Situação", billing.status_label, None),
        ("Pedido importado", billing.file_name or "", None),
        ("Snapshot", snap.label if snap else "", None),
        ("Snapshot — fonte", M365Snapshot.SOURCE_LABELS.get(snap.source, snap.source) if snap else "", None),
        ("Snapshot — armazenamento em", snap.storage_report_date if snap else None, "DD/MM/YYYY"),
        ("Total do pedido (R$)", result.total_pedido, money),
        ("Consumo Azure — fora da NF (R$)", result.consumo, money),
        ("Total do pedido sem consumo (R$)", result.total_sem_consumo, money),
        ("Nota fiscal", billing.nf_numero or "", None),
        ("Valor da NF (R$)", float(billing.nf_valor) if billing.nf_valor is not None else None, money),
        ("Diferença NF − pedido (R$)", result.nf_diferenca, money),
        ("Licenças (R$)", result.licencas_total, money),
        ("Armazenamento — custo (R$)", result.custo_armazenamento, money),
        ("GB ocupados — todos os sites", result.gb_total, gb_fmt),
        ("GB ocupados — sites que pagam", result.gb_obras, gb_fmt),
        ("Preço por GB (R$)", result.preco_gb, '"R$" #,##0.000000'),
        ("Total rateado (R$)", result.total_rateado, money),
    ]
    for r, (label, value, fmt) in enumerate(lines, start=3):
        ws.cell(r, 1, label).font = bold
        cell = ws.cell(r, 2, value)
        cell.font = font
        if fmt:
            cell.number_format = fmt
    r = len(lines) + 4
    ws.cell(r, 1, "Regras").font = bold
    for section_title, items in RULES:
        r += 1
        ws.cell(r, 1, section_title).font = bold
        for text in items:
            r += 1
            ws.cell(r, 1, "• " + text).font = font
    for text in result.errors + result.warnings:
        r += 1
        ws.cell(r, 1, text).font = Font(name="Arial", size=10, color="C00000")

    # Rateio total por filial (a mesma tabela da tela e do PDF), em uma página na impressão
    ws = sheet("Rateio total por filial",
               ["Filial", "Contas", "Licenças (R$)", "Armazenamento (R$)", "Total GB SharePoint", "Total (R$)"],
               [24, 10, 18, 18, 16, 18],
               [[b.filial, len(b.contas), b.licencas_total, b.armazenamento, round(b.gb, 2), b.total]
                for b in result.branches],
               [None, int_fmt, money, money, gb_fmt, money], total_cols=(2, 3, 4, 5, 6))
    for row in ws.iter_rows():
        for cell in row:
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    ws.page_setup.fitToWidth = ws.page_setup.fitToHeight = 1

    # Rateio de licenças por filial (colunas por grupo)
    keys = [g.key for g in result.groups if g.valor]
    sheet("Rateio licenças",
          ["Filial", "Contas"] + keys + ["Licenças sem conta (R$)", "Total licenças (R$)"],
          [12, 10] + [18] * len(keys) + [18, 18],
          [[b.filial, len(b.contas)] + [round(b.por_grupo.get(k, 0.0), 2) for k in keys]
           + [round(b.sobrando, 2), round(b.licencas + b.sobrando, 2)]
           for b in result.branches if b.contas or b.sobrando],
          [None, int_fmt] + [money] * len(keys) + [money, money], total_cols=tuple(range(2, len(keys) + 5)))

    sheet("Valor por licença",
          ["Licença (grupo)", "SKUs", "Qtde no pedido", "Valor no pedido (R$)", "Contratadas no snapshot",
           "Atribuídas no snapshot", "Valor unitário (R$)", "Sem conta — sede (R$)"],
          [30, 60, 14, 18, 16, 16, 16, 18],
          [[g.key, ", ".join(g.skus), g.qtde_pedido, round(g.valor, 2), g.divisor, g.atribuidas, g.unitario,
            round(g.sobrando, 2)] for g in result.groups],
          [None, None, int_fmt, money, int_fmt, int_fmt, money4, money], total_cols=(3, 4, 5, 6, 8))

    # Armazenamento por obra
    obras = [b for b in result.branches if b.sites]
    sheet("Rateio armazenamento",
          ["Obra", "Sites", "GB ocupados", "% dos GB que pagam", "Valor calculado (R$)", "Ajuste de centavos (R$)", "Valor (R$)"],
          [12, 8, 14, 14, 18, 16, 16],
          [[b.filial, b.sites, round(b.gb, 2), (b.gb / result.gb_obras) if result.gb_obras else 0,
            round(b.armazenamento_calc, 2), round(b.armazenamento_ajuste, 2), b.armazenamento] for b in obras],
          [None, int_fmt, gb_fmt, pct, money, money, money], total_cols=(2, 3, 4, 5, 6, 7))

    sheet("Sites",
          ["Site", "URL", "Obra", "Cobrado", "Filial que paga", "Regra", "GB", "Valor calculado (R$)", "Ajuste (R$)",
           "Valor (R$)"],
          [40, 60, 10, 9, 11, 52, 12, 16, 12, 14],
          [[s["nome"], s["site"].url, s["obra"], "Sim" if s["cobravel"] else "Não", s["paga"], s["regra"], s["gb"],
            s["valor_calc"], s["ajuste"], round(s["valor_calc"] + s["ajuste"], 2)] for s in result.sites],
          [None] * 6 + [gb_fmt, money, money, money], total_cols=(7, 8, 9, 10))

    sheet("Contas",
          ["Nome", "E-mail", "UPN", "Conta ativa", "Licença", "Grupo", "Matrícula", "Filial no Protheus",
           "Centro de custo", "Filial que paga", "Regra", "Valor (R$)"],
          [32, 36, 36, 10, 36, 26, 11, 11, 14, 11, 44, 18],
          [[a["lic"].display_name, a["lic"].mail, a["lic"].upn,
            "" if a["lic"].enabled is None else ("Sim" if a["lic"].enabled else "Não"), a["lic"].sku, a["grupo"],
            a["matricula"], a["filial_registro"], a["centro_custo"], a["filial"], a["regra"], a["valor"]]
           for a in result.accounts],
          [None] * 11 + [money4], total_cols=(12,))

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def payment_history(result: Result) -> dict[str, float]:
    """Total pago por mês no ano da competência, até ela: HISTORICO, senão o faturamento fechado no ATLAS."""
    competencia = result.billing.competencia
    year = competencia[:4]
    paid = {k: v for k, v in HISTORICO.items() if k[:4] == year}
    mapping = map_by_name()
    closed = LattineBilling.query.filter(LattineBilling.competencia.like(f"{year}-%"),
                                         LattineBilling.status == LattineBilling.STATUS_CLOSED).all()
    for b in closed:
        if b.competencia not in paid:
            paid[b.competencia] = round(sum(
                float(i.valor or 0) for i in b.items
                if getattr(mapping.get(_plain(i.nome)), "tipo", None) != LattineSkuMap.TIPO_CONSUMO), 2)
    paid.setdefault(competencia, result.total_sem_consumo)
    return {k: paid[k] for k in sorted(paid) if k <= competencia}


def _history_chart(history: dict[str, float], competencia: str, width: float):
    """Barras do ano (uma por mês): a competência do PDF em destaque, os outros meses em tom claro."""
    from reportlab.graphics.shapes import Drawing, Line, Rect, String
    from reportlab.lib.colors import HexColor

    height, base, top = 190, 18, 22
    ink, muted = HexColor("#333333"), HexColor("#6B6B6B")
    chart = Drawing(width, height)
    chart.add(String(0, height - 12, f"Histórico de pagamentos {competencia[:4]}", fontName="Helvetica-Bold",
                     fontSize=11, fillColor=ink))
    slot = width / 12
    peak = max(history.values(), default=0) or 1
    usable = height - base - top - 12
    for month in range(12):
        x = month * slot
        chart.add(String(x + slot / 2, 4, MESES[month][:3].capitalize(), fontName="Helvetica", fontSize=8,
                         fillColor=muted, textAnchor="middle"))
        key = f"{competencia[:4]}-{month + 1:02d}"
        if key not in history:
            continue
        bar = usable * history[key] / peak
        chart.add(Rect(x + 5, base, slot - 10, bar, strokeColor=None,
                       fillColor=HexColor("#1F4E78" if key == competencia else "#9DB8D2")))
        chart.add(String(x + slot / 2, base + bar + 4, money(history[key]).replace("R$ ", ""),
                         fontName="Helvetica-Bold" if key == competencia else "Helvetica", fontSize=7,
                         fillColor=ink, textAnchor="middle"))
    chart.add(Line(0, base, width, base, strokeColor=HexColor("#BFBFBF"), strokeWidth=0.75))
    return chart


def export_pdf(result: Result) -> bytes:
    """PDF do faturamento: logotipo, rateio total por filial e histórico de pagamentos do ano."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_RIGHT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import Image, KeepTogether, Paragraph, Spacer, Table, TableStyle

    from atlas.pdf import AtlasDocTemplate

    billing = result.billing
    month = int(billing.competencia[5:])
    competencia = f"{MESES[month - 1][:3].capitalize()}/{billing.competencia[:4]}"
    margin = 15 * mm
    width = A4[0] - 2 * margin - 12  # o Frame do reportlab tem 6 pt de padding de cada lado
    navy, line, light = colors.HexColor("#1F4E78"), colors.HexColor("#BFBFBF"), colors.HexColor("#F2F2F2")

    title = ParagraphStyle("title", fontName="Helvetica-Bold", fontSize=16, leading=20, alignment=TA_CENTER)
    side = ParagraphStyle("side", fontName="Helvetica-Bold", fontSize=9, leading=12, alignment=TA_RIGHT)
    status = "" if billing.is_closed else f"<br/><font color='#C00000'>{billing.status_label}</font>"
    logo = Image(LOGO_PATH, width=23 * mm, height=23 * mm * 96 / 123, mask="auto")
    header = Table([[logo, Paragraph("Rateio licenças Microsoft", title),
                     Paragraph(f"Competência: {competencia}{status}", side)]],
                   colWidths=[30 * mm, width - 75 * mm, 45 * mm])
    header.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("BOX", (0, 0), (-1, -1), 1, navy)]))

    def gb(value):
        return money(value).replace("R$ ", "") if value else "—"

    rows = [["Filial", "Contas", "Licenças", "Armazenamento", "Total GB SharePoint", "Total"]]
    rows += [[b.filial, len(b.contas), money(b.licencas_total), money(b.armazenamento) if b.sites else "—", gb(b.gb),
              money(b.total)] for b in result.branches]
    rows.append(["Total", sum(len(b.contas) for b in result.branches),
                 money(sum(b.licencas_total for b in result.branches)),
                 money(sum(b.armazenamento for b in result.branches)),
                 gb(sum(b.gb for b in result.branches)), money(result.total_rateado)])
    table = Table(rows, colWidths=[w * width for w in (0.20, 0.09, 0.17, 0.17, 0.21, 0.16)], repeatRows=1)
    table.setStyle(TableStyle([
        ("FONT", (0, 0), (-1, -1), "Helvetica", 8.5),
        ("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 8.5),
        ("FONT", (0, -1), (-1, -1), "Helvetica-Bold", 8.5),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("BACKGROUND", (0, 0), (-1, 0), navy),
        ("BACKGROUND", (0, -1), (-1, -1), light),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.5, line),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))

    buffer = io.BytesIO()
    doc = AtlasDocTemplate(buffer, pagesize=A4, leftMargin=margin, rightMargin=margin, topMargin=margin,
                            bottomMargin=margin, title=f"Rateio licenças Microsoft {competencia}", author="ATLAS")
    doc.build([header, Spacer(1, 6 * mm), table, Spacer(1, 8 * mm),
               KeepTogether(_history_chart(payment_history(result), billing.competencia, width))])
    return buffer.getvalue()


def money(value) -> str:
    """R$ no formato brasileiro (filtro da tela)."""
    if value is None:
        return "—"
    if isinstance(value, Decimal):
        value = float(value)
    text = f"{value:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"R$ {text}"

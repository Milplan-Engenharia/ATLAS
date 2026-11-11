"""Cópia única da VIEW_BI_TI_SOFT (Protheus, tabela ZZY) para o ATLAS, com padronização.

Depois desta cópia o ATLAS passa a ser a fonte das licenças (a view não é mais lida). Feita no
servidor de produção (o único que alcança o Protheus): tela Softwares > Contratados > "Copiar
da view do Protheus" (prévia + confirmação, só administradores) ou
`flask licencas-copiar-protheus [--aplicar]`.

`plan()` não grava nada: lê a view (ou, se o Protheus não responder, a cópia que a
sincronização antiga já deixou no banco), padroniza e devolve as licenças como ficarão no
ATLAS. `apply()` grava o plano numa transação.

Padronização:
- textos sem espaços sobrando e em maiúsculas (padrão do Protheus); NF sem zeros à esquerda;
- software: catálogo por sigla (ZZY_GRUPO); nome = descrição mais frequente da sigla; mesmo
  nome em siglas diferentes vira um software só (a sigla com mais licenças);
- fornecedor: grafias com a mesma `supplier_key` viram um fornecedor (nome mais frequente);
- cada linha da view é uma licença (linhas com o mesmo código são licenças distintas);
- código: "<SIGLA>-<NNNN>" a partir do ZZY_CODIGO ("AEC   0020" -> "AEC-0020"); a primeira
  linha de um código repetido fica com ele e as demais, assim como código vazio, fora do padrão
  ou de outra sigla, ganham o próximo número livre da sigla — todo código fica único;
- vencimento: com ZZY_DTFIM = não perpétua; sem data e não locada = perpétua; locada sem data
  = pendência de cadastro ("vencimento não informado").

O ATLAS guarda só o resultado padronizado (sem o código antigo nem um relatório de como os dados
estavam no Protheus).
"""
import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime

from atlas.extensions import db
from atlas.licencas import (
    PROTHEUS_FEATURE,
    _key,
    format_code,
    get_or_create_product,
    get_or_create_supplier,
    link_product,
    link_supplier,
    log,
    map_columns,
    most_common,
    normalize_sigla,
    record_from_row,
    set_key,
    split_code,
    supplier_key,
)
from atlas.models import (
    LicenseAssignment,
    LicenseConfig,
    LicenseLog,
    LicenseRenewal,
    SoftwareLicense,
    SourceSchedule,
)
from atlas.security import decrypt_secret


class MigrationError(Exception):
    pass


@dataclass
class PlannedLicense:
    codigo: str
    sigla: str
    record: dict
    line: int = 0
    legacy: str | None = None  # só para reaproveitar a linha da sincronização antiga (não é gravado)
    reuse_id: int | None = None

    @property
    def pendente(self) -> bool:
        return self.record.get("perpetua") is None


@dataclass
class MigrationPlan:
    source: str  # "view" | "cache"
    source_detail: str
    rows_read: int = 0
    licenses: list[PlannedLicense] = field(default_factory=list)
    products: dict[str, str] = field(default_factory=dict)  # sigla -> nome
    suppliers: dict[str, str] = field(default_factory=dict)  # supplier_key -> nome
    notes: list[str] = field(default_factory=list)

    @property
    def pending(self) -> int:
        return sum(1 for p in self.licenses if p.pendente)

    def summary(self) -> dict:
        return {
            "fonte": self.source_detail,
            "licencas": len(self.licenses),
            "softwares": len(self.products),
            "fornecedores": len(self.suppliers),
            "vencimento_a_definir": self.pending,
        }


# --- leitura ----------------------------------------------------------------------------


def read_view() -> tuple[list[str], list[tuple]]:
    from atlas import protheus

    view = protheus.get_views().get(PROTHEUS_FEATURE)
    if view is None or not (view.view_name or view.custom_sql):
        raise MigrationError("a view de \"Softwares contratados\" não está configurada em Conexões > Protheus")
    try:
        query = protheus.build_query(view.view_name or "", view.custom_sql)
        conn = protheus.connect()
    except protheus.ProtheusError as exc:
        raise MigrationError(str(exc)) from exc
    try:
        cursor = conn.cursor()
        cursor.execute(query)
        columns = [col[0] or "" for col in cursor.description or []]
        rows = cursor.fetchall()
    except Exception as exc:
        raise MigrationError(f"erro na consulta: {protheus._db_message(exc)}") from exc
    finally:
        try:
            conn.rollback()
        finally:
            conn.close()
    return columns, rows


def _rows_from_view() -> list[dict]:
    columns, rows = read_view()
    mapping = map_columns(columns)
    if "codigo" not in mapping.values() and "descricao" not in mapping.values():
        raise MigrationError("a view não tem as colunas ZZY_CODIGO/ZZY_DESCRI")
    return [{name: raw[index] for index, name in mapping.items()} for raw in rows]


def _rows_from_cache() -> list[dict]:
    """Cópia que a sincronização antiga (origem "protheus") deixou no banco."""
    rows = []
    for lic in SoftwareLicense.query.filter_by(origin=SoftwareLicense.ORIGIN_PROTHEUS).order_by(SoftwareLicense.id).all():
        try:
            key = decrypt_secret(lic.license_key_encrypted) if lic.license_key_encrypted else None
        except Exception:
            key = None
        rows.append({
            "grupo": lic.grupo, "codigo": lic.codigo, "descricao": lic.descricao, "license_key": key,
            "locado": None if lic.locado is None else ("S" if lic.locado else "N"), "nota_fiscal": lic.nota_fiscal,
            "fornecedor": lic.fornecedor, "data_nf": lic.data_nf, "data_fim": lic.data_fim,
            "filial_compra": lic.filial_compra, "status": lic.status, "ident": lic.ident,
            "centro_custo": lic.centro_custo, "matricula": lic.matricula, "colaborador": lic.colaborador,
        })
    return rows


# --- plano ------------------------------------------------------------------------------


def plan(prefer_cache: bool = False) -> MigrationPlan:
    """Lê e padroniza, sem gravar nada."""
    if prefer_cache:
        result = MigrationPlan("cache", "cópia já existente no ATLAS (sincronização antiga)")
        rows = _rows_from_cache()
    else:
        try:
            rows = _rows_from_view()
            result = MigrationPlan("view", "view do Protheus (leitura agora)")
        except MigrationError as exc:
            rows = _rows_from_cache()
            if not rows:
                raise
            result = MigrationPlan("cache", "cópia já existente no ATLAS (sincronização antiga)")
            result.notes.append(f"O Protheus não respondeu ({exc}); usada a última cópia sincronizada.")
    if not rows:
        raise MigrationError("a view não trouxe nenhuma linha")
    result.rows_read = len(rows)

    # 1. padroniza cada linha (valor inválido no Protheus fica em branco)
    parsed = []
    for index, row in enumerate(rows, start=1):
        record, _warnings = record_from_row(row, strict=False)
        legacy = str(row.get("codigo") or "").rstrip() or None
        if not any(record.get(k) for k in ("descricao", "grupo", "codigo", "license_key")):
            continue  # linha vazia
        parts = split_code(legacy)
        sigla = record["grupo"] or (parts[0] if parts else None) or normalize_sigla((record["descricao"] or "")[:10]) or "SW"
        parsed.append({"line": index, "record": record, "legacy": legacy, "parts": parts, "sigla": sigla})

    # 2. software: nome por sigla e unificação de siglas com o mesmo nome
    names_by_sigla = defaultdict(list)
    for p in parsed:
        names_by_sigla[p["sigla"]].append(p["record"]["descricao"])
    for sigla, names in names_by_sigla.items():
        result.products[sigla] = most_common(names) or sigla
    by_name = defaultdict(list)
    for sigla, nome in result.products.items():
        by_name[_key(nome)].append(sigla)
    sigla_alias = {}
    for siglas in by_name.values():
        if len(siglas) > 1:
            keep = max(siglas, key=lambda s: (len(names_by_sigla[s]), s))
            for s in siglas:
                if s != keep:
                    sigla_alias[s] = keep
                    del result.products[s]
    for p in parsed:
        p["sigla"] = sigla_alias.get(p["sigla"], p["sigla"])
        p["record"]["descricao"] = result.products[p["sigla"]]

    # 3. fornecedor: grafias do mesmo fornecedor viram uma só
    names_by_supplier = defaultdict(list)
    for p in parsed:
        if p["record"]["fornecedor"]:
            names_by_supplier[supplier_key(p["record"]["fornecedor"])].append(p["record"]["fornecedor"])
    for key, names in names_by_supplier.items():
        result.suppliers[key] = most_common(names)
    for p in parsed:
        if p["record"]["fornecedor"]:
            p["record"]["fornecedor"] = result.suppliers[supplier_key(p["record"]["fornecedor"])]

    # 4. códigos únicos — cada linha é uma licença. Primeiro quem pode manter o código (a primeira
    # linha de cada código no padrão da sigla); depois as demais recebem o próximo número livre.
    # Nessa ordem, um código novo nunca toma o número que outra linha já tinha.
    reserved = defaultdict(set)
    for (code,) in db.session.query(SoftwareLicense.codigo).filter(SoftwareLicense.origin == SoftwareLicense.ORIGIN_ATLAS):
        parts = split_code(code)
        if parts:
            reserved[parts[0]].add(parts[1])
    renumber = []
    for p in parsed:
        parts = p["parts"]
        if parts and parts[0] == p["sigla"] and parts[1] not in reserved[p["sigla"]]:
            reserved[p["sigla"]].add(parts[1])
            p["codigo"] = format_code(p["sigla"], parts[1])
        else:
            renumber.append(p)
    for p in renumber:
        number = max(reserved[p["sigla"]] | {0}) + 1
        reserved[p["sigla"]].add(number)
        p["codigo"] = format_code(p["sigla"], number)

    for p in parsed:
        _infer_perpetual(p["record"])
        result.licenses.append(PlannedLicense(codigo=p["codigo"], sigla=p["sigla"], record=p["record"], line=p["line"],
                                              legacy=p["legacy"]))

    _match_existing(result)
    result.licenses.sort(key=lambda p: (p.sigla, p.codigo))
    return result


def _infer_perpetual(rec: dict) -> None:
    if rec.get("data_fim"):
        rec["perpetua"] = False
    elif rec.get("perpetua") is None and rec.get("locado") is False:
        rec["perpetua"] = True  # não locada e sem vencimento


def _match_existing(result: MigrationPlan) -> None:
    """Reaproveita as linhas da sincronização antiga (origem protheus): mesmo id, então avisos de
    vencimento já enviados continuam valendo. Código repetido: uma linha antiga para cada licença."""
    old = defaultdict(list)
    for lic in SoftwareLicense.query.filter_by(origin=SoftwareLicense.ORIGIN_PROTHEUS).order_by(SoftwareLicense.id).all():
        old[_key(lic.codigo)].append(lic)
    for planned in sorted(result.licenses, key=lambda p: p.line):
        candidates = old.get(_key(planned.legacy)) if planned.legacy else None
        if candidates:
            planned.reuse_id = candidates.pop(0).id


# --- gravação ---------------------------------------------------------------------------


def get_config() -> LicenseConfig:
    cfg = db.session.get(LicenseConfig, 1)
    if cfg is None:
        cfg = LicenseConfig(id=1)
        db.session.add(cfg)
        db.session.flush()
    return cfg


def apply(result: MigrationPlan, performed_by: str) -> dict:
    """Grava o plano (sem commit — quem chama confirma). Devolve o resumo gravado."""
    cfg = get_config()
    if cfg.migrated_at is not None:
        raise MigrationError(f"a cópia já foi feita em {cfg.migrated_at:%d/%m/%Y %H:%M} (UTC) por {cfg.migrated_by}")
    now = datetime.utcnow()
    products = {sigla: get_or_create_product(nome, sigla, performed_by) for sigla, nome in result.products.items()}
    suppliers = {key: get_or_create_supplier(nome, None, performed_by) for key, nome in result.suppliers.items()}
    reused = set()
    # Códigos da cópia antiga podem coincidir com os novos: libera todos antes de gravar.
    for lic in SoftwareLicense.query.filter_by(origin=SoftwareLicense.ORIGIN_PROTHEUS).all():
        lic.codigo = f"#{lic.id}"
    db.session.flush()
    for planned in result.licenses:
        rec = planned.record
        lic = db.session.get(SoftwareLicense, planned.reuse_id) if planned.reuse_id else None
        if lic is None:
            lic = SoftwareLicense(created_by=performed_by[:80], created_at=now)
            db.session.add(lic)
        else:
            reused.add(lic.id)
            lic.updated_at, lic.updated_by = now, performed_by[:80]
        lic.origin, lic.codigo, lic.codigo_legado = SoftwareLicense.ORIGIN_ATLAS, planned.codigo, None
        link_product(lic, products[planned.sigla])
        link_supplier(lic, suppliers.get(supplier_key(rec["fornecedor"])) if rec.get("fornecedor") else None)
        for name in ("locado", "perpetua", "nota_fiscal", "data_nf", "data_fim", "filial_compra", "status", "ident",
                     "centro_custo", "matricula", "colaborador", "valor_centavos"):
            setattr(lic, name, rec.get(name))
        set_key(lic, rec.get("license_key"))
        db.session.flush()
        if rec.get("nota_fiscal") or rec.get("data_nf") or rec.get("data_fim"):
            db.session.add(LicenseRenewal(
                license_id=lic.id, supplier_id=lic.supplier_id, nota_fiscal=lic.nota_fiscal, data_nf=lic.data_nf,
                valor_centavos=lic.valor_centavos, perpetua=lic.perpetua, data_fim=lic.data_fim,
                source=LicenseRenewal.SOURCE_MIGRATION, created_by=performed_by[:80],
            ))
        if lic.matricula or lic.colaborador:
            db.session.add(LicenseAssignment(
                license_id=lic.id, matricula=lic.matricula, colaborador=lic.colaborador, centro_custo=lic.centro_custo,
                source="migracao", created_by=performed_by[:80],
            ))

    # Cópia antiga que não entrou no plano (linha que saiu da view): sai do banco.
    for lic in SoftwareLicense.query.filter_by(origin=SoftwareLicense.ORIGIN_PROTHEUS).all():
        if lic.id not in reused:
            LicenseRenewal.query.filter_by(license_id=lic.id).delete()
            LicenseAssignment.query.filter_by(license_id=lic.id).delete()
            db.session.delete(lic)

    # A view não é mais lida: desliga a atualização agendada da fonte "View do Protheus".
    schedule = SourceSchedule.query.filter_by(source="protheus").first()
    if schedule is not None:
        schedule.enabled = False
        schedule.run_requested_at = None

    summary = {**result.summary(), "gravado_em": now.strftime("%Y-%m-%d %H:%M:%S")}
    cfg.migrated_at = now
    cfg.migrated_by = performed_by[:80]
    cfg.migration_summary = json.dumps(summary, ensure_ascii=False)
    log(LicenseLog.ACTION_MIGRATE, performed_by, detail=f"{len(result.licenses)} licença(s) ({result.source_detail})")
    return summary


def summary_lines(result: MigrationPlan) -> list[str]:
    """Resumo em texto (comando de linha)."""
    return [f"Fonte: {result.source_detail}", *result.notes,
            f"Licenças: {len(result.licenses)} | Softwares: {len(result.products)} | Fornecedores: {len(result.suppliers)}",
            f"Vencimento a definir: {result.pending}"]

"""Cópia única da VIEW_BI_TI_SOFT (Protheus, tabela ZZY) para o SAMI, com padronização.

Depois desta cópia o SAMI passa a ser a fonte das licenças (a view não é mais lida). Feita no
servidor de produção (o único que alcança o Protheus): tela Softwares > Contratados > "Copiar
da view do Protheus" (prévia + confirmação, só administradores) ou
`flask licencas-copiar-protheus [--aplicar]`.

`plan()` não grava nada: lê a view (ou, se o Protheus não responder, a cópia que a
sincronização antiga já deixou no banco), padroniza e devolve o que será gravado com um
relatório. `apply()` grava o plano numa transação.

Padronização:
- textos sem espaços sobrando e em maiúsculas (padrão do Protheus); NF sem zeros à esquerda;
- software: catálogo por sigla (ZZY_GRUPO); nome = descrição mais frequente da sigla; mesmo
  nome em siglas diferentes vira um software só (a sigla com mais licenças);
- fornecedor: grafias com a mesma `supplier_key` viram um fornecedor (nome mais frequente);
- código: "<SIGLA>-<NNNN>" a partir do ZZY_CODIGO ("AEC   0020" -> "AEC-0020"); código vazio,
  fora do padrão ou de outra sigla ganha o próximo número livre da sigla; o original fica em
  `codigo_legado`;
- duplicidade: linhas com o mesmo código padronizado (ou idênticas) viram uma licença; em
  cada campo fica o valor mais frequente e as divergências vão para o relatório;
- vencimento: com ZZY_DTFIM = não perpétua; sem data e não locada = perpétua (deduzido, no
  relatório); locada sem data = pendência ("vencimento não informado").
"""
import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime

from sami.extensions import db
from sami.licencas import (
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
from sami.models import (
    LicenseAssignment,
    LicenseConfig,
    LicenseLog,
    LicenseRenewal,
    SoftwareLicense,
    SourceSchedule,
)
from sami.security import decrypt_secret

# Campos comparados para mesclar duplicidades (o colaborador conta: mesma licença em uso).
MERGE_FIELDS = ("descricao", "license_key", "locado", "nota_fiscal", "fornecedor", "data_nf", "data_fim",
                "filial_compra", "status", "centro_custo", "matricula", "colaborador", "valor_centavos", "perpetua")
FIELD_LABELS = {
    "descricao": "software", "license_key": "chave", "locado": "locado", "nota_fiscal": "NF", "fornecedor": "fornecedor",
    "data_nf": "data da NF", "data_fim": "vencimento", "filial_compra": "filial da compra", "status": "status",
    "centro_custo": "centro de custo", "matricula": "matrícula", "colaborador": "colaborador", "valor_centavos": "valor",
    "perpetua": "perpétua",
}


class MigrationError(Exception):
    pass


@dataclass
class PlannedLicense:
    codigo: str
    sigla: str
    legacy_codes: list[str]
    record: dict
    notes: list[str] = field(default_factory=list)
    reuse_id: int | None = None  # licença já existente no banco que será reaproveitada

    @property
    def codigo_legado(self) -> str | None:
        codes = [c for c in self.legacy_codes if c and c != self.codigo]
        return codes[0] if codes else None


@dataclass
class MigrationPlan:
    source: str  # "view" | "cache"
    source_detail: str
    rows_read: int = 0
    licenses: list[PlannedLicense] = field(default_factory=list)
    products: dict[str, str] = field(default_factory=dict)  # sigla -> nome
    product_variants: dict[str, list[str]] = field(default_factory=dict)  # sigla -> outras descrições
    suppliers: dict[str, str] = field(default_factory=dict)  # supplier_key -> nome
    supplier_variants: dict[str, list[str]] = field(default_factory=dict)
    stats: Counter = field(default_factory=Counter)
    notes: list[str] = field(default_factory=list)

    def summary(self) -> dict:
        return {
            "fonte": self.source_detail,
            "linhas_lidas": self.rows_read,
            "licencas": len(self.licenses),
            "softwares": len(self.products),
            "fornecedores": len(self.suppliers),
            **dict(self.stats),
        }


# --- leitura ----------------------------------------------------------------------------


def read_view() -> tuple[list[str], list[tuple]]:
    from sami import protheus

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
    for lic in SoftwareLicense.query.filter_by(origin=SoftwareLicense.ORIGIN_PROTHEUS).all():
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
        result = MigrationPlan("cache", "cópia já existente no SAMI (sincronização antiga)")
        rows = _rows_from_cache()
    else:
        try:
            rows = _rows_from_view()
            result = MigrationPlan("view", "view do Protheus (leitura agora)")
        except MigrationError as exc:
            rows = _rows_from_cache()
            if not rows:
                raise
            result = MigrationPlan("cache", "cópia já existente no SAMI (sincronização antiga)")
            result.notes.append(f"O Protheus não respondeu ({exc}); usada a última cópia sincronizada.")
    if not rows:
        raise MigrationError("a view não trouxe nenhuma linha")
    result.rows_read = len(rows)

    # 1. padroniza cada linha
    parsed = []
    for index, row in enumerate(rows, start=1):
        record, warnings = record_from_row(row, strict=False)
        # Código original exatamente como no Protheus (só sem os espaços de preenchimento à
        # direita): é a chave da ZZY e será usado para gravar de volta lá.
        legacy = str(row.get("codigo") or "").rstrip() or None
        if not any(record.get(k) for k in ("descricao", "grupo", "codigo", "license_key")):
            result.stats["linhas_vazias_descartadas"] += 1
            continue
        parts = split_code(legacy)
        sigla = record["grupo"] or (parts[0] if parts else None) or normalize_sigla((record["descricao"] or "")[:10]) or "SW"
        if not record["grupo"]:
            result.stats["sem_grupo"] += 1
        parsed.append({"line": index, "record": record, "legacy": legacy, "parts": parts, "sigla": sigla, "notes": list(warnings)})
        for name in ("license_key", "nota_fiscal", "fornecedor", "data_nf", "matricula"):
            if not record.get(name):
                result.stats[f"em_branco_{name}"] += 1

    # 2. software: nome por sigla e unificação de siglas com o mesmo nome
    names_by_sigla = defaultdict(list)
    for p in parsed:
        names_by_sigla[p["sigla"]].append(p["record"]["descricao"])
    for sigla, names in names_by_sigla.items():
        nome = most_common(names) or sigla
        result.products[sigla] = nome
        others = sorted({n for n in names if n and n != nome})
        if others:
            result.product_variants[sigla] = others
            result.stats["descricoes_unificadas"] += len(others)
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
                    result.notes.append(f"Siglas {s} e {keep} tinham o mesmo software ({result.products[keep]}): unificadas em {keep}.")
                    del result.products[s]
    for p in parsed:
        p["sigla"] = sigla_alias.get(p["sigla"], p["sigla"])
        p["record"]["descricao"] = result.products[p["sigla"]]

    # 3. fornecedor
    names_by_supplier = defaultdict(list)
    for p in parsed:
        if p["record"]["fornecedor"]:
            names_by_supplier[supplier_key(p["record"]["fornecedor"])].append(p["record"]["fornecedor"])
    for key, names in names_by_supplier.items():
        nome = most_common(names)
        result.suppliers[key] = nome
        others = sorted(set(names) - {nome})
        if others:
            result.supplier_variants[nome] = others
            result.stats["fornecedores_unificados"] += len(others)
    for p in parsed:
        if p["record"]["fornecedor"]:
            p["record"]["fornecedor"] = result.suppliers[supplier_key(p["record"]["fornecedor"])]

    # 4. duplicidades: mesmo código padronizado na mesma sigla, ou linha idêntica sem código
    groups: dict[str, list[dict]] = defaultdict(list)
    for p in parsed:
        parts = p["parts"]
        if parts and parts[0] == p["sigla"]:
            groups[format_code(p["sigla"], parts[1])].append(p)
        else:
            if p["legacy"]:
                p["notes"].append(f"código {p['legacy']} fora do padrão da sigla {p['sigla']}: recebeu código novo")
                result.stats["codigos_fora_do_padrao"] += 1
            else:
                p["notes"].append("sem código no Protheus: recebeu código novo")
                result.stats["sem_codigo"] += 1
            fingerprint = json.dumps([p["sigla"], *[str(p["record"].get(f)) for f in MERGE_FIELDS]])
            groups[f"#{fingerprint}"].append(p)

    reserved = defaultdict(set)
    for code in groups:
        if not code.startswith("#"):
            parts = split_code(code)
            reserved[parts[0]].add(parts[1])
    for (code,) in db.session.query(SoftwareLicense.codigo).filter(SoftwareLicense.origin == SoftwareLicense.ORIGIN_SAMI):
        parts = split_code(code)
        if parts:
            reserved[parts[0]].add(parts[1])

    for code, members in groups.items():
        sigla = members[0]["sigla"]
        if code.startswith("#"):
            number = max(reserved[sigla] | {0}) + 1
            reserved[sigla].add(number)
            code = format_code(sigla, number)
        merged, conflicts = _merge([m["record"] for m in members])
        planned = PlannedLicense(codigo=code, sigla=sigla, legacy_codes=[m["legacy"] for m in members if m["legacy"]],
                                 record=merged, notes=[n for m in members for n in m["notes"]])
        if len(members) > 1:
            result.stats["duplicidades_mescladas"] += len(members) - 1
            planned.notes.append(f"{len(members)} linhas do Protheus mescladas (mesmo código)")
            if conflicts:
                planned.notes.append("divergências (ficou o valor mais frequente): " + ", ".join(FIELD_LABELS[c] for c in conflicts))
        if planned.codigo_legado and planned.codigo_legado.replace(" ", "") != code.replace("-", ""):
            result.stats["codigos_padronizados"] += 1
        _infer_perpetual(planned, result)
        result.licenses.append(planned)

    # 5. chave repetida em licenças diferentes (licença por volume): só informativo
    by_key = defaultdict(list)
    for planned in result.licenses:
        if planned.record.get("license_key"):
            by_key[planned.record["license_key"]].append(planned.codigo)
    shared = {k: v for k, v in by_key.items() if len(v) > 1}
    if shared:
        result.stats["chaves_compartilhadas"] = len(shared)
        result.notes.append(f"{len(shared)} chave(s) de ativação usada(s) em mais de uma licença (licenças por volume?): "
                            "mantidas como licenças separadas.")

    _match_existing(result)
    result.licenses.sort(key=lambda p: (p.sigla, p.codigo))
    return result


def _merge(records: list[dict]) -> tuple[dict, list[str]]:
    merged = dict(records[0])
    conflicts = []
    for name in MERGE_FIELDS:
        values = [r.get(name) for r in records if r.get(name) not in (None, "")]
        if not values:
            continue
        counts = Counter(json.dumps(v, default=str) for v in values)
        if len(counts) > 1:
            conflicts.append(name)
        best = counts.most_common(1)[0][0]
        merged[name] = next(v for v in values if json.dumps(v, default=str) == best)
    return merged, conflicts


def _infer_perpetual(planned: PlannedLicense, result: MigrationPlan) -> None:
    rec = planned.record
    if rec.get("data_fim"):
        rec["perpetua"] = False
    elif rec.get("perpetua") is None:
        if rec.get("locado") is False:
            rec["perpetua"] = True
            result.stats["perpetuas_deduzidas"] += 1
            planned.notes.append("perpétua (não locada e sem vencimento no Protheus) — confira")
        else:
            result.stats["vencimento_a_definir"] += 1
            planned.notes.append("locada (ou sem informação) e sem vencimento: defina o vencimento ou marque perpétua")


def _match_existing(result: MigrationPlan) -> None:
    """Reaproveita licenças que já estão no banco: a cópia antiga (origem protheus) pelo código
    original e as cadastradas no SAMI pelo código padronizado."""
    old = {_key(lic.codigo): lic for lic in SoftwareLicense.query.filter_by(origin=SoftwareLicense.ORIGIN_PROTHEUS).all()}
    sami = {lic.codigo: lic for lic in SoftwareLicense.query.filter_by(origin=SoftwareLicense.ORIGIN_SAMI).all()}
    for planned in result.licenses:
        same = sami.get(planned.codigo)
        if same is not None:
            planned.reuse_id = same.id
            planned.notes.append("já cadastrada no SAMI com este código: só os campos em branco serão preenchidos")
            result.stats["ja_cadastradas_no_sami"] += 1
            continue
        for legacy in planned.legacy_codes:
            lic = old.get(_key(legacy))
            if lic is not None:
                planned.reuse_id = lic.id
                break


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
    for planned in result.licenses:
        rec = planned.record
        lic = db.session.get(SoftwareLicense, planned.reuse_id) if planned.reuse_id else None
        fill_only = lic is not None and lic.origin == SoftwareLicense.ORIGIN_SAMI
        if lic is None:
            lic = SoftwareLicense(origin=SoftwareLicense.ORIGIN_SAMI, codigo=planned.codigo, created_by=performed_by[:80],
                                  created_at=now)
            db.session.add(lic)
        else:
            reused.add(lic.id)
            lic.origin = SoftwareLicense.ORIGIN_SAMI
            if not fill_only:
                lic.codigo = planned.codigo
            lic.updated_at, lic.updated_by = now, performed_by[:80]
        lic.codigo_legado = lic.codigo_legado or planned.codigo_legado
        if not (fill_only and lic.product_id):
            link_product(lic, products[planned.sigla])
        supplier = suppliers.get(supplier_key(rec["fornecedor"])) if rec.get("fornecedor") else None
        if supplier and not (fill_only and lic.supplier_id):
            link_supplier(lic, supplier)
        for name in ("locado", "perpetua", "nota_fiscal", "data_nf", "data_fim", "filial_compra", "status", "ident",
                     "centro_custo", "matricula", "colaborador", "valor_centavos"):
            if not fill_only or getattr(lic, name) in (None, ""):
                setattr(lic, name, rec.get(name))
        if rec.get("license_key") and not (fill_only and lic.license_key_encrypted):
            set_key(lic, rec["license_key"])
        if planned.notes:
            note = "Cópia do Protheus: " + "; ".join(dict.fromkeys(planned.notes)) + "."
            lic.observacao = f"{lic.observacao}\n{note}" if lic.observacao else note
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
    removed = 0
    for lic in SoftwareLicense.query.filter_by(origin=SoftwareLicense.ORIGIN_PROTHEUS).all():
        if lic.id not in reused:
            db.session.delete(lic)
            removed += 1

    # A view não é mais lida: desliga a atualização agendada da fonte "View do Protheus".
    schedule = SourceSchedule.query.filter_by(source="protheus").first()
    if schedule is not None:
        schedule.enabled = False
        schedule.run_requested_at = None

    summary = {**result.summary(), "removidas_da_copia_antiga": removed, "gravado_em": now.strftime("%Y-%m-%d %H:%M:%S")}
    cfg.migrated_at = now
    cfg.migrated_by = performed_by[:80]
    cfg.migration_summary = json.dumps(summary, ensure_ascii=False)
    log(LicenseLog.ACTION_MIGRATE, performed_by,
        detail=f"{len(result.licenses)} licença(s) de {result.rows_read} linha(s) ({result.source_detail})")
    return summary


def report_lines(result: MigrationPlan) -> list[str]:
    """Relatório em texto (comando de linha)."""
    labels = {
        "duplicidades_mescladas": "linhas duplicadas mescladas", "codigos_padronizados": "códigos padronizados",
        "codigos_fora_do_padrao": "códigos fora do padrão (código novo)", "sem_codigo": "linhas sem código (código novo)",
        "sem_grupo": "linhas sem grupo", "descricoes_unificadas": "grafias de software unificadas",
        "fornecedores_unificados": "grafias de fornecedor unificadas", "perpetuas_deduzidas": "perpétuas deduzidas",
        "vencimento_a_definir": "sem vencimento a definir", "chaves_compartilhadas": "chaves usadas em mais de uma licença",
        "linhas_vazias_descartadas": "linhas vazias descartadas", "ja_cadastradas_no_sami": "já cadastradas no SAMI",
    }
    lines = [f"Fonte: {result.source_detail}", f"Linhas lidas: {result.rows_read}",
             f"Licenças após a padronização: {len(result.licenses)}",
             f"Softwares: {len(result.products)} | Fornecedores: {len(result.suppliers)}"]
    lines += [f"  {labels.get(k, k)}: {v}" for k, v in sorted(result.stats.items()) if not k.startswith("em_branco") and v]
    blanks = {k[10:]: v for k, v in result.stats.items() if k.startswith("em_branco_")}
    if blanks:
        lines.append("Campos em branco: " + ", ".join(f"{FIELD_LABELS.get(k, k)} {v}" for k, v in sorted(blanks.items())))
    lines += [f"Obs.: {n}" for n in result.notes]
    for nome, variants in result.supplier_variants.items():
        lines.append(f"Fornecedor {nome} <- {', '.join(variants)}")
    for sigla, variants in result.product_variants.items():
        lines.append(f"Software {sigla} = {result.products.get(sigla, '?')} <- {', '.join(variants)}")
    return lines

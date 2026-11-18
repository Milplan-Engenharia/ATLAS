"""Sincronização Microsoft 365 -> Softwares > Contratados.

Depois de cada snapshot Microsoft (tarefa "ATLAS - Snapshot Microsoft" e "Novo snapshot" na tela
do Faturamento) e no botão "Sincronizar com Microsoft 365" da tela Contratados, as licenças dos
softwares mapeados em Configurações > Microsoft (SKU -> software do catálogo, `M365ProductMap`)
passam a espelhar o ambiente Microsoft:

- licenças cadastradas = contratadas no SKU (`m365_snapshot_skus.total`);
- licenças com colaborador = contas com a licença (só `enabled` e `user_type = "Member"`);
- livres = contratadas − atribuídas (o "disponível" da Microsoft).

Conta -> colaborador: `upn` e, sem correspondência, `mail` contra o e-mail da view de
colaboradores do Protheus do MESMO snapshot, só nas linhas sem `demissao` (transferência entre
obras = linha desligada numa filial + linha ativa noutra). Mais de uma linha ativa: prefere
situação ATIVO e depois a admissão mais recente (a escolha vai na observação da atribuição).
Conta sem correspondência ocupa a licença com o nome do M365 e entra em "Pendências Microsoft".

O vínculo licença <-> conta é a atribuição atual com `source = "m365"` e `m365_upn`.
Cada execução: (1) atualiza/libera as contas já vinculadas, (2) atribui as contas novas a
licenças livres (menor código primeiro) ou cria licenças, (3) acerta a quantidade com o total
contratado (cria livres ou exclui as livres de maior código; nunca exclui licença com colaborador).

Travas contra leitura falha do Graph (snapshot vazio, SKU ausente, total = 0 quando antes era
maior, queda > 30% no total ou nas contas): nada é excluído nem liberado, fica `alerta_m365` no
Registro e a execução aguarda o próximo snapshot ou a confirmação manual na tela (pré-visualização).
A primeira execução (carga inicial) também só grava depois da confirmação na pré-visualização.

Tudo é registrado em Registro > Licenças (origem "Microsoft 365"). Campos de cadastro manual
(NF, valor, vencimento, fornecedor, observação da licença) nunca são alterados aqui.
"""
import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import date, datetime

from atlas import licencas as L
from atlas.extensions import db
from atlas.models import (
    LicenseAssignment,
    LicenseLog,
    M365LicenseSyncState,
    M365ProductMap,
    M365Snapshot,
    M365SnapshotEmployee,
    M365SnapshotLicense,
    M365SnapshotSku,
    SoftwareLicense,
    SoftwareProduct,
)

log = logging.getLogger(__name__)

SYSTEM_USER = "sistema (snapshot M365)"
ORIGIN = SoftwareLicense.ORIGIN_M365
SOURCE = LicenseAssignment.SOURCE_M365
DROP_LIMIT = 0.30  # queda acima disso em relação ao snapshot anterior = leitura suspeita

COPILOT_SKU = "MICROSOFT_365_COPILOT_FOR_BUSINESS"
# (SKU, sigla, nome do software). Os SKUs *_DEPT ficam fora do mapeamento inicial.
DEFAULT_MAP = (
    ("PROJECTPROFESSIONAL", "PROJEC", "PROJECT PLAN 3"),
    (COPILOT_SKU, "COPILO", "M365 COPILOT BUSINESS"),
)


# --- mapeamento SKU -> software ---------------------------------------------------------------


def seed_default_map(performed_by: str = "migração (ATLAS)") -> None:
    """Mapeamento inicial (migração única). O Project usa o software PROJECT PLAN 3 que já está
    no catálogo; o Copilot Business é criado no catálogo (fabricante Microsoft) se não existir."""
    for sku, sigla, nome in DEFAULT_MAP:
        if M365ProductMap.query.filter_by(sku=sku).first():
            continue
        product = L.find_product(nome=nome) or (L.find_product(sigla=sigla) if sku != COPILOT_SKU else None)
        if product is None:
            if sku != COPILOT_SKU:
                continue  # catálogo sem o Project: mapear depois em Configurações > Microsoft
            free_sigla, n = sigla, 2
            while SoftwareProduct.query.filter_by(sigla=free_sigla).first():
                free_sigla, n = f"{sigla}{n}", n + 1
            product = SoftwareProduct(sigla=free_sigla, nome=nome, fabricante="MICROSOFT", perpetua_padrao=False,
                                      created_by=performed_by[:80])
            db.session.add(product)
            db.session.flush()
            L.log(LicenseLog.ACTION_CATALOG, performed_by,
                  detail=f"software {product.sigla} = {product.nome} (sincronização Microsoft 365)")
        if M365ProductMap.query.filter_by(product_id=product.id).first():
            continue
        db.session.add(M365ProductMap(sku=sku, product_id=product.id, created_by=performed_by[:80]))
    db.session.commit()


def mappings() -> list[M365ProductMap]:
    return M365ProductMap.query.order_by(M365ProductMap.sku).all()


def mapped_product_ids() -> set[int]:
    return {m.product_id for m in M365ProductMap.query.all()}


def get_state() -> M365LicenseSyncState:
    state = db.session.get(M365LicenseSyncState, 1)
    if state is None:
        state = M365LicenseSyncState(id=1)
        db.session.add(state)
        db.session.flush()
    return state


def latest_snapshot() -> M365Snapshot | None:
    return M365Snapshot.query.order_by(M365Snapshot.taken_at.desc(), M365Snapshot.id.desc()).first()


# --- conta M365 -> colaborador do Protheus ----------------------------------------------------


@dataclass
class Person:
    upn: str  # chave da conta (UPN, minúsculo)
    display_name: str | None
    matricula: str | None
    colaborador: str | None
    centro_custo: str | None
    ident: str | None
    observacao: str | None

    @property
    def matched(self) -> bool:
        return bool(self.matricula)

    @property
    def triple(self) -> tuple:
        return self.matricula, self.colaborador, self.centro_custo

    def label(self) -> str:
        if self.matricula:
            return f"{self.matricula} {self.colaborador or ''}".strip()
        return f"{self.colaborador or self.upn} (pendência)"


def _employee_index(snapshot_id: int) -> dict[str, list[M365SnapshotEmployee]]:
    """e-mail (minúsculo) -> linhas ATIVAS da view (sem `demissao`) no snapshot."""
    index: dict[str, list] = {}
    rows = M365SnapshotEmployee.query.filter(M365SnapshotEmployee.snapshot_id == snapshot_id,
                                             M365SnapshotEmployee.email.isnot(None),
                                             M365SnapshotEmployee.demissao.is_(None)).all()
    for e in rows:
        key = (e.email or "").strip().lower()
        if key and e.matricula and e.nome:
            index.setdefault(key, []).append(e)
    return index


def _situacao_ativo(e) -> bool:
    return L._key(e.situacao) == "ativo"


def _person(upn: str, mail: str | None, display_name: str | None, index) -> Person:
    rows, used = index.get(upn) or [], upn
    if not rows and mail:
        used = mail.strip().lower()
        rows = index.get(used) or []
    if not rows:
        return Person(upn, display_name, None, L.upper_text(display_name) or upn, None, None,
                      f"sem correspondência no Protheus — {upn}")
    chosen = sorted(rows, key=lambda e: (not _situacao_ativo(e), -(e.admissao or date.min).toordinal(),
                                         e.filial or "", e.matricula or ""))[0]
    matricula = L.clean_text(chosen.matricula)
    nome = L.upper_text(chosen.nome)
    filial = L.clean_text(chosen.filial)
    obs = None
    if len(rows) > 1:
        adm = chosen.admissao.strftime("%d/%m/%Y") if chosen.admissao else "—"
        obs = (f"{len(rows)} registros ativos no Protheus para {used}: escolhido filial {filial or '—'}, "
               f"matrícula {matricula} (situação {L.clean_text(chosen.situacao) or '—'}, admissão {adm}; "
               "regra: situação ATIVO, depois admissão mais recente)")
    return Person(upn, display_name, matricula[:20] if matricula else None, (nome or "")[:255] or None,
                  (L.clean_text(chosen.centro_custo) or "")[:50] or None,
                  f"{filial or ''} - {matricula} - {nome}"[:500], obs)


def _eligible(snapshot_id: int, sku: str) -> dict[str, M365SnapshotLicense]:
    """Contas com a licença no snapshot (só ativas e Member), pela chave UPN (ou e-mail)."""
    result = {}
    for row in M365SnapshotLicense.query.filter_by(snapshot_id=snapshot_id, sku=sku).all():
        if row.enabled is not True or (row.user_type or "") != "Member":
            continue
        key = (row.upn or row.mail or row.user_id or "").strip().lower()
        if key:
            result.setdefault(key, row)
    return result


# --- plano (o que será feito) ------------------------------------------------------------------

KIND_CREATE = "criar"
KIND_DELETE = "excluir"
KIND_ASSIGN = "atribuir"
KIND_RELEASE = "liberar"
KIND_UPDATE = "atualizar"
KIND_LABELS = {KIND_CREATE: "Criar licença", KIND_DELETE: "Excluir licença", KIND_ASSIGN: "Atribuir",
               KIND_RELEASE: "Liberar", KIND_UPDATE: "Atualizar colaborador"}


@dataclass
class Op:
    kind: str
    codigo: str
    lic_id: int | None  # None = licença criada nesta execução
    person: Person | None = None  # quem passa a usar (criar/atribuir/atualizar)
    before: str | None = None  # quem usava (texto)
    old_upn: str | None = None  # conta que sai (liberar)
    detail: str = ""


@dataclass
class Slot:
    lic_id: int | None
    codigo: str
    number: int
    upn: str | None
    triple: tuple
    ident: str | None

    @property
    def occupied(self) -> bool:
        return bool(self.upn or self.triple[0] or self.triple[1])

    def who(self) -> str:
        text = " ".join(p for p in (self.triple[0], self.triple[1]) if p)
        return text or "livre"


@dataclass
class ProductPlan:
    sku: str
    product_id: int
    nome: str
    sigla: str
    total: int | None  # None = SKU ausente no snapshot
    consumed: int | None
    ref_label: str | None = None
    ref_total: int | None = None
    ref_accounts: int | None = None
    registered_before: int = 0
    accounts: int = 0
    ops: list[Op] = field(default_factory=list)
    guards: list[str] = field(default_factory=list)  # motivos da trava (nada excluído/liberado)
    alerts: list[str] = field(default_factory=list)
    final_total: int = 0
    final_used: int = 0
    final_pending: int = 0
    final_matched: int = 0
    held_releases: int = 0  # liberações retidas pela trava
    held_deletes: int = 0

    @property
    def final_free(self) -> int:
        return self.final_total - self.final_used

    def count(self, kind: str) -> int:
        return sum(1 for op in self.ops if op.kind == kind)

    @property
    def assigned(self) -> int:
        return sum(1 for op in self.ops if op.person is not None and op.kind in (KIND_CREATE, KIND_ASSIGN))

    def summary(self) -> str:
        return (f"{self.sigla}: {self.count(KIND_CREATE)} criada(s), {self.count(KIND_DELETE)} excluída(s), "
                f"{self.assigned} atribuída(s), {self.count(KIND_RELEASE)} liberada(s), "
                f"{self.count(KIND_UPDATE)} atualizada(s), {self.final_pending} pendência(s)"
                f" — contratadas {self.total if self.total is not None else '?'}, cadastradas {self.final_total}, "
                f"em uso {self.final_used}, livres {self.final_free}")


@dataclass
class SyncPlan:
    snapshot: M365Snapshot
    forced: bool = False
    products: list[ProductPlan] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)  # snapshot vazio/com erro

    @property
    def day(self) -> date:
        return self.snapshot.collected_on or self.snapshot.taken_at.date()

    @property
    def tag(self) -> str:
        return f"snapshot {self.day:%d/%m/%Y} (nº {self.snapshot.id})"

    @property
    def guarded(self) -> bool:
        return bool(self.errors) or any(p.guards for p in self.products)

    @property
    def has_changes(self) -> bool:
        return any(p.ops for p in self.products)

    def fingerprint(self) -> str:
        data = json.dumps([self.snapshot.id, self.forced, self.errors, [
            [p.sku, p.product_id, p.guards, [[o.kind, o.codigo, o.lic_id, o.old_upn,
                                              list(o.person.triple) + [o.person.upn, o.person.ident] if o.person else None]
                                             for o in p.ops]] for p in self.products]], ensure_ascii=False, default=str)
        return hashlib.sha256(data.encode("utf-8")).hexdigest()[:16]

    def summary(self) -> str:
        head = f"{self.tag}{' — confirmado manualmente' if self.forced else ''}"
        return head + "; " + "; ".join(p.summary() for p in self.products) if self.products else head + ": nenhum SKU mapeado"


def _reference_snapshot(snapshot: M365Snapshot) -> M365Snapshot | None:
    """Snapshot de comparação das travas: o último aplicado (se ainda existir e for anterior a
    este) ou o anterior por data — o que for mais recente entre os anteriores com quantidades."""
    state = db.session.get(M365LicenseSyncState, 1)
    if state and state.last_snapshot_id and state.last_snapshot_id != snapshot.id:
        applied = db.session.get(M365Snapshot, state.last_snapshot_id)
        if applied is not None and applied.taken_at < snapshot.taken_at:
            return applied
    with_skus = db.session.query(M365SnapshotSku.snapshot_id).distinct()
    return (M365Snapshot.query.filter(M365Snapshot.taken_at < snapshot.taken_at, M365Snapshot.id.in_(with_skus))
            .order_by(M365Snapshot.taken_at.desc()).first())


def _slots(product_id: int) -> list[Slot]:
    lics = SoftwareLicense.query.filter_by(product_id=product_id).all()
    current: dict[int, LicenseAssignment] = {}
    if lics:
        rows = (LicenseAssignment.query.filter(LicenseAssignment.license_id.in_([lic.id for lic in lics]),
                                               LicenseAssignment.ended_on.is_(None))
                .order_by(LicenseAssignment.id.asc()).all())
        for a in rows:
            current[a.license_id] = a
    slots = []
    for lic in lics:
        a = current.get(lic.id)
        parts = L.split_code(lic.codigo)
        upn = a.m365_upn if a is not None and a.source == SOURCE and a.m365_upn else None
        slots.append(Slot(lic.id, lic.codigo, parts[1] if parts else 0, upn,
                          (lic.matricula, lic.colaborador, lic.centro_custo), lic.ident))
    slots.sort(key=lambda s: (s.number, s.codigo))
    return slots


def _diff(slot: Slot, person: Person) -> list[str]:
    labels = ("matrícula", "colaborador", "centro de custo")
    changes = [f"{label} {old or '—'} → {new or '—'}"
               for label, old, new in zip(labels, slot.triple, person.triple) if (old or None) != (new or None)]
    return changes


def _plan_product(plan: SyncPlan, m: M365ProductMap, sku_rows: dict, index, ref, reserved: set[str]) -> ProductPlan:
    snapshot = plan.snapshot
    product = m.product
    sku_row = sku_rows.get(m.sku)
    pp = ProductPlan(m.sku, product.id, product.nome, product.sigla,
                     sku_row.total if sku_row else None, sku_row.consumed if sku_row else None)
    accounts = {upn: _person(upn, row.mail, row.display_name, index)
                for upn, row in _eligible(snapshot.id, m.sku).items()} if sku_row or not plan.errors else {}
    pp.accounts = len(accounts)

    # Travas contra leitura falha do Graph.
    guards = list(plan.errors)
    if ref is not None:
        ref_row = M365SnapshotSku.query.filter_by(snapshot_id=ref.id, sku=m.sku).first()
        pp.ref_label = ref.label
        pp.ref_total = ref_row.total if ref_row else None
        pp.ref_accounts = len(_eligible(ref.id, m.sku))
    if sku_row is None:
        guards.append(f"SKU {m.sku} ausente no snapshot")
    else:
        if pp.total == 0 and (pp.ref_total or 0) > 0:
            guards.append(f"total contratado {pp.ref_total} → 0")
        elif pp.ref_total and (pp.ref_total - pp.total) / pp.ref_total > DROP_LIMIT:
            guards.append(f"queda de {pp.ref_total - pp.total} no total contratado ({pp.ref_total} → {pp.total}, "
                          f"mais de {DROP_LIMIT:.0%})")
        if pp.ref_accounts and (pp.ref_accounts - pp.accounts) / pp.ref_accounts > DROP_LIMIT:
            guards.append(f"queda nas contas com a licença ({pp.ref_accounts} → {pp.accounts}, mais de {DROP_LIMIT:.0%})")
    if guards and not plan.forced:
        pp.guards = guards
    guarded = bool(pp.guards)
    if sku_row is None and not plan.forced:
        accounts = {}  # sem a leitura do SKU não há o que espelhar

    slots = _slots(product.id)
    pp.registered_before = len(slots)
    seen: set[str] = set()

    # 1. Contas já vinculadas: atualiza os dados do colaborador ou libera a licença.
    for slot in slots:
        if not slot.occupied:
            continue
        person = accounts.get(slot.upn) if slot.upn else None
        if slot.upn and person is not None and slot.upn not in seen:
            seen.add(slot.upn)
            changes = _diff(slot, person)
            if changes or (slot.ident or None) != (person.ident or None):
                detail = ", ".join(changes) or "identificação atualizada"
                if not slot.triple[0] and person.matricula:
                    detail = "pendência resolvida: " + detail
                pp.ops.append(Op(KIND_UPDATE, slot.codigo, slot.lic_id, person, slot.who(), detail=detail))
                slot.triple, slot.ident = person.triple, person.ident
            continue
        if slot.upn is None:
            # Licença do software com colaborador cadastrado fora da sincronização: se for a
            # mesma pessoa de uma conta com a licença, passa a ser dessa conta.
            match = next((p for k, p in accounts.items() if k not in seen and p.matricula
                          and L._mat_key(p.matricula) == L._mat_key(slot.triple[0])), None)
            if match is not None:
                seen.add(match.upn)
                pp.ops.append(Op(KIND_ASSIGN, slot.codigo, slot.lic_id, match, slot.who(),
                                 detail="vínculo com a conta Microsoft 365"))
                slot.upn, slot.triple, slot.ident = match.upn, match.triple, match.ident
                continue
        reason = (f"conta {slot.upn} sem a licença no Microsoft 365" if slot.upn
                  else "colaborador sem a licença no Microsoft 365")
        if guarded:
            pp.held_releases += 1
            continue
        pp.ops.append(Op(KIND_RELEASE, slot.codigo, slot.lic_id, None, slot.who(), old_upn=slot.upn, detail=reason))
        slot.upn, slot.triple, slot.ident = None, (None, None, None), None

    # 2. Contas novas: ocupam uma licença livre (menor código) ou uma licença nova.
    free = [s for s in slots if not s.occupied]
    for upn, person in sorted(accounts.items(), key=lambda kv: ((kv[1].colaborador or ""), kv[0])):
        if upn in seen:
            continue
        seen.add(upn)
        if free:
            slot = free.pop(0)
            pp.ops.append(Op(KIND_ASSIGN, slot.codigo, slot.lic_id, person, "livre"))
        else:
            codigo = L.next_code(product.sigla, reserved)
            reserved.add(codigo)
            slot = Slot(None, codigo, L.split_code(codigo)[1], None, (None, None, None), None)
            slots.append(slot)
            total = pp.total if pp.total is not None else len(slots)
            if pp.registered_before == 0 and not any(o.kind == KIND_DELETE for o in pp.ops):
                detail = f"carga inicial Microsoft 365: {len(slots)} de {total} contratada(s)"
            elif len(slots) <= total:
                detail = f"aumento de contratação M365: {pp.registered_before} → {total}"
            else:
                detail = f"conta sem licença livre: em uso acima do contratado ({total})"
            pp.ops.append(Op(KIND_CREATE, codigo, None, person, "livre", detail=detail))
        slot.upn, slot.triple, slot.ident = person.upn, person.triple, person.ident

    # 3. Quantidade de licenças = contratadas na Microsoft.
    if pp.total is not None:
        if pp.total > len(slots):
            before = len(slots)
            for _ in range(pp.total - before):
                codigo = L.next_code(product.sigla, reserved)
                reserved.add(codigo)
                slots.append(Slot(None, codigo, L.split_code(codigo)[1], None, (None, None, None), None))
                detail = (f"carga inicial Microsoft 365: licença livre ({pp.total} contratada(s))"
                          if pp.registered_before == 0 else
                          f"aumento de contratação M365: {pp.registered_before} → {pp.total}")
                pp.ops.append(Op(KIND_CREATE, codigo, None, None, None, detail=detail))
        elif pp.total < len(slots):
            excess = len(slots) - pp.total
            free = sorted((s for s in slots if not s.occupied), key=lambda s: (-s.number, s.codigo))
            if guarded:
                pp.held_deletes = min(excess, len(free))
            else:
                for slot in free[:excess]:
                    pp.ops.append(Op(KIND_DELETE, slot.codigo, slot.lic_id, None, None,
                                     detail=f"redução de contratação M365: {pp.registered_before} → {pp.total}"))
                    slots.remove(slot)
                if len(slots) > pp.total:
                    used = sum(1 for s in slots if s.occupied)
                    pp.alerts.append(f"{product.sigla}: em uso ({used}) maior que o contratado na Microsoft "
                                     f"({pp.total}); {len(slots) - pp.total} licença(s) com colaborador acima do "
                                     "contratado não foram excluídas")

    if pp.guards:
        held = []
        if pp.held_releases:
            held.append(f"{pp.held_releases} liberação(ões)")
        if pp.held_deletes:
            held.append(f"{pp.held_deletes} exclusão(ões)")
        pp.alerts.insert(0, f"{product.sigla}: execução bloqueada — {'; '.join(pp.guards)}"
                         + (f"; retidas: {', '.join(held)}" if held else "")
                         + ". Aguardando o próximo snapshot ou a confirmação manual na tela Contratados.")

    pp.final_total = len(slots)
    pp.final_used = sum(1 for s in slots if s.occupied)
    pp.final_matched = sum(1 for s in slots if s.occupied and s.triple[0])
    pp.final_pending = sum(1 for s in slots if s.upn and not s.triple[0])
    return pp


def build_plan(snapshot: M365Snapshot | None = None, forced: bool = False) -> SyncPlan | None:
    """Monta o que a sincronização fará sobre o snapshot (o último, se não informado). Não grava."""
    snapshot = snapshot or latest_snapshot()
    if snapshot is None:
        return None
    plan = SyncPlan(snapshot, forced)
    sku_rows = {r.sku: r for r in M365SnapshotSku.query.filter_by(snapshot_id=snapshot.id).all()}
    if not sku_rows:
        plan.errors.append("snapshot sem as quantidades das licenças (vazio ou com erro na leitura do Graph)")
    if not snapshot.assignments_count:
        plan.errors.append("snapshot sem nenhuma licença atribuída (vazio ou com erro na leitura do Graph)")
    index = _employee_index(snapshot.id)
    if not index:
        plan.errors.append("snapshot sem a view de colaboradores do Protheus")
    ref = _reference_snapshot(snapshot)
    reserved: set[str] = set()
    for m in mappings():
        if m.product is not None:
            plan.products.append(_plan_product(plan, m, sku_rows, index, ref, reserved))
    return plan


# --- gravação ------------------------------------------------------------------------------------


def apply_plan(plan: SyncPlan, performed_by: str, initial: bool = False) -> str:
    """Grava o plano (sem commit): licenças, atribuições, Registro e estado. Devolve o resumo."""
    day, tag = plan.day, plan.tag
    now = datetime.utcnow()
    for pp in plan.products:
        product = db.session.get(SoftwareProduct, pp.product_id)
        created: dict[str, SoftwareLicense] = {}
        for op in pp.ops:
            lic = created.get(op.codigo) if op.lic_id is None else db.session.get(SoftwareLicense, op.lic_id)
            if op.kind == KIND_CREATE:
                codigo = op.codigo
                if SoftwareLicense.query.filter_by(codigo=codigo).first() is not None:
                    codigo = L.next_code(product.sigla)
                lic = SoftwareLicense(origin=SoftwareLicense.ORIGIN_ATLAS, codigo=codigo, locado=True, perpetua=False,
                                      created_by=performed_by[:80], created_at=now)
                db.session.add(lic)
                L.link_product(lic, product)
                db.session.flush()
                created[op.codigo] = lic
                L.log(LicenseLog.ACTION_CREATE, performed_by, lic, f"{op.detail} — {tag}", origin=ORIGIN)
                if op.person is not None:
                    _assign(lic, op.person, day, performed_by)
                    L.log(LicenseLog.ACTION_ASSIGN, performed_by, lic,
                          f"livre → {op.person.label()}, conta {op.person.upn} — {tag}", origin=ORIGIN)
            elif lic is None:
                continue  # licença apagada entre o plano e a gravação
            elif op.kind == KIND_ASSIGN:
                _assign(lic, op.person, day, performed_by)
                L.log(LicenseLog.ACTION_ASSIGN, performed_by, lic,
                      f"{op.before or 'livre'} → {op.person.label()}, conta {op.person.upn}"
                      + (f" ({op.detail})" if op.detail else "") + f" — {tag}", origin=ORIGIN)
            elif op.kind == KIND_UPDATE:
                _assign(lic, op.person, day, performed_by)
                L.log(LicenseLog.ACTION_UPDATE, performed_by, lic, f"{op.detail}, conta {op.person.upn} — {tag}",
                      origin=ORIGIN)
            elif op.kind == KIND_RELEASE:
                L.assign(lic, matricula=None, colaborador=None, centro_custo=None, desde=day, observacao=None,
                         performed_by=performed_by, source=SOURCE)
                lic.ident = None
                L.log(LicenseLog.ACTION_RELEASE, performed_by, lic,
                      f"{op.before} saiu" + (f", conta {op.old_upn}" if op.old_upn else "") + f" ({op.detail}) — {tag}",
                      origin=ORIGIN)
            elif op.kind == KIND_DELETE:
                L.delete_license(lic, performed_by, f"{op.detail} — {tag}", origin=ORIGIN)
        db.session.flush()
    for text in plan.errors if not plan.forced else []:
        L.log(LicenseLog.ACTION_M365_ALERT, performed_by, detail=f"{text} — {tag}", origin=ORIGIN)
    alerts = []
    for pp in plan.products:
        for text in pp.alerts:
            alerts.append(text)
            L.log(LicenseLog.ACTION_M365_ALERT, performed_by, detail=f"{text} — {tag}", origin=ORIGIN, descricao=pp.nome)
    summary = ("carga inicial; " if initial else "") + plan.summary()
    L.log(LicenseLog.ACTION_M365_SYNC, performed_by, detail=summary, origin=ORIGIN)

    state = get_state()
    if initial and state.initial_loaded_at is None:
        state.initial_loaded_at, state.initial_loaded_by = now, performed_by[:80]
    state.last_snapshot_id = plan.snapshot.id
    state.last_run_at, state.last_run_by, state.last_summary = now, performed_by[:80], summary
    blocked = [text for pp in plan.products for text in pp.guards] or ([] if plan.forced else list(plan.errors))
    if blocked and not plan.forced:
        state.blocked_snapshot_id = plan.snapshot.id
        state.blocked_reason = "; ".join(dict.fromkeys(blocked))
    else:
        state.blocked_snapshot_id, state.blocked_reason = None, None
    state.alerts = "\n".join(alerts) or None
    return summary


def _assign(lic: SoftwareLicense, person: Person, day: date, performed_by: str) -> None:
    L.assign(lic, matricula=person.matricula, colaborador=person.colaborador, centro_custo=person.centro_custo,
             desde=day, observacao=person.observacao, performed_by=performed_by, source=SOURCE, m365_upn=person.upn)
    lic.ident = person.ident


@dataclass
class RunResult:
    applied: bool
    message: str
    plan: SyncPlan | None = None


def run(performed_by: str = SYSTEM_USER, snapshot: M365Snapshot | None = None) -> RunResult:
    """Execução automática (snapshot e botão): respeita a carga inicial e as travas. Faz commit."""
    if not mappings():
        return RunResult(False, "nenhum SKU mapeado em Configurações > Microsoft")
    state = get_state()
    if state.initial_loaded_at is None:
        db.session.commit()
        return RunResult(False, "carga inicial aguardando confirmação na tela Softwares > Contratados")
    plan = build_plan(snapshot)
    if plan is None:
        return RunResult(False, "nenhum snapshot Microsoft")
    summary = apply_plan(plan, performed_by)
    db.session.commit()
    if plan.guarded:
        return RunResult(True, "bloqueada pelas travas (" + (state.blocked_reason or "") + "); " + summary, plan)
    return RunResult(True, summary, plan)


def after_snapshot(snapshot: M365Snapshot, performed_by: str = SYSTEM_USER) -> str:
    """Chamado ao fim de cada snapshot Microsoft. Nunca derruba o snapshot: erro vira texto."""
    try:
        result = run(performed_by, snapshot)
    except Exception as exc:  # noqa: BLE001
        db.session.rollback()
        log.exception("Sincronização M365 -> Contratados falhou.")
        return f"Contratados (Microsoft 365): erro na sincronização ({exc})."
    return f"Contratados (Microsoft 365): {result.message}."


# --- tela ----------------------------------------------------------------------------------------


def overview() -> dict:
    """Resumo por software mapeado (contratadas x cadastradas x em uso x livres) e pendências."""
    snapshot = latest_snapshot()
    sku_rows = {r.sku: r for r in M365SnapshotSku.query.filter_by(snapshot_id=snapshot.id).all()} if snapshot else {}
    rows = []
    for m in mappings():
        lics = SoftwareLicense.query.filter_by(product_id=m.product_id).all()
        sku = sku_rows.get(m.sku)
        used = sum(1 for lic in lics if lic.colaborador or lic.matricula)
        row = {"sku": m.sku, "product": m.product, "contratadas": sku.total if sku else None,
               "em_uso_ms": sku.consumed if sku else None, "cadastradas": len(lics), "em_uso": used,
               "livres": len(lics) - used}
        row["divergente"] = sku is None or row["cadastradas"] != sku.total or row["livres"] != sku.total - sku.consumed
        rows.append(row)
    ids = [m.product_id for m in mappings()]
    pending = []
    if ids:
        pending = (db.session.query(LicenseAssignment, SoftwareLicense)
                   .join(SoftwareLicense, SoftwareLicense.id == LicenseAssignment.license_id)
                   .filter(SoftwareLicense.product_id.in_(ids), LicenseAssignment.ended_on.is_(None),
                           LicenseAssignment.source == SOURCE, LicenseAssignment.matricula.is_(None))
                   .order_by(SoftwareLicense.codigo).all())
    return {"rows": rows, "pending": pending, "state": get_state(), "snapshot": snapshot}

"""Tipo do equipamento (Notebook / Computador) — coluna "Tipo" do Envio à Obra.

Duas fontes, conferidas uma contra a outra:
- EMC: a descrição do item de contrato (`emc_contract_items.modelo`), que é a referência —
  começa com "NOTEBOOK ..." ou "COMPUTADOR ..." (também "MONITOR", "TABLET", "WS"...);
- Absolute: `chassisType` (padrão SMBIOS) do dispositivo — 10 = notebook, 3 = desktop.

Regra: a EMC decide quando a descrição é conclusiva (NOTEBOOK / COMPUTADOR); se não for
(ex.: "WS ...", que pode ser uma workstation portátil) ou não houver item na EMC, vale o
Absolute. Se as duas fontes existirem e discordarem, fica o da EMC, marcado como divergente.
Conferido em 13/10/2026: nas 856 máquinas ativas as duas fontes concordam (692 notebooks
chassis 10, 163 computadores chassis 3, e o único "WS" é um Precision 3591, chassis 10).
"""
import unicodedata
from dataclasses import dataclass

NOTEBOOK = "Notebook"
COMPUTADOR = "Computador"
TIPOS = (NOTEBOOK, COMPUTADOR)

# Tipos de gabinete SMBIOS (System Enclosure Type).
CHASSIS_NOTEBOOK = {8, 9, 10, 11, 14, 30, 31, 32}  # portable, laptop, notebook, hand held, sub notebook, tablet, convertible, detachable
CHASSIS_COMPUTADOR = {3, 4, 5, 6, 7, 13, 15, 16, 24, 34, 35, 36}  # desktop, low profile, pizza box, mini tower, tower, all in one, space-saving, lunch box, sealed-case, embedded, mini PC, stick PC

EMC_PREFIXES = {"NOTEBOOK": NOTEBOOK, "COMPUTADOR": COMPUTADOR, "DESKTOP": COMPUTADOR}


def _first_word(text: str | None) -> str:
    decomposed = unicodedata.normalize("NFKD", text or "")
    plain = "".join(ch for ch in decomposed if not unicodedata.combining(ch)).upper().strip()
    return plain.split(" ", 1)[0] if plain else ""


def from_description(description: str | None) -> str | None:
    """Tipo pela descrição da EMC (ou do comprovante/mapa, que usam o mesmo texto)."""
    return EMC_PREFIXES.get(_first_word(description))


def from_chassis(chassis_type: int | None) -> str | None:
    if chassis_type in CHASSIS_NOTEBOOK:
        return NOTEBOOK
    if chassis_type in CHASSIS_COMPUTADOR:
        return COMPUTADOR
    return None


@dataclass(frozen=True)
class DeviceType:
    tipo: str | None  # NOTEBOOK | COMPUTADOR | None (não identificado)
    emc: str | None  # o que a EMC diz (None = sem item ou descrição não conclusiva)
    absolute: str | None  # o que o Absolute diz
    emc_description: str | None = None

    @property
    def divergent(self) -> bool:
        return bool(self.emc and self.absolute and self.emc != self.absolute)

    @property
    def label(self) -> str:
        return self.tipo or "Não identificado"

    @property
    def detail(self) -> str:
        """Texto de apoio (dica na tela): de onde veio a informação."""
        parts = [f"EMC: {self.emc_description}" if self.emc_description else "EMC: sem item de contrato"]
        parts.append(f"Absolute: {self.absolute}" if self.absolute else "Absolute: tipo de gabinete não informado")
        if self.divergent:
            parts.append("as fontes divergem — vale a EMC")
        return " · ".join(parts)


def resolve(emc_description: str | None, chassis_type: int | None = None) -> DeviceType:
    emc = from_description(emc_description)
    absolute = from_chassis(chassis_type)
    return DeviceType(emc or absolute, emc, absolute, emc_description or None)

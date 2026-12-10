"""Endereços MAC: normalização e descarte dos que não identificam uma máquina.

Usado para ligar as máquinas do Sophos Central às do Easy Inventory (atlas/sophos.py): no
Windows o Sophos não informa o número de série, só os MACs das placas de rede.

Um MAC não serve para ligar quando é de placa virtual (VPN, Hyper-V, VMware, VirtualBox...),
administrado localmente (MAC aleatório do Wi-Fi, adaptadores de VPN) ou compartilhado — o mesmo
MAC em mais de uma máquina, típico de dock station e adaptador USB de rede emprestado. O
compartilhado depende do conjunto todo e é tratado em atlas/sophos.py.
"""
import re

_HEX = re.compile(r"[^0-9A-F]")

# Prefixos (OUI) de placas virtuais e de VPN.
VIRTUAL_PREFIXES = (
    "00:05:69", "00:0C:29", "00:1C:14", "00:50:56",  # VMware
    "00:15:5D",  # Hyper-V
    "08:00:27", "0A:00:27",  # VirtualBox
    "00:03:FF",  # Virtual PC
    "00:1C:42",  # Parallels
    "00:16:3E",  # Xen
    "52:54:00",  # QEMU/KVM
    "00:FF",  # TAP-Windows (OpenVPN) e afins
    "02:00:4C",  # Loopback da Microsoft
    "00:09:0F",  # Fortinet (FortiClient)
    "00:A0:C6:00:00",  # adaptadores de modem
)
INVALID = {"000000000000", "FFFFFFFFFFFF"}


def normalize_mac(value) -> str | None:
    """"aa-bb-cc-dd-ee-ff" / "aabb.ccdd.eeff" -> "AA:BB:CC:DD:EE:FF"; None se não for MAC."""
    digits = _HEX.sub("", str(value or "").upper())
    if len(digits) != 12 or digits in INVALID:
        return None
    return ":".join(digits[i : i + 2] for i in range(0, 12, 2))


def is_virtual_mac(mac: str) -> bool:
    """Placa virtual/VPN ou MAC administrado localmente (2º bit do 1º byte ligado)."""
    if any(mac.startswith(prefix) for prefix in VIRTUAL_PREFIXES):
        return True
    return bool(int(mac[:2], 16) & 0x02)


def macs_from(record, max_depth: int = 3) -> list[str]:
    """MACs normalizados de um registro de API (dict): campos chamados mac/macAddress(es),
    também dentro de listas como `adapters[]`. Sem repetição, na ordem em que aparecem."""
    found: list[str] = []

    def add(value):
        mac = normalize_mac(value)
        if mac and mac not in found:
            found.append(mac)

    def walk(node, depth):
        if depth > max_depth:
            return
        if isinstance(node, dict):
            for key, value in node.items():
                plain = key.replace("_", "").lower()
                if plain in ("mac", "macaddress", "macaddresses", "physicaladdress"):
                    for item in value if isinstance(value, list) else [value]:
                        if isinstance(item, str):
                            for part in re.split(r"[,;\s]+", item):
                                add(part)
                elif isinstance(value, (dict, list)):
                    walk(value, depth + 1)
        elif isinstance(node, list):
            for item in node:
                walk(item, depth + 1)

    walk(record, 0)
    return found


def split_macs(text: str | None) -> list[str]:
    return [m for m in (text or "").split(",") if m]

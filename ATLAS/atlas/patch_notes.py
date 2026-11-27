"""Novidades (patch notes): implementações implantadas -> rascunho -> revisão -> publicação.

Fluxo:
1. O pacote de instalação traz CHANGELOG_PACOTE.json (installer/build_package.ps1) com os
   commits desde o pacote anterior. Na subida do app (ou `flask patchnotes-importar`), eles
   viram `patch_note_implementations` (idempotente pelo hash; implantado em = data da importação).
2. O rascunho (agenda em Configurações > Patch notes, ou o botão "Gerar rascunho") seleciona
   as implementações do período, aplica telas e palavras-chave e passa pelo FILTRO DE ENVIO:
   para a IA só vai o estritamente necessário para escrever o texto — linhas "Obra:" (escritas
   em linguagem de usuário), o assunto e alguns tópicos do commit já limpos, e o nome amigável
   das telas. Endereços, IPs, caminhos, nomes de servidor, contas de serviço, APIs, tokens,
   chaves, nomes de arquivo e trechos de código são removidos; a linha que ainda parecer
   técnica é descartada inteira. O conteúdo exato enviado fica em `sent_payload`.
3. Sem IA (sem chave, cota, erro), o rascunho sai do modelo fixo a partir das linhas "Obra:".
4. Emojis nunca: regra fixa no prompt, limpeza da resposta, do modelo fixo, da edição, da
   publicação e do aviso no Teams.
5. Publicar -> aviso no Teams pelo webhook do Power Automate (bloqueado em modo de teste).

Convenção de commit: linhas no fim da mensagem `Obra: <texto para o usuário de obra>`
(e futuramente `Sede: ...`) para o que muda algo visível àquele perfil.
"""
import json
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import requests
from flask import current_app, url_for
from markupsafe import Markup, escape

from atlas.config import BASE_DIR, INSTANCE_DIR, is_test_mode
from atlas.extensions import db
from atlas.models import (
    EmailAccount,
    EmailLog,
    PatchNoteConfig,
    PatchNoteEdition,
    PatchNoteImplementation,
    PatchNoteItem,
    PatchNoteLog,
    PatchNoteRead,
    User,
)
from atlas.security import decrypt_secret
from atlas.timezone import brasilia_day_start_utc, now_brasilia, today_brasilia

CHANGELOG_FILE = os.path.join(BASE_DIR, "CHANGELOG_PACOTE.json")
IMAGES_DIR = os.path.join(INSTANCE_DIR, "patch_notes")
SCHEDULED = "agendamento"
TEST_MODE_TEAMS_MESSAGE = "ATLAS em modo de teste: envio do aviso ao Teams desabilitado."
READ_PREF_KEY = "novidades.ultima_leitura"

DEFAULT_MODEL = "gemini-2.5-flash"
MODEL_SUGGESTIONS = ("gemini-2.5-flash", "gemini-2.5-flash-lite")

DEFAULT_STYLE = (
    "Tom bem-humorado e leve, mas profissional: é uma empresa e gestores acompanham o desenvolvimento. "
    "Frases curtas. Foco no que a pessoa pode fazer agora no ATLAS e em como isso ajuda o dia a dia da obra. "
    "Sem nomes técnicos, sem gírias."
)

# Regras fixas do prompt (não dependem das instruções de estilo editáveis).
FIXED_RULES = (
    "Você escreve as Novidades semanais do ATLAS, sistema interno de TI da empresa, para os usuários "
    "das obras. Escreva em português do Brasil.\n"
    "Regras obrigatórias:\n"
    "- Nunca use emojis, emoticons ou símbolos decorativos.\n"
    "- Use só as informações recebidas; não invente telas, botões nem funcionalidades.\n"
    "- Não cite nomes técnicos, códigos, arquivos, sistemas internos, endereços, servidores nem pessoas.\n"
    "- Cada item explica o que mudou, onde fica (tela) e o que a pessoa pode fazer agora, em 2 a 4 frases curtas.\n"
    "- Junte implementações sobre o mesmo assunto em um item só. Ignore o que não muda nada para o usuário.\n"
    "- Texto dos itens em markdown simples (negrito e listas, no máximo).\n"
    "- Em imagem_sugerida, descreva em uma frase a captura de tela que ilustraria o item, no formato "
    "\"[Imagem sugerida: ...]\".\n"
    "- Título da edição curto (até 8 palavras); introdução com 1 ou 2 frases."
)

RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "titulo": {"type": "STRING"},
        "introducao": {"type": "STRING"},
        "itens": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "titulo": {"type": "STRING"},
                    "texto": {"type": "STRING"},
                    "tela": {"type": "STRING"},
                    "imagem_sugerida": {"type": "STRING"},
                },
                "required": ["titulo", "texto"],
            },
        },
    },
    "required": ["titulo", "introducao", "itens"],
}


# --- configuração --------------------------------------------------------------------------


def get_config() -> PatchNoteConfig:
    cfg = db.session.get(PatchNoteConfig, 1)
    if cfg is None:
        cfg = PatchNoteConfig(id=1, frequency=PatchNoteConfig.FREQ_WEEKLY, week_day=4, send_time="09:00",
                              model=DEFAULT_MODEL, style_instructions=DEFAULT_STYLE)
        db.session.add(cfg)
        db.session.commit()
    return cfg


def _json_list(text: str | None) -> list:
    try:
        value = json.loads(text or "[]")
    except ValueError:
        return []
    return value if isinstance(value, list) else []


def _json_dict(text: str | None) -> dict:
    try:
        value = json.loads(text or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def keyword_list(text: str | None) -> list[str]:
    return [k.strip().lower() for k in re.split(r"[\n;,]", text or "") if k.strip()]


def api_key(cfg: PatchNoteConfig) -> str:
    try:
        return decrypt_secret(cfg.api_key_encrypted or "")
    except Exception:  # chave cifrada com outro secret.key
        return ""


def webhook_url(cfg: PatchNoteConfig) -> str:
    try:
        return decrypt_secret(cfg.webhook_url_encrypted or "")
    except Exception:
        return ""


def log_action(action: str, performed_by: str, detail: str = "", edition_id: int | None = None,
               status: str = "ok", commit: bool = True) -> None:
    db.session.add(PatchNoteLog(action=action, performed_by=(performed_by or "—")[:80], detail=detail or None,
                                edition_id=edition_id, status=status))
    if commit:
        db.session.commit()


# --- telas do perfil Obra ------------------------------------------------------------------

ALL_SCREENS = "todas"  # tela "virtual": arquivos comuns a todas as telas (layout, tabelas, scripts)
# Nome amigável das telas que não estão no catálogo de módulos (atlas/catalog.py).
_EXTRA_SCREEN_LABELS = {
    "auth": "Login e senha",
    "dashboard": "Início",
    "novidades": "Novidades",
    ALL_SCREENS: "Todas as telas (recursos comuns)",
}
# Arquivos que pertencem a uma tela sem ter o nome do blueprint (padrão do mapa prefixo -> tela).
_EXTRA_PREFIXES = {
    "atlas/inicio_obra.py": "dashboard",
    "atlas/templates/inicio_obra": "dashboard",
    "atlas/devolucoes.py": "devolucao",
    "atlas/templates/_devolucao": "devolucao",
    "atlas/unlock_requests.py": "desbloqueio",
    "atlas/auth.py": "auth",
    "atlas/entra_login.py": "auth",
    "atlas/templates/login": "auth",
    "atlas/templates/change_password": "auth",
    "atlas/patch_notes.py": "novidades",
    # Comuns a todas as telas (inclusive as da obra): mudança aqui aparece para a obra também.
    "atlas/templates/base.html": ALL_SCREENS,
    "atlas/templates/_ui.html": ALL_SCREENS,
    "atlas/templates/_listagem.html": ALL_SCREENS,
    "atlas/static/adminlte/js/atlas": ALL_SCREENS,
}


def screen_catalog() -> list[dict]:
    """Telas do perfil Obra (OBRA_ENDPOINTS agrupado por blueprint), com nome amigável."""
    from atlas.catalog import TOOL_CATEGORIES
    from atlas.obras import OBRA_ENDPOINTS

    labels = {m.id: m.label for c in TOOL_CATEGORIES for m in c.modules}
    section = {m.id: c.label for c in TOOL_CATEGORIES for m in c.modules}
    groups: dict[str, list[str]] = {}
    for endpoint in sorted(OBRA_ENDPOINTS):
        blueprint = endpoint.split(".", 1)[0]
        if blueprint == "static":
            continue
        groups.setdefault(blueprint, []).append(endpoint)
    screens = []
    for blueprint, endpoints in groups.items():
        if blueprint in labels:
            label = f"{section[blueprint]} > {labels[blueprint]}"
        else:
            label = _EXTRA_SCREEN_LABELS.get(blueprint, blueprint)
        screens.append({"key": blueprint, "label": label, "endpoints": endpoints})
    screens.append({"key": ALL_SCREENS, "label": _EXTRA_SCREEN_LABELS[ALL_SCREENS], "endpoints": []})
    return sorted(screens, key=lambda s: s["label"].casefold())


def default_prefixes() -> dict[str, str]:
    prefixes = {}
    for screen in screen_catalog():
        key = screen["key"]
        prefixes[f"atlas/blueprints/{key}.py"] = key
        prefixes[f"atlas/templates/{key}"] = key
    prefixes.update(_EXTRA_PREFIXES)
    return dict(sorted(prefixes.items()))


def prefix_map(cfg: PatchNoteConfig) -> dict[str, str]:
    custom = _json_dict(cfg.file_prefixes)
    return custom if custom else default_prefixes()


def enabled_screens(cfg: PatchNoteConfig) -> dict[str, str]:
    excluded = set(_json_list(cfg.excluded_screens))
    return {s["key"]: s["label"] for s in screen_catalog() if s["key"] not in excluded}


def _normalize_path(path: str) -> str:
    path = (path or "").replace("\\", "/").lstrip("./")
    return path[len("ATLAS/"):] if path.startswith("ATLAS/") else path


def screens_for_files(files: list[str], prefixes: dict[str, str]) -> set[str]:
    found = set()
    for raw in files:
        path = _normalize_path(raw)
        for prefix, screen in prefixes.items():
            if path.startswith(_normalize_path(prefix)):
                found.add(screen)
    return found


# --- importação do CHANGELOG_PACOTE.json ---------------------------------------------------


def _parse_dt(value) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = (dt - dt.utcoffset()).replace(tzinfo=None)  # UTC, como o resto do banco
    return dt


def import_changelog(path: str, performed_by: str = "ATLAS (pacote)") -> tuple[int, int]:
    """Importa um CHANGELOG_PACOTE.json. Devolve (novas, já existentes). Idempotente pelo hash."""
    with open(path, encoding="utf-8-sig") as f:
        data = json.load(f)
    commits = data.get("commits") or []
    version = str(data.get("pacote") or "")[:60] or None
    docs = data.get("documentacao") or {}
    docs_text = "\n\n".join(f"== {name} ==\n{diff}" for name, diff in docs.items() if diff) or None
    now = datetime.utcnow()
    new = existing = 0
    newest_new = None
    for commit in commits:
        commit_hash = str(commit.get("hash") or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{7,40}", commit_hash):
            continue
        if db.session.get(PatchNoteImplementation, commit_hash) is not None:
            existing += 1
            continue
        impl = PatchNoteImplementation(
            hash=commit_hash,
            committed_at=_parse_dt(commit.get("data")),
            author=str(commit.get("autor") or "")[:200] or None,
            subject=str(commit.get("assunto") or "")[:500],
            body=str(commit.get("corpo") or "") or None,
            files=json.dumps([str(f) for f in (commit.get("arquivos") or [])], ensure_ascii=False),
            package_version=version,
            deployed_at=now,
        )
        db.session.add(impl)
        new += 1
        if newest_new is None or (impl.committed_at and (newest_new.committed_at or datetime.min) < impl.committed_at):
            newest_new = impl
    if newest_new is not None and docs_text:
        newest_new.docs_diff = docs_text[:50000]
    if new:
        log_action("importacao", performed_by, f"{new} implementação(ões) do pacote {version or '—'}"
                   + (f"; {existing} já importada(s)" if existing else ""), commit=False)
    db.session.commit()
    return new, existing


def enabled() -> bool:
    """Novidades descontinuadas: só funcionam com ATLAS_NOVIDADES=1 (config.NOVIDADES_ATIVAS)."""
    return bool(current_app.config.get("NOVIDADES_ATIVAS"))


def import_package_changelog() -> None:
    """Na subida do app: importa o CHANGELOG_PACOTE.json do pacote instalado, se houver."""
    if not enabled() or not os.path.exists(CHANGELOG_FILE):
        return
    try:
        import_changelog(CHANGELOG_FILE)
    except Exception:  # arquivo inválido não pode impedir o ATLAS de subir
        db.session.rollback()
        current_app.logger.exception("Falha ao importar %s", CHANGELOG_FILE)


# --- filtro de envio -----------------------------------------------------------------------

_EMOJI_RE = re.compile(
    "["
    "\U0001F000-\U0001FAFF"  # pictogramas, emoticons, transporte, símbolos suplementares
    "\U0001F1E6-\U0001F1FF"  # bandeiras
    "\u2600-\u27BF"  # símbolos diversos e dingbats
    "\u2B00-\u2BFF"  # estrelas, setas decorativas
    "\u2300-\u23FF"  # relógios, ampulhetas etc.
    "\uFE0F\uFE0E\u200D\u20E3"  # seletores de variação, junção, tecla
    "]+"
)
_EMOTICON_RE = re.compile(r"(?<![\w:])[:;=]-?[)(DPpOo3|\]\[](?![\w])")


def strip_emojis(text: str | None) -> str:
    if not text:
        return text or ""
    cleaned = _EMOJI_RE.sub("", text)
    cleaned = _EMOTICON_RE.sub("", cleaned)
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip() if cleaned != text else text


def has_emojis(text: str | None) -> bool:
    return bool(text) and strip_emojis(text) != text


# Removidos do texto (o resto da linha continua, se ainda fizer sentido).
_REDACT_PATTERNS = [
    re.compile(r"`[^`]*`"),  # trechos de código
    re.compile(r"\b(?:https?|ftp|file)://\S+", re.I),  # URLs
    re.compile(r"\bwww\.\S+", re.I),
    re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"),  # e-mails
    re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b"),  # IPv4
    re.compile(r"\b(?:[0-9a-f]{1,4}:){3,7}[0-9a-f]{1,4}\b", re.I),  # IPv6
    re.compile(r"\\\\[^\s]+"),  # caminhos UNC
    re.compile(r"\b[A-Za-z]:[\\/][^\s]*"),  # caminhos locais (C:\...)
    re.compile(r"(?:^|(?<=\s))(?:~|\.{1,2})?/[\w.\-/{}<>]+"),  # caminhos tipo /v3/x/y
    re.compile(r"\b[\w\-]+(?:[\\/][\w\-.]+)+"),  # pasta/arquivo
    re.compile(r"\b[\w\-]+\.(?:py|html?|js|css|ps1|bat|cmd|json|md|txt|db|sql|xlsx?|csv|pdf|exe|zip|env|key|ini|cfg|yml|yaml|log)\b", re.I),
    re.compile(r"\bsvc[\-._]\w+", re.I),  # contas de serviço
    re.compile(r"\bsrv[\w\-]*", re.I),  # nomes de servidor
    re.compile(r"\b[\w\-]+(?:\.[\w\-]+)*\.(?:local|lan|corp|intra|internal|com|br|net|org|io)\b", re.I),  # hosts/domínios
    re.compile(r"\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b"),  # variáveis de ambiente / constantes
    re.compile(r"\b\w+_\w+\b"),  # snake_case (funções, colunas, tabelas)
    re.compile(r"\b\w+(?:\.\w+)+\(?\)?"),  # modulo.funcao(), objeto.atributo
    re.compile(r"\b\w+\(\)"),  # chamadas
    re.compile(r"\b[a-z]+[A-Z]\w*\b"),  # camelCase
    re.compile(r"\b[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+){2,}\b"),  # PascalCase longo (classes)
    re.compile(r"\b[0-9a-f]{7,40}\b"),  # hashes de commit
    re.compile(r"\b[A-Za-z0-9+/=_\-]{24,}\b"),  # tokens/chaves
    re.compile(r"(?:GET|POST|PUT|PATCH|DELETE)\s+\S+"),  # chamadas HTTP
    re.compile(r"\bHTTP\s*\d{3}\b", re.I),
    re.compile(r"\bporta\s+\d+\b", re.I),
    re.compile(r":\d{2,5}\b"),
]
# Linha descartada inteira se mencionar qualquer um destes assuntos.
_SENSITIVE_WORDS = re.compile(
    r"\b(?:api|apis|endpoint|webhook|token|tokens|chave|chaves|senha|senhas|secret|segredo|credencia\w*|"
    r"password|jws|oauth|tenant|client|servidor|servidores|server|ip|ips|dns|firewall|iis|nssm|waitress|"
    r"sql|query|banco de dados|migra\w*|script|scripts|tarefa agendada|commit|deploy|"
    r"instalador|pacote|backup|certificado|cifra\w*|criptogra\w*|hash|regex|json|csv interno|log|logs)\b",
    re.I,
)
# Sobras que denunciam código depois da limpeza.
# ">" só conta como código grudado em algo ("->", "a>b"); entre espaços é caminho de menu
# ("Configurações > Notificações"), que é texto de usuário.
_CODE_RESIDUE = re.compile(r"[{}<=\[\]|\\$#@]|->|=>|::|\(\s*\)|(?<!\s)>|>(?!\s)")


@dataclass
class FilteredLine:
    text: str
    dropped: bool = False


def sanitize_line(text: str, max_len: int = 240) -> str | None:
    """Uma linha pronta para ir à IA, ou None se não der para mandar com segurança."""
    if not text:
        return None
    line = strip_emojis(str(text)).strip()
    line = re.sub(r"^[\-*+•]\s*", "", line)
    if not line or _SENSITIVE_WORDS.search(line):
        return None
    original_words = len(line.split())
    # Parêntese com algo técnico dentro sai inteiro (ex.: "(tabela x_y, arquivo z.py)").
    line = re.sub(r"\([^()]*\)", lambda m: " " if any(p.search(m.group(0)[1:-1]) for p in _REDACT_PATTERNS) else m.group(0), line)
    original_words = min(original_words, len(line.split())) or original_words
    for pattern in _REDACT_PATTERNS:
        line = pattern.sub(" ", line)
    line = re.sub(r"\(\s*[,;]?\s*\)", " ", line)
    line = re.sub(r"\s+([,.;:!?])", r"\1", line)
    line = re.sub(r"([,;:])(?:\s*[,;:])+", r"\1", line)
    line = re.sub(r"\s{2,}", " ", line).strip(" ,;:-")
    # Preposição solta no fim (sobrou de "... em arquivo.py").
    line = re.sub(r"\s+(?:em|de|do|da|dos|das|no|na|nos|nas|com|para|por|pelo|pela|via|e|ou)$", "", line, flags=re.I).strip(" ,;:-")
    if not line or _CODE_RESIDUE.search(line):
        return None
    words = len(line.split())
    # Perdeu muita coisa na limpeza: o que sobrou provavelmente não faz sentido sozinho.
    if words < 3 or words < original_words * 0.6:
        return None
    return line[:max_len].rstrip()


def audience_tag(audience: str) -> str:
    return {"obra": "Obra", "sede": "Sede"}.get(audience, audience.capitalize())


def user_lines(body: str | None, audience: str) -> list[str]:
    """Linhas `Obra: ...` (ou `Sede: ...`) do commit, em linguagem de usuário."""
    tag = audience_tag(audience).lower()
    lines = []
    for raw in (body or "").splitlines():
        match = re.match(r"^\s*([A-Za-zÀ-ú]+)\s*:\s*(.+)$", raw)
        if match and match.group(1).lower() == tag:
            lines.append(match.group(2).strip())
    return lines


def _body_topics(body: str | None, audience: str) -> list[str]:
    topics = []
    tags = {"obra", "sede", "co-authored-by", "signed-off-by"}
    for raw in (body or "").splitlines():
        stripped = raw.strip()
        if not stripped or re.match(r"^\s*([A-Za-zÀ-ú\-]+)\s*:", stripped) and \
                stripped.split(":", 1)[0].strip().lower() in tags:
            continue
        if stripped.startswith(("-", "*", "•")):
            topics.append(stripped)
        elif topics and raw.startswith((" ", "\t")):
            topics[-1] += " " + stripped  # continuação do tópico anterior
    return topics


@dataclass
class Selection:
    implementation: PatchNoteImplementation
    screens: list[str]  # nomes amigáveis
    obra_lines: list[str]
    reason: str


@dataclass
class Draft:
    title: str
    intro: str
    items: list[dict] = field(default_factory=list)  # titulo, texto, tela, imagem_sugerida


def period_for(cfg: PatchNoteConfig, end: date | None = None) -> tuple[date, date]:
    end = end or today_brasilia()
    days = max(1, min(cfg.period_days or 7, 90))
    return end - timedelta(days=days - 1), end


def _published_hashes(audience: str) -> set[str]:
    hashes = set()
    for edition in PatchNoteEdition.query.filter_by(audience=audience, status=PatchNoteEdition.STATUS_PUBLISHED):
        hashes.update(_json_list(edition.implementation_hashes))
    return hashes


def select_implementations(cfg: PatchNoteConfig, start: date, end: date, audience: str) -> list[Selection]:
    """Implementações do período que interessam ao público (já publicadas ficam de fora)."""
    rows = (PatchNoteImplementation.query
            .filter(PatchNoteImplementation.deployed_at >= brasilia_day_start_utc(start),
                    PatchNoteImplementation.deployed_at < brasilia_day_start_utc(end + timedelta(days=1)))
            .order_by(PatchNoteImplementation.committed_at.asc()).all())
    published = _published_hashes(audience)
    screens = enabled_screens(cfg)
    prefixes = prefix_map(cfg)
    include = keyword_list(cfg.include_keywords)
    ignore = keyword_list(cfg.ignore_keywords)
    selected = []
    for impl in rows:
        if impl.hash in published:
            continue
        lines = user_lines(impl.body, audience)
        text = f"{impl.subject}\n{impl.body or ''}".lower()
        touched = screens_for_files(_json_list(impl.files), prefixes)
        labels = [screens[s] for s in sorted(touched) if s in screens]
        if lines:
            reason = f"linhas \"{audience_tag(audience)}:\""
        elif any(k in text for k in include):
            reason = "palavra-chave para incluir"
        elif any(k in impl.subject.lower() for k in ignore):
            continue
        elif labels:
            reason = "altera telas consideradas"
        else:
            continue
        selected.append(Selection(impl, labels, lines, reason))
    return selected


MAX_TOPICS = 4
_ALL_SCREENS_WORDS = ("todas as telas", "todas as tabelas", "todas as listas", "todas as páginas")


def _screen_words(labels: list[str]) -> set[str]:
    """Palavras que identificam as telas (último trecho do nome amigável: "Solicitar Devolução")."""
    words = set()
    for label in labels:
        for word in re.findall(r"[A-Za-zÀ-ú]+", label.split(">")[-1].split("(")[0]):
            if len(word) >= 5:
                words.add(word.casefold())
    return words


def _ranked_topics(sel: Selection) -> list[str]:
    """Tópicos limpos, primeiro os que falam das telas consideradas (um commit costuma misturar
    obra e sede, e só cabem MAX_TOPICS)."""
    words = _screen_words([l for l in sel.screens if l != _EXTRA_SCREEN_LABELS[ALL_SCREENS]])
    common = _EXTRA_SCREEN_LABELS[ALL_SCREENS] in sel.screens
    topics = [t for t in (sanitize_line(x) for x in _body_topics(sel.implementation.body, "obra")) if t]

    def relevant(topic: str) -> bool:
        low = topic.casefold()
        return any(w in low for w in words) or (common and any(w in low for w in _ALL_SCREENS_WORDS))

    return sorted(topics, key=lambda t: not relevant(t))  # sorted é estável: mantém a ordem do commit


def build_payload(selections: list[Selection]) -> list[dict]:
    """O que vai para a IA: só texto de usuário já limpo. Implementação sem nada aproveitável
    fica de fora."""
    payload = []
    for sel in selections:
        lines = [l for l in (sanitize_line(x) for x in sel.obra_lines) if l]
        subject = sanitize_line(sel.implementation.subject, 160)
        topics = [] if lines else _ranked_topics(sel)[:MAX_TOPICS]
        if not (lines or subject or topics):
            continue
        entry = {"telas": sel.screens}
        if lines:
            entry["para_o_usuario"] = lines
        if subject:
            entry["resumo"] = subject
        if topics:
            entry["detalhes"] = topics
        payload.append(entry)
    return payload


def build_prompt(cfg: PatchNoteConfig, payload: list[dict], start: date, end: date) -> tuple[str, str]:
    """(instrução de sistema, mensagem do usuário) — exatamente o que vai para a IA."""
    style = (cfg.style_instructions or DEFAULT_STYLE).strip()
    system = f"{FIXED_RULES}\n\nEstilo definido pela equipe:\n{style}"
    user = (
        f"Período: {start.strftime('%d/%m/%Y')} a {end.strftime('%d/%m/%Y')}.\n"
        "Implementações (\"para_o_usuario\" tem prioridade: são frases escritas para quem usa o sistema):\n"
        + json.dumps(payload, ensure_ascii=False, indent=1)
    )
    return system, user


# --- rascunho ------------------------------------------------------------------------------


def _clean_draft(data: dict) -> Draft:
    def text(value, limit):
        return strip_emojis(str(value or "")).strip()[:limit]

    items = []
    for raw in data.get("itens") or []:
        if not isinstance(raw, dict):
            continue
        title, body = text(raw.get("titulo"), 200), text(raw.get("texto"), 4000)
        if not (title or body):
            continue
        hint = text(raw.get("imagem_sugerida"), 500)
        if hint and not hint.startswith("["):
            hint = f"[Imagem sugerida: {hint}]"
        items.append({"titulo": title, "texto": body, "tela": text(raw.get("tela"), 120), "imagem_sugerida": hint})
    return Draft(text(data.get("titulo"), 200) or "Novidades do ATLAS", text(data.get("introducao"), 2000), items)


def fallback_draft(selections: list[Selection], start: date, end: date) -> Draft:
    """Modelo fixo, sem IA: um item por linha "Obra:" (tópico limpo se o commit não tiver)."""
    items = []
    for sel in selections:
        lines = [strip_emojis(l) for l in sel.obra_lines if l.strip()]
        if not lines:
            subject = sanitize_line(sel.implementation.subject, 160)
            lines = [subject] if subject else []
        screen = ", ".join(sel.screens)
        for line in lines:
            sentence = line.rstrip(".") + "."
            title = " ".join(line.split()[:8]).rstrip(".,;:")
            items.append({"titulo": title, "texto": sentence, "tela": screen,
                          "imagem_sugerida": f"[Imagem sugerida: tela {screen or 'correspondente'} mostrando a novidade]"})
    intro = (f"Confira o que mudou no ATLAS entre {start.strftime('%d/%m')} e {end.strftime('%d/%m')}. "
             "Cada item mostra onde encontrar a novidade.")
    return Draft(f"Novidades de {end.strftime('%d/%m/%Y')}", intro, items)


def current_draft(audience: str) -> PatchNoteEdition | None:
    return (PatchNoteEdition.query.filter_by(audience=audience, status=PatchNoteEdition.STATUS_DRAFT)
            .order_by(PatchNoteEdition.id.desc()).first())


@dataclass
class GenerateResult:
    ok: bool
    message: str
    edition: PatchNoteEdition | None = None
    needs_confirm: bool = False


def generate_draft(audience: str, performed_by: str, replace_edited: bool = False,
                   scheduled: bool = False, end: date | None = None) -> GenerateResult:
    """Gera (ou regera) o rascunho do público. Rascunho editado à mão só é substituído com
    `replace_edited` (confirmação do editor)."""
    from atlas import patch_notes_ai

    cfg = get_config()
    existing = current_draft(audience)
    if existing is not None and existing.edited and not replace_edited:
        return GenerateResult(False, "O rascunho atual tem edições manuais. Confirme para substituí-lo.", existing, True)
    start, end = period_for(cfg, end)
    selections = select_implementations(cfg, start, end, audience)
    if not selections:
        return GenerateResult(False, f"Nenhuma implementação para o público {audience_tag(audience)} no período "
                                     f"{start.strftime('%d/%m')} a {end.strftime('%d/%m/%Y')}.")
    payload = build_payload(selections)
    system, user = build_prompt(cfg, payload, start, end)
    sent = None
    warning = None
    origin = PatchNoteEdition.ORIGIN_AI
    draft = None
    if not payload:
        warning = "Nada das implementações do período pôde ser enviado à IA com segurança (filtro de envio)."
    elif not api_key(cfg):
        warning = "Sem chave de API configurada (Configurações > Patch notes)."
    else:
        sent = json.dumps({"provedor": cfg.provider, "modelo": cfg.model, "instrucoes": system, "mensagem": user},
                          ensure_ascii=False, indent=1)
        try:
            draft = _clean_draft(patch_notes_ai.generate(cfg, system, user, RESPONSE_SCHEMA))
            if not draft.items:
                warning, draft = "A IA não devolveu nenhum item.", None
        except patch_notes_ai.ProviderError as exc:
            warning = str(exc)
    if draft is None:
        origin = PatchNoteEdition.ORIGIN_FALLBACK
        draft = fallback_draft(selections, start, end)
        warning = (f"Rascunho montado pelo modelo fixo, sem IA: {warning} "
                   "Revise e complete os textos antes de publicar.")

    edition = existing or PatchNoteEdition(audience=audience, status=PatchNoteEdition.STATUS_DRAFT)
    if existing is not None:
        for item in list(existing.items):
            remove_item_images(item)
        existing.items.clear()
    edition.period_start, edition.period_end = start, end
    edition.title, edition.intro = draft.title, draft.intro
    edition.origin, edition.warning, edition.sent_payload = origin, warning, sent
    edition.implementation_hashes = json.dumps([s.implementation.hash for s in selections])
    edition.edited = False
    edition.generated_at, edition.generated_by = datetime.utcnow(), performed_by[:80]
    edition.updated_at, edition.updated_by = None, None
    for position, data in enumerate(draft.items):
        edition.items.append(PatchNoteItem(position=position, title=data["titulo"], body=data["texto"],
                                           screen=data.get("tela") or None, image_hint=data.get("imagem_sugerida") or None))
    if existing is None:
        db.session.add(edition)
    db.session.flush()
    detail = (f"{len(selections)} implementação(ões), {len(draft.items)} item(ns), "
              f"{PatchNoteEdition.ORIGIN_LABELS[origin].lower()}")
    if origin == PatchNoteEdition.ORIGIN_FALLBACK and sent is not None:
        log_action("falha_ia", performed_by, warning, edition.id, status="erro", commit=False)
    log_action("gerado_auto" if scheduled else "gerado", performed_by, detail, edition.id, commit=False)
    db.session.commit()
    return GenerateResult(True, f"Rascunho gerado ({detail}).", edition)


# --- edição e publicação --------------------------------------------------------------------


def clean_edition_emojis(edition: PatchNoteEdition) -> int:
    """Remove emojis de tudo o que é publicado. Devolve quantos campos mudaram."""
    changed = 0
    for obj, attrs in [(edition, ("title", "intro")), *[(i, ("title", "body")) for i in edition.items]]:
        for attr in attrs:
            value = getattr(obj, attr)
            if has_emojis(value):
                setattr(obj, attr, strip_emojis(value))
                changed += 1
    return changed


def remove_item_images(item: PatchNoteItem) -> None:
    for image in list(item.images):
        path = os.path.join(IMAGES_DIR, image.filename)
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass


def reader_users():
    """Quem lê as Novidades: todos os usuários ativos e aprovados (obra, sede e administradores).
    O público da edição (obra) só define o foco do conteúdo, não quem pode ver."""
    return (User.query.filter(User.active.is_(True), User.access_status == User.ACCESS_APPROVED)
            .order_by(User.first_name, User.last_name, User.username).all())


def recipients(audience: str | None = None) -> tuple[list[str], list[User]]:
    """(e-mails que recebem o aviso, usuários sem e-mail). O aviso vai para todos os leitores."""
    users = reader_users()
    return [u.email for u in users if u.email], [u for u in users if not u.email]


def edition_url(edition: PatchNoteEdition) -> str:
    base = current_app.config["BASE_URL"].rstrip("/")
    return base + url_for("novidades.edicao", edition_id=edition.id)


def _plain(markdown_text: str, limit: int = 400) -> str:
    text = re.sub(r"[*_`#>]+", "", markdown_text or "")
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\s+", " ", strip_emojis(text)).strip()
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def teams_payload(edition: PatchNoteEdition) -> dict:
    to, _ = recipients(edition.audience)
    return {
        "titulo": strip_emojis(edition.title),
        "periodo_inicio": edition.period_start.isoformat(),
        "periodo_fim": edition.period_end.isoformat(),
        "resumo": _plain(edition.intro) or "; ".join(strip_emojis(i.title) for i in edition.enabled_items)[:400],
        "url": edition_url(edition),
        "destinatarios": to,
    }


def post_webhook(url: str, payload: dict) -> tuple[bool, str]:
    try:
        response = requests.post(url, json=payload, timeout=30)
    except requests.RequestException as exc:
        return False, f"sem resposta do Power Automate ({exc.__class__.__name__})"
    if 200 <= response.status_code < 300:
        return True, f"aceito pelo Power Automate (HTTP {response.status_code})"
    return False, f"o Power Automate respondeu HTTP {response.status_code}"


def send_notice(edition: PatchNoteEdition, performed_by: str) -> tuple[bool, str]:
    """Aviso no Teams. Falha não desfaz a publicação (fica "Reenviar aviso")."""
    cfg = get_config()
    payload = teams_payload(edition)
    edition.notice_recipients = len(payload["destinatarios"])
    if is_test_mode():
        ok, message, status, action = False, TEST_MODE_TEAMS_MESSAGE, "bloqueado", "aviso_bloqueado"
    elif not webhook_url(cfg):
        ok, message, status, action = False, "webhook do Power Automate não configurado", "erro", "aviso_erro"
    elif not payload["destinatarios"]:
        ok, message, status, action = False, "nenhum usuário ativo com e-mail", "erro", "aviso_erro"
    else:
        ok, message = post_webhook(webhook_url(cfg), payload)
        status, action = ("ok", "aviso_ok") if ok else ("erro", "aviso_erro")
        if ok:
            message = f"{len(payload['destinatarios'])} destinatário(s); {message}"
    edition.notice_status, edition.notice_message = status, message
    edition.notice_sent_at = datetime.utcnow()
    log_action(action, performed_by, message, edition.id, status="ok" if ok else "erro", commit=False)
    db.session.commit()
    return ok, message


def publish(edition: PatchNoteEdition, performed_by: str) -> tuple[int, bool, str]:
    """Publica o rascunho. Devolve (emojis removidos, aviso ok, mensagem do aviso)."""
    removed = clean_edition_emojis(edition)
    if removed:
        log_action("emojis_removidos", performed_by, f"{removed} campo(s) na publicação", edition.id, commit=False)
    edition.status = PatchNoteEdition.STATUS_PUBLISHED
    edition.published_at, edition.published_by = datetime.utcnow(), performed_by[:80]
    log_action("publicado", performed_by, f"{len(edition.enabled_items)} item(ns), foco {audience_tag(edition.audience)}",
               edition.id, commit=False)
    db.session.commit()
    ok, message = send_notice(edition, performed_by)
    return removed, ok, message


# --- leitura --------------------------------------------------------------------------------


def published_for(user):
    """Todas as edições publicadas: todo usuário logado lê as Novidades, qualquer que seja o perfil."""
    return (PatchNoteEdition.query.filter(PatchNoteEdition.status == PatchNoteEdition.STATUS_PUBLISHED)
            .order_by(PatchNoteEdition.published_at.desc()).all())


def shows_megaphone(user) -> bool:
    return bool(enabled() and user and user.is_authenticated)


def unread_count(user) -> int:
    """Edições publicadas depois da última leitura do usuário (preferência novidades.ultima_leitura)."""
    from atlas.preferencias import get_pref

    if not shows_megaphone(user):
        return 0
    last = get_pref(user.id, READ_PREF_KEY)
    query = PatchNoteEdition.query.filter(PatchNoteEdition.status == PatchNoteEdition.STATUS_PUBLISHED)
    if last:
        try:
            query = query.filter(PatchNoteEdition.published_at > datetime.fromisoformat(last))
        except ValueError:
            pass
    return query.count()


def pending_drafts_count(user) -> int:
    if not (enabled() and user and user.is_authenticated and user.has_permission("patch_notes")):
        return 0
    return PatchNoteEdition.query.filter_by(status=PatchNoteEdition.STATUS_DRAFT).count()


def mark_opened(user, editions) -> None:
    """Registra a abertura das edições exibidas e guarda a última leitura (badge do megafone)."""
    from atlas.preferencias import set_pref

    now = datetime.utcnow()
    for edition in editions:
        read = PatchNoteRead.query.filter_by(edition_id=edition.id, user_id=user.id).first()
        if read is None:
            db.session.add(PatchNoteRead(edition_id=edition.id, user_id=user.id, first_opened_at=now, last_opened_at=now))
        else:
            read.last_opened_at = now
            read.open_count = (read.open_count or 0) + 1
    db.session.commit()
    if editions:
        latest = max(e.published_at for e in editions if e.published_at)
        set_pref(user.id, READ_PREF_KEY, latest.isoformat())


def mark_read(user, edition: PatchNoteEdition) -> None:
    read = PatchNoteRead.query.filter_by(edition_id=edition.id, user_id=user.id).first()
    now = datetime.utcnow()
    if read is None:
        read = PatchNoteRead(edition_id=edition.id, user_id=user.id, first_opened_at=now, last_opened_at=now)
        db.session.add(read)
    if read.read_at is None:
        read.read_at = now
    db.session.commit()


def readers_report(edition: PatchNoteEdition) -> dict:
    """Quem abriu e quem leu a edição (todos os leitores + inativos que abriram). Só Editores/Administradores."""
    reads = {r.user_id: r for r in PatchNoteRead.query.filter_by(edition_id=edition.id).all()}
    audience = reader_users()
    rows = [{"user": u, "read": reads.get(u.id), "in_audience": True} for u in audience]
    audience_ids = {u.id for u in audience}
    rows += [{"user": r.user, "read": r, "in_audience": False} for uid, r in reads.items()
             if uid not in audience_ids and r.user is not None]
    opened = sum(1 for r in rows if r["in_audience"] and r["read"])
    read = sum(1 for r in rows if r["in_audience"] and r["read"] and r["read"].read_at)
    rows.sort(key=lambda r: (not r["in_audience"], r["read"] is None, (r["user"].full_name or r["user"].username).casefold()))
    return {"rows": rows, "audience_total": len(audience), "opened": opened, "read": read}


# --- markdown (sem dependências: escapa tudo e só então aplica a marcação permitida) ---------

_LINK_RE = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)")


def _inline(text: str) -> str:
    html = str(escape(text))
    html = _LINK_RE.sub(lambda m: f'<a href="{m.group(2)}" target="_blank" rel="noopener noreferrer">{m.group(1)}</a>', html)
    html = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", html)
    html = re.sub(r"__(.+?)__", r"<strong>\1</strong>", html)
    html = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"<em>\1</em>", html)
    html = re.sub(r"(?<![\w_])_(?!\s)(.+?)(?<!\s)_(?![\w_])", r"<em>\1</em>", html)
    return html


def render_markdown(text: str | None) -> Markup:
    """Markdown simples (parágrafos, listas, negrito, itálico, títulos ###, links http/https).
    O HTML digitado é sempre escapado: o resultado é seguro para exibir."""
    out, para, list_tag = [], [], None

    def flush_para():
        if para:
            out.append("<p>" + "<br>".join(_inline(l) for l in para) + "</p>")
            para.clear()

    def close_list():
        nonlocal list_tag
        if list_tag:
            out.append(f"</{list_tag}>")
            list_tag = None

    for raw in (text or "").replace("\r\n", "\n").split("\n"):
        line = raw.rstrip()
        bullet = re.match(r"^\s*[-*+]\s+(.*)$", line)
        number = re.match(r"^\s*\d+[.)]\s+(.*)$", line)
        heading = re.match(r"^(#{1,6})\s+(.*)$", line)
        if not line.strip():
            flush_para()
            close_list()
        elif heading:
            flush_para()
            close_list()
            out.append(f"<h6 class=\"fw-semibold mt-2\">{_inline(heading.group(2))}</h6>")
        elif bullet or number:
            flush_para()
            tag = "ul" if bullet else "ol"
            if list_tag != tag:
                close_list()
                out.append(f"<{tag}>")
                list_tag = tag
            out.append(f"<li>{_inline((bullet or number).group(1))}</li>")
        else:
            close_list()
            para.append(line.strip())
    flush_para()
    close_list()
    return Markup("".join(out))


# --- agenda e aviso aos editores ------------------------------------------------------------


def editors() -> list[User]:
    users = User.query.filter(User.active.is_(True), User.access_status == User.ACCESS_APPROVED).all()
    return [u for u in users if u.has_permission("patch_notes")]


def notify_editors(edition: PatchNoteEdition) -> str:
    """E-mail aos Editores/Administradores avisando do rascunho (conta escolhida na configuração)."""
    from flask import render_template

    from atlas.notifications import _send_logged, _wrap

    cfg = get_config()
    account = db.session.get(EmailAccount, cfg.notify_account_id) if cfg.notify_account_id else None
    to = sorted({u.email for u in editors() if u.email})
    if account is None or not account.active:
        return "aviso só no sistema (sem conta de e-mail selecionada)"
    if not to:
        return "aviso só no sistema (nenhum editor com e-mail)"
    base = current_app.config["BASE_URL"].rstrip("/")
    html = render_template("email/novidades_rascunho.html", edition=edition,
                           link=base + url_for("novidades_editor.editar", edition_id=edition.id))
    result = _send_logged(EmailLog.KIND_NOVIDADES, account, to, f"ATLAS | Rascunho das Novidades para revisar: {edition.title}",
                          _wrap(html), SCHEDULED, link=url_for("novidades_editor.editar", edition_id=edition.id))
    return f"e-mail aos editores: {result.status} - {result.message}"


def run_scheduled(now_local: datetime | None = None) -> list[str]:
    """Chamado pela tarefa "ATLAS - E-mails" (notifications.run_scheduled)."""
    from atlas.agendamento import due_occurrence

    if not enabled():
        return []

    cfg = get_config()
    now_local = now_local or now_brasilia()
    if not cfg.schedule_enabled or due_occurrence(cfg, now_local) is None:
        return []
    cfg.last_run_at = datetime.utcnow()  # marca antes: outra execução ao mesmo tempo não repete
    db.session.commit()
    lines = []
    for audience in cfg.audiences:
        result = generate_draft(audience, SCHEDULED, replace_edited=False, scheduled=True, end=now_local.date())
        line = f"Novidades {audience_tag(audience)}: {'ok' if result.ok else 'nada feito'} - {result.message}"
        if result.ok and result.edition is not None:
            line += f"; {notify_editors(result.edition)}"
        lines.append(line)
    cfg.last_auto_status = "ok"
    cfg.last_auto_message = " | ".join(lines)[:2000]
    db.session.commit()
    return lines

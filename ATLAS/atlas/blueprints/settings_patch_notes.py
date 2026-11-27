"""Configurações > Patch notes (Novidades) — só administradores (blueprint de Configurações).

Provedor/modelo/chave de IA, público, telas consideradas, mapa de arquivos -> tela,
palavras-chave, estilo, agenda do rascunho e webhook do Power Automate. Regras em
atlas/patch_notes.py.
"""
import json
from datetime import date, datetime

from flask import abort, flash, redirect, request, url_for
from flask_login import current_user, login_required

from atlas import patch_notes as pn
from atlas import patch_notes_ai
from atlas.agendamento import next_occurrence, read_schedule_form, schedule_summary
from atlas.blueprints.settings import bp
from atlas.config import is_test_mode
from atlas.extensions import db
from atlas.models import EmailAccount, PatchNoteConfig
from atlas.security import encrypt_secret

TAB = "#patch-notes"


def settings_context() -> dict:
    if not pn.enabled():
        return {}
    cfg = pn.get_config()
    prefixes = pn.prefix_map(cfg)
    return {
        "pn_cfg": cfg,
        "pn_screens": pn.screen_catalog(),
        "pn_excluded": set(pn._json_list(cfg.excluded_screens)),
        "pn_prefixes_text": "\n".join(f"{k} = {v}" for k, v in prefixes.items()),
        "pn_has_key": bool(cfg.api_key_encrypted),
        "pn_has_webhook": bool(cfg.webhook_url_encrypted),
        "pn_model_suggestions": pn.MODEL_SUGGESTIONS,
        "pn_default_style": pn.DEFAULT_STYLE,
        "pn_schedule_summary": schedule_summary(cfg),
        "pn_next_run": next_occurrence(cfg) if cfg.schedule_enabled else None,
        "pn_providers": {**PatchNoteConfig.PROVIDER_LABELS, **PatchNoteConfig.PROVIDERS_PLANNED},
    }


def _parse_prefixes(text: str, screen_keys: set[str]) -> tuple[dict, list[str]]:
    mapping, invalid = {}, []
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        prefix, sep, screen = line.partition("=")
        prefix, screen = prefix.strip().replace("\\", "/"), screen.strip()
        if not sep or not prefix or screen not in screen_keys:
            invalid.append(line.strip())
            continue
        mapping[prefix] = screen
    return mapping, invalid


@bp.route("/patch-notes", methods=["POST"])
@login_required
def save_patch_notes():
    if not pn.enabled():
        abort(404)
    cfg = pn.get_config()
    form = request.form
    provider = form.get("provider", cfg.provider)
    if provider not in PatchNoteConfig.PROVIDER_LABELS:
        flash("Provedor de IA ainda não disponível.", "danger")
        return redirect(url_for("settings.index") + TAB)
    model = form.get("model", "").strip() or pn.DEFAULT_MODEL
    error = read_schedule_form(cfg, form, prefix="pn_")
    if error:
        flash(error, "danger")
        return redirect(url_for("settings.index") + TAB)
    try:
        period = min(max(int(form.get("period_days", 7)), 1), 90)
    except ValueError:
        period = 7
    screens = pn.screen_catalog()
    keys = {s["key"] for s in screens}
    included = set(form.getlist("screens"))
    prefixes, invalid = _parse_prefixes(form.get("file_prefixes", ""), keys)

    cfg.provider, cfg.model = provider, model[:120]
    if form.get("api_key", "").strip():
        cfg.api_key_encrypted = encrypt_secret(form["api_key"].strip())
    elif form.get("clear_api_key") == "1":
        cfg.api_key_encrypted = None
    if form.get("webhook_url", "").strip():
        url = form["webhook_url"].strip()
        if not url.lower().startswith("https://"):
            flash("O webhook do Power Automate deve começar com https://.", "danger")
            db.session.rollback()
            return redirect(url_for("settings.index") + TAB)
        cfg.webhook_url_encrypted = encrypt_secret(url)
    elif form.get("clear_webhook") == "1":
        cfg.webhook_url_encrypted = None
    cfg.audience_obra = form.get("audience_obra") == "1"
    cfg.audience_sede = False  # preparado, ainda desligado
    cfg.excluded_screens = json.dumps(sorted(keys - included))
    cfg.file_prefixes = json.dumps(prefixes if prefixes != pn.default_prefixes() else {}, ensure_ascii=False)
    cfg.include_keywords = form.get("include_keywords", "").strip()
    cfg.ignore_keywords = form.get("ignore_keywords", "").strip()
    cfg.style_instructions = pn.strip_emojis(form.get("style_instructions", "").strip()) or pn.DEFAULT_STYLE
    cfg.schedule_enabled = form.get("schedule_enabled") == "1"
    cfg.period_days = period
    account = form.get("notify_account_id", "")
    cfg.notify_account_id = int(account) if account.isdigit() and db.session.get(EmailAccount, int(account)) else None
    cfg.updated_at, cfg.updated_by = datetime.utcnow(), current_user.username
    pn.log_action("configuracao", current_user.username, f"modelo {cfg.model}; agenda "
                  f"{'ligada' if cfg.schedule_enabled else 'desligada'} ({schedule_summary(cfg)}, {period} dias)",
                  commit=False)
    db.session.commit()
    if invalid:
        flash("Linhas ignoradas no mapa de arquivos (use \"prefixo = tela\" com uma tela da lista): " + "; ".join(invalid[:5]),
              "warning")
    flash("Configuração das Novidades salva.", "success")
    return redirect(url_for("settings.index") + TAB)


@bp.route("/patch-notes/testar", methods=["POST"])
@login_required
def test_patch_notes_ai():
    if not pn.enabled():
        abort(404)
    cfg = pn.get_config()
    cfg.last_test_at = datetime.utcnow()
    try:
        message = patch_notes_ai.test_connection(cfg)
        cfg.last_test_ok, cfg.last_test_message = True, message
        flash(message, "success")
    except patch_notes_ai.ProviderError as exc:
        cfg.last_test_ok, cfg.last_test_message = False, str(exc)
        flash(f"Falha no teste: {exc}", "danger")
    db.session.commit()
    return redirect(url_for("settings.index") + TAB)


@bp.route("/patch-notes/webhook-teste", methods=["POST"])
@login_required
def test_patch_notes_webhook():
    if not pn.enabled():
        abort(404)
    cfg = pn.get_config()
    if is_test_mode():
        flash(pn.TEST_MODE_TEAMS_MESSAGE, "warning")
        return redirect(url_for("settings.index") + TAB)
    url = pn.webhook_url(cfg)
    if not url:
        flash("Informe e salve o webhook do Power Automate antes do teste.", "danger")
        return redirect(url_for("settings.index") + TAB)
    if not current_user.email:
        flash("O teste vai só para você: cadastre o seu e-mail em Usuários antes.", "danger")
        return redirect(url_for("settings.index") + TAB)
    today = date.today()
    payload = {
        "titulo": "Teste do aviso das Novidades",
        "periodo_inicio": today.isoformat(),
        "periodo_fim": today.isoformat(),
        "resumo": "Mensagem de teste do ATLAS para conferir o fluxo do Power Automate.",
        "url": url_for("novidades.index", _external=False),
        "destinatarios": [current_user.email],
    }
    from flask import current_app

    payload["url"] = current_app.config["BASE_URL"].rstrip("/") + payload["url"]
    ok, message = pn.post_webhook(url, payload)
    cfg.last_webhook_test_at, cfg.last_webhook_test_ok, cfg.last_webhook_test_message = datetime.utcnow(), ok, message
    pn.log_action("aviso_ok" if ok else "aviso_erro", current_user.username, f"teste do webhook: {message}",
                  status="ok" if ok else "erro", commit=False)
    db.session.commit()
    flash(f"Teste do webhook: {message}", "success" if ok else "danger")
    return redirect(url_for("settings.index") + TAB)

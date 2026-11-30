"""Cadastro de usuários do ATLAS.

Só administradores (`User.is_admin`) acessam este cadastro e as Configurações; os demais
usuários ativos acessam o resto do ATLAS. Não há exclusão — desativar preserva o vínculo com o log de auditoria
(AuditLog.performed_by grava o login), e pelo mesmo motivo o login não é editável.
"""
import re
import secrets
from datetime import datetime

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import func

from atlas import entra_login, mfa
from atlas.auth import require_admin
from atlas.emc_lookup import branch_names
from atlas.extensions import db
from atlas.models import User, UserObra

bp = Blueprint("usuarios", __name__, url_prefix="/usuarios")
bp.before_request(require_admin)

MIN_PASSWORD_LENGTH = 8  # mesma regra de "Alterar senha" (atlas/auth.py)
USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{3,80}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@bp.route("/")
@login_required
def index():
    users = User.query.order_by(User.active.desc(), User.first_name.asc(), User.username.asc()).all()
    pending = sorted((u for u in users if u.access_status == User.ACCESS_PENDING),
                     key=lambda u: u.access_requested_at or u.created_at)
    # Pedidos pendentes ficam no quadro próprio; recusados saem da lista (o registro fica no banco,
    # e o login continua barrado com a mensagem de pedido recusado).
    hidden = {User.ACCESS_PENDING, User.ACCESS_REJECTED}
    return render_template("usuarios.html", users=[u for u in users if u.access_status not in hidden],
                           pending=pending, permissions=_permissions(), access_labels=User.ACCESS_LABELS)


@bp.route("/<int:user_id>/aprovar", methods=["POST"])
@login_required
def aprovar(user_id):
    """Aprova um pedido de acesso (login Microsoft) e abre o cadastro para definir perfil e permissões."""
    user = db.session.get(User, user_id) or abort(404)
    if user.is_approved:
        return redirect(url_for("usuarios.editar", user_id=user.id))
    user.access_status = User.ACCESS_APPROVED
    user.active = True
    user.access_decided_at = datetime.utcnow()
    user.access_decided_by = current_user.username
    db.session.commit()
    entra_login.notify_approved(user, current_user.username)
    flash(f"Acesso de {user.full_name or user.email} aprovado. Defina abaixo o perfil e as permissões "
          "(sem permissões marcadas, o usuário de sede acessa as telas gerais).", "success")
    return redirect(url_for("usuarios.editar", user_id=user.id))


@bp.route("/<int:user_id>/recusar", methods=["POST"])
@login_required
def recusar(user_id):
    user = db.session.get(User, user_id) or abort(404)
    if user.access_status != User.ACCESS_PENDING:
        flash("Só pedidos de acesso aguardando aprovação podem ser recusados; para tirar o acesso de um "
              "usuário aprovado, desative-o no cadastro.", "warning")
        return redirect(url_for("usuarios.index"))
    user.access_status = User.ACCESS_REJECTED
    user.active = False
    user.access_decided_at = datetime.utcnow()
    user.access_decided_by = current_user.username
    db.session.commit()
    flash(f"Pedido de acesso de {user.full_name or user.email} recusado.", "success")
    return redirect(url_for("usuarios.index"))


def _permissions() -> dict:
    """Permissões exibidas e gravadas no cadastro. "Editor" (Novidades) só com as Novidades ligadas."""
    from atlas.patch_notes import enabled as novidades_ativas

    if novidades_ativas():
        return User.PERMISSIONS
    return {k: v for k, v in User.PERMISSIONS.items() if k != "patch_notes"}


def _form_context() -> dict:
    """Opções do formulário: permissões e obras (filiais do de-para da EMC + as já gravadas)."""
    return {"permissions": _permissions(), "perfis": User.PERFIL_LABELS, "obra_options": branch_names(),
            "password_allowed": entra_login.password_login_allowed(), "access_labels": User.ACCESS_LABELS}


@bp.route("/novo", methods=["GET", "POST"])
@login_required
def novo():
    user = User(active=True, is_admin=False, access_status=User.ACCESS_APPROVED)
    if request.method == "POST":
        errors = _apply_form(user, is_new=True)
        if not errors:
            if not user.password_hash:
                user.set_password(secrets.token_urlsafe(32))  # sem senha utilizável: entra pela Microsoft
            db.session.add(user)
            db.session.commit()
            flash(f"Usuário '{user.username}' cadastrado.", "success")
            return redirect(url_for("usuarios.index"))
        for e in errors:
            flash(e, "danger")
        user = _FormEcho(user, request.form, is_new=True)
    return render_template("usuario_form.html", user=user, is_new=True, **_form_context())


@bp.route("/<int:user_id>", methods=["GET", "POST"])
@login_required
def editar(user_id):
    user = db.session.get(User, user_id) or abort(404)
    mfa_context = {"mfa_enabled": mfa.is_enabled(), "mfa_devices": mfa.device_summary(user)}
    if request.method == "POST":
        errors = _apply_form(user, is_new=False)
        if not errors:
            db.session.commit()
            flash(f"Usuário '{user.username}' atualizado.", "success")
            return redirect(url_for("usuarios.index"))
        for e in errors:
            flash(e, "danger")
        user = _FormEcho(user, request.form, is_new=False)
    return render_template("usuario_form.html", user=user, is_new=False, **_form_context(), **mfa_context)


@bp.route("/<int:user_id>/exigir-verificacao", methods=["POST"])
@login_required
def exigir_verificacao(user_id):
    """Encerra os navegadores confiáveis do usuário: o próximo login pede o código por e-mail."""
    user = db.session.get(User, user_id) or abort(404)
    count = mfa.revoke_devices(user)
    db.session.commit()
    flash(f"'{user.username}' vai precisar confirmar o código por e-mail no próximo login "
          f"({count} navegador(es) liberado(s) encerrado(s)).", "success")
    return redirect(url_for("usuarios.editar", user_id=user.id))


def _apply_form(user: User, is_new: bool) -> list[str]:
    """Valida o formulário e aplica no `user`. Retorna a lista de erros (vazia = ok);
    com erro, o `user` não é alterado."""
    form = request.form
    first_name = form.get("first_name", "").strip()
    last_name = form.get("last_name", "").strip()
    email = form.get("email", "").strip().lower()
    # Pedido de acesso (pendente/recusado): ativa só pelo "Aprovar", não pelo formulário.
    active = form.get("active") == "on" if user.is_approved else bool(user.active)
    is_admin = form.get("is_admin") == "on"
    password = form.get("password", "")
    confirm = form.get("confirm_password", "")
    perfil = form.get("perfil", User.PERFIL_SEDE)
    obras = sorted({o.strip() for o in form.getlist("obras") if o.strip()})

    errors = []
    if perfil not in User.PERFIL_LABELS:
        errors.append("Perfil inválido.")
    elif perfil == User.PERFIL_OBRA:
        if is_admin:
            errors.append("Usuário de obra não pode ser administrador (o administrador acessa tudo).")
        if not obras:
            errors.append("Marque ao menos uma obra para o usuário de obra.")
    elif perfil == User.PERFIL_WIDGET and is_admin:
        errors.append("Usuário de perfil Widget não pode ser administrador (o administrador acessa tudo).")
    if not first_name:
        errors.append("Informe o nome.")
    if not last_name:
        errors.append("Informe o sobrenome.")
    if not email or not EMAIL_RE.match(email):
        errors.append("Informe um e-mail válido.")
    elif User.query.filter(func.lower(User.email) == email, User.id != user.id).first():
        errors.append("Já existe um usuário com este e-mail.")

    if is_new:
        username = form.get("username", "").strip()
        if not USERNAME_RE.match(username):
            errors.append("Login inválido: use de 3 a 80 caracteres entre letras, números, ponto, hífen e sublinhado.")
        elif User.query.filter(func.lower(User.username) == username.lower()).first():
            errors.append("Já existe um usuário com este login.")
        if not password and entra_login.password_login_allowed():
            errors.append("Informe a senha.")

    # Na edição, senha em branco = mantém a atual.
    if password:
        if len(password) < MIN_PASSWORD_LENGTH:
            errors.append(f"A senha deve ter pelo menos {MIN_PASSWORD_LENGTH} caracteres.")
        elif password != confirm:
            errors.append("A confirmação de senha não corresponde.")

    if not is_new and not active:
        if user.id == current_user.id:
            errors.append("Você não pode desativar o seu próprio usuário.")
        elif user.active and User.query.filter(User.active.is_(True), User.id != user.id).count() == 0:
            errors.append("É preciso manter ao menos um usuário ativo.")

    # Sempre sobra um administrador ativo — senão ninguém mais entra em Usuários/Configurações.
    if not is_new and user.id == current_user.id and not is_admin:
        errors.append("Você não pode remover o perfil de administrador do seu próprio usuário.")
    elif not is_new and user.is_admin and user.active and not (is_admin and active):
        other_admins = User.query.filter(
            User.is_admin.is_(True), User.active.is_(True), User.id != user.id
        ).count()
        if other_admins == 0:
            errors.append("É preciso manter ao menos um administrador ativo.")

    if errors:
        return errors

    if is_new:
        user.username = username
    user.first_name = first_name
    user.last_name = last_name
    email_changed = email != (user.email or "")
    user.email = email
    user.active = active
    user.is_admin = is_admin
    user.perfil = perfil
    obra = perfil == User.PERFIL_OBRA
    for perm in _permissions():  # oculta (Novidades desligadas) mantém o valor gravado
        # Perfis Obra (só a seção Dispositivos) e Widget (nenhuma tela) não têm permissões de tela.
        setattr(user, f"can_{perm}", perfil == User.PERFIL_SEDE and form.get(f"perm_{perm}") == "on")
    wanted = set(obras) if obra else set()
    for existing in list(user.obras):
        if existing.filial not in wanted:
            user.obras.remove(existing)
    current = {o.filial for o in user.obras}
    for filial in sorted(wanted - current):
        user.obras.append(UserObra(filial=filial))
    if not is_new and (password or email_changed):
        # Senha ou e-mail novos: navegadores já liberados na verificação por e-mail pedem o código de novo.
        mfa.revoke_devices(user)
    if not is_new and email_changed and user.entra_oid:
        # Outra conta Microsoft: desfaz o vínculo com a antiga; o próximo login com a conta do
        # e-mail novo se vincula a este usuário (atlas/entra_login.py::resolve_user).
        user.entra_oid = None
    if password:
        user.set_password(password)
    if not is_new:
        user.updated_at = datetime.utcnow()
        user.updated_by = current_user.username
    return []


class _FormEcho:
    """Usuário com os valores digitados no formulário (sem as senhas), para reexibir
    após erro de validação."""

    def __init__(self, user: User, form, is_new: bool):
        self.id = user.id
        self.username = form.get("username", "").strip() if is_new else user.username
        self.first_name = form.get("first_name", "")
        self.last_name = form.get("last_name", "")
        self.email = form.get("email", "")
        self.active = form.get("active") == "on"
        self.is_admin = form.get("is_admin") == "on"
        self.permissions = {perm for perm in _permissions() if form.get(f"perm_{perm}") == "on"}
        self.perfil = form.get("perfil", User.PERFIL_SEDE)
        self.obra_filiais = sorted({o for o in form.getlist("obras") if o})
        self.created_at = user.created_at
        self.updated_at = user.updated_at
        self.updated_by = user.updated_by
        self.access_status = user.access_status
        self.is_approved = user.is_approved
        self.entra_oid = user.entra_oid
        self.last_login_at = user.last_login_at
        self.access_requested_at = user.access_requested_at
        self.access_decided_at = user.access_decided_at
        self.access_decided_by = user.access_decided_by

    def granted(self, permission: str) -> bool:
        return permission in self.permissions

    def has_permission(self, permission: str) -> bool:
        return self.is_admin or self.granted(permission)

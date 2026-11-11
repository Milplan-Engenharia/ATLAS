"""Cadastro de usuários do ATLAS.

Só administradores (`User.is_admin`) acessam este cadastro e as Configurações; os demais
usuários ativos acessam o resto do ATLAS. Não há exclusão — desativar preserva o vínculo com o log de auditoria
(AuditLog.performed_by grava o login), e pelo mesmo motivo o login não é editável.
"""
import re
from datetime import datetime

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import func

from atlas.auth import require_admin
from atlas.extensions import db
from atlas.models import User

bp = Blueprint("usuarios", __name__, url_prefix="/usuarios")
bp.before_request(require_admin)

MIN_PASSWORD_LENGTH = 8  # mesma regra de "Alterar senha" (atlas/auth.py)
USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{3,80}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@bp.route("/")
@login_required
def index():
    users = User.query.order_by(User.active.desc(), User.first_name.asc(), User.username.asc()).all()
    return render_template("usuarios.html", users=users, permissions=User.PERMISSIONS)


@bp.route("/novo", methods=["GET", "POST"])
@login_required
def novo():
    user = User(active=True, is_admin=False)
    if request.method == "POST":
        errors = _apply_form(user, is_new=True)
        if not errors:
            db.session.add(user)
            db.session.commit()
            flash(f"Usuário '{user.username}' cadastrado.", "success")
            return redirect(url_for("usuarios.index"))
        for e in errors:
            flash(e, "danger")
        user = _FormEcho(user, request.form, is_new=True)
    return render_template("usuario_form.html", user=user, is_new=True, permissions=User.PERMISSIONS)


@bp.route("/<int:user_id>", methods=["GET", "POST"])
@login_required
def editar(user_id):
    user = db.session.get(User, user_id) or abort(404)
    if request.method == "POST":
        errors = _apply_form(user, is_new=False)
        if not errors:
            db.session.commit()
            flash(f"Usuário '{user.username}' atualizado.", "success")
            return redirect(url_for("usuarios.index"))
        for e in errors:
            flash(e, "danger")
        user = _FormEcho(user, request.form, is_new=False)
    return render_template("usuario_form.html", user=user, is_new=False, permissions=User.PERMISSIONS)


def _apply_form(user: User, is_new: bool) -> list[str]:
    """Valida o formulário e aplica no `user`. Retorna a lista de erros (vazia = ok);
    com erro, o `user` não é alterado."""
    form = request.form
    first_name = form.get("first_name", "").strip()
    last_name = form.get("last_name", "").strip()
    email = form.get("email", "").strip().lower()
    active = form.get("active") == "on"
    is_admin = form.get("is_admin") == "on"
    password = form.get("password", "")
    confirm = form.get("confirm_password", "")

    errors = []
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
        if not password:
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
    user.email = email
    user.active = active
    user.is_admin = is_admin
    for perm in User.PERMISSIONS:
        setattr(user, f"can_{perm}", form.get(f"perm_{perm}") == "on")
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
        self.permissions = {perm for perm in User.PERMISSIONS if form.get(f"perm_{perm}") == "on"}
        self.created_at = user.created_at
        self.updated_at = user.updated_at
        self.updated_by = user.updated_by

    def granted(self, permission: str) -> bool:
        return permission in self.permissions

    def has_permission(self, permission: str) -> bool:
        return self.is_admin or self.granted(permission)

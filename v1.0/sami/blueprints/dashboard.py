from flask_login import login_required
from flask import Blueprint, render_template

from sami.models import AbsoluteCredential, ProtheusCredential, SyncState
from sami.extensions import db

bp = Blueprint("dashboard", __name__)


@bp.route("/")
@login_required
def index():
    absolute_cred = db.session.get(AbsoluteCredential, 1)
    protheus_cred = db.session.get(ProtheusCredential, 1)
    absolute_sync = SyncState.query.filter_by(source="absolute").first()

    return render_template(
        "dashboard.html",
        absolute_configured=bool(absolute_cred and absolute_cred.is_configured()),
        protheus_configured=bool(protheus_cred and protheus_cred.is_configured()),
        absolute_sync=absolute_sync,
    )

"""Migrações leves para o SQLite local, sem Alembic.

`db.create_all()` só cria tabelas que ainda não existem — não adiciona colunas
novas a uma tabela já existente. Como o SAMI já roda com dados reais, qualquer
coluna nova em um model existente precisa de um `ALTER TABLE` explícito aqui.
Cada migração é idempotente (verifica se a coluna já existe antes de adicionar).
"""
from sami.extensions import db

# (tabela, coluna, definição SQL) — adicionar no fim da lista conforme necessário.
_COLUMNS = [
    ("devices", "os_name", "VARCHAR(255)"),
    ("devices", "os_build", "VARCHAR(20)"),
    ("devices", "last_connected_at", "DATETIME"),
]


def run_light_migrations():
    inspector = db.inspect(db.engine)
    existing_tables = set(inspector.get_table_names())

    for table, column, definition in _COLUMNS:
        if table not in existing_tables:
            continue  # tabela ainda não existe: será criada já com a coluna pelo create_all
        existing_columns = {c["name"] for c in inspector.get_columns(table)}
        if column in existing_columns:
            continue
        with db.engine.begin() as conn:
            conn.execute(db.text(f"ALTER TABLE {table} ADD COLUMN {column} {definition}"))

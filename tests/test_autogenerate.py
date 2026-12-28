"""Tests for autogenerate (compare + render)."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from click.testing import CliRunner

from migrify.autogenerate.api import compare_metadata, generate_migration_content
from migrify.autogenerate.compare import (
    AddColumnDiff,
    AlterColumnDiff,
    CreateTableDiff,
    DropColumnDiff,
    DropTableDiff,
    _types_equivalent,
)
from migrify.autogenerate.render import render_column, render_type
from migrify.cli.main import cli


class TestTypesEquivalent:
    def test_same_generic_types(self):
        assert _types_equivalent(sa.Integer(), sa.Integer())

    def test_dialect_subclass_equivalent_to_generic(self):
        from sqlalchemy.dialects.postgresql import INTEGER as PG_INTEGER
        assert _types_equivalent(PG_INTEGER(), sa.Integer())
        assert _types_equivalent(sa.Integer(), PG_INTEGER())

    def test_sql_standard_aliases_equivalent(self):
        # DECIMAL and NUMERIC are both aliases of Numeric
        assert _types_equivalent(sa.DECIMAL(10, 2), sa.Numeric(10, 2))
        assert _types_equivalent(sa.NUMERIC(10, 2), sa.Numeric(10, 2))
        assert _types_equivalent(sa.DECIMAL(10, 3), sa.NUMERIC(10, 3))

    def test_varchar_equivalent_to_string(self):
        assert _types_equivalent(sa.VARCHAR(100), sa.String(100))

    def test_different_types_not_equivalent(self):
        assert not _types_equivalent(sa.Integer(), sa.String())
        assert not _types_equivalent(sa.String(), sa.DateTime())

    def test_dialect_aliases_and_meaningful_type_changes(self):
        from sqlalchemy.dialects import postgresql, sqlite

        assert _types_equivalent(sa.DECIMAL(10, 2), sa.NUMERIC(10, 2), sqlite.dialect())
        assert not _types_equivalent(sa.String(100), sa.String(200), sqlite.dialect())
        assert _types_equivalent(sa.DateTime(timezone=True), sa.DateTime(), sqlite.dialect())
        assert not _types_equivalent(sa.DateTime(timezone=True), sa.DateTime(), postgresql.dialect())


class TestRenderColumnServerDefault:
    def test_server_default_string(self):
        col = sa.Column("created_at", sa.DateTime(), server_default="now()")
        result = render_column(col, indent=0).rstrip(",")
        assert "server_default='now()'" in result

    def test_server_default_func_now(self):
        col = sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now())
        result = render_column(col, indent=0).rstrip(",")
        assert "sa.text(" in result
        assert "<" not in result  # no Python object repr leaked

    def test_no_server_default(self):
        col = sa.Column("name", sa.String())
        result = render_column(col, indent=0)
        assert "server_default" not in result


class TestRenderType:
    def test_integer(self):
        assert render_type(sa.Integer()) == "sa.Integer()"

    def test_string_with_length(self):
        assert render_type(sa.String(255)) == "sa.String(length=255)"

    def test_text(self):
        assert render_type(sa.Text()) == "sa.Text()"

    def test_boolean(self):
        assert render_type(sa.Boolean()) == "sa.Boolean()"

    def test_datetime(self):
        assert render_type(sa.DateTime()) == "sa.DateTime()"


class TestCompareMetadata:
    def test_no_diff_when_synced(self, engine):
        meta = sa.MetaData()
        sa.Table(
            "items",
            meta,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("name", sa.String(100)),
        )
        meta.create_all(engine)  # sync DB to models

        diffs = compare_metadata(engine, meta)
        # The migrations table is not in meta → DropTableDiff for it
        # but items is in sync
        table_diffs = [d for d in diffs if isinstance(d, CreateTableDiff)]
        assert table_diffs == []

    def test_reflected_types_match_and_real_type_changes_are_detected(self, engine):
        old = sa.MetaData()
        sa.Table(
            "users", old,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("name", sa.String(100), nullable=False),
        )
        old.create_all(engine)

        assert compare_metadata(engine, old) == []

        new = sa.MetaData()
        sa.Table(
            "users", new,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("name", sa.String(200), nullable=False),
        )
        diffs = compare_metadata(engine, new)
        assert len(diffs) == 1
        assert isinstance(diffs[0], AlterColumnDiff)
        assert diffs[0].column_name == "name"

    def test_detects_new_table(self, engine):
        meta = sa.MetaData()
        sa.Table(
            "brand_new",
            meta,
            sa.Column("id", sa.Integer(), primary_key=True),
        )
        # DB has nothing

        diffs = compare_metadata(engine, meta)
        new_tables = [d for d in diffs if isinstance(d, CreateTableDiff)]
        assert any(d.table.name == "brand_new" for d in new_tables)

    def test_detects_extra_table_in_db(self, engine):
        # Create a table in DB that is NOT in metadata
        with engine.begin() as conn:
            conn.execute(sa.text("CREATE TABLE orphan (id INTEGER PRIMARY KEY)"))

        meta = sa.MetaData()  # empty metadata

        diffs = compare_metadata(engine, meta)
        drop_diffs = [d for d in diffs if isinstance(d, DropTableDiff)]
        assert any(d.table_name == "orphan" for d in drop_diffs)

    def test_detects_new_column(self, engine):
        # Create table in DB with fewer columns
        with engine.begin() as conn:
            conn.execute(sa.text("CREATE TABLE users (id INTEGER PRIMARY KEY)"))

        # Model has an extra column
        meta = sa.MetaData()
        sa.Table(
            "users",
            meta,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("email", sa.String(255)),  # new
        )

        diffs = compare_metadata(engine, meta)
        add_cols = [d for d in diffs if isinstance(d, AddColumnDiff)]
        assert any(d.column.name == "email" for d in add_cols)

    def test_detects_removed_column(self, engine):
        # Create table in DB with extra column
        with engine.begin() as conn:
            conn.execute(sa.text(
                "CREATE TABLE users (id INTEGER PRIMARY KEY, old_col TEXT)"
            ))

        # Model does NOT have old_col
        meta = sa.MetaData()
        sa.Table("users", meta, sa.Column("id", sa.Integer(), primary_key=True))

        diffs = compare_metadata(engine, meta)
        drop_cols = [d for d in diffs if isinstance(d, DropColumnDiff)]
        assert any(d.column_name == "old_col" for d in drop_cols)

    def test_no_false_alter_column_for_dialect_types(self, engine):
        # Ensure that reflected dialect-specific types (e.g. INTEGER vs Integer)
        # are not treated as a type difference
        with engine.begin() as conn:
            conn.execute(sa.text(
                "CREATE TABLE items (id INTEGER PRIMARY KEY, qty INTEGER, name TEXT)"
            ))

        meta = sa.MetaData()
        sa.Table(
            "items",
            meta,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("qty", sa.Integer()),
            sa.Column("name", sa.Text()),
        )

        diffs = compare_metadata(engine, meta)
        # No diffs with type changes — dialect types must be treated as equivalent
        type_alter_diffs = [
            d for d in diffs
            if isinstance(d, AlterColumnDiff) and "type" in d.changes
        ]
        assert type_alter_diffs == []


class TestGenerateMigrationContent:
    def test_generates_create_table_in_upgrade(self, engine):
        meta = sa.MetaData()
        sa.Table(
            "products",
            meta,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("title", sa.String(200)),
        )

        upgrade_body, downgrade_body = generate_migration_content(engine, meta)

        assert "op.create_table" in upgrade_body
        assert "products" in upgrade_body
        assert "op.drop_table" in downgrade_body

    def test_generates_pass_when_no_diff(self, engine):
        meta = sa.MetaData()
        sa.Table(
            "synced",
            meta,
            sa.Column("id", sa.Integer(), primary_key=True),
        )
        meta.create_all(engine)

        upgrade_body, downgrade_body = generate_migration_content(
            engine, meta, exclude_tables={"synced"}
        )
        assert upgrade_body.strip() == "pass"
        assert downgrade_body.strip() == "pass"

    def test_callable_python_default_requires_explicit_server_default(self, engine):
        sa.Table("items", sa.MetaData(), sa.Column("id", sa.Integer(), primary_key=True)).create(engine)
        meta = sa.MetaData()
        sa.Table(
            "items", meta,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("name", sa.String(), nullable=False, default=lambda: "name"),
        )

        with pytest.raises(ValueError, match="items.name.*server_default"):
            generate_migration_content(engine, meta)

    def test_explicit_server_default_renders_as_sql(self, engine):
        meta = sa.MetaData()
        sa.Table(
            "items", meta,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("created", sa.String(), server_default=sa.text("CURRENT_TIMESTAMP")),
        )
        upgrade, _ = generate_migration_content(engine, meta)
        assert "server_default=sa.text('CURRENT_TIMESTAMP')" in upgrade


def test_cli_autogenerate_adds_defaults_without_changing_tracking_table(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    (tmp_path / "pyproject.toml").write_text(
        '[tool.migrify]\n'
        'db_url = "sqlite:///./test.db"\n'
        'models_module = "migration_test_models"\n'
        'migrations_table = "migration_history"\n'
    )
    (tmp_path / "migration_test_models.py").write_text(
        "import sqlalchemy as sa\n"
        "metadata = sa.MetaData()\n"
        "sa.Table('users', metadata,\n"
        "    sa.Column('id', sa.Integer(), primary_key=True),\n"
        "    sa.Column('name', sa.String(100), nullable=False),\n"
        "    sa.Column('status', sa.Boolean(), nullable=False, default=False),\n"
        "    sa.Column('money', sa.DECIMAL(), nullable=False, default=0.0),\n"
        "    sa.Column('label', sa.String(), nullable=False, default=\"O'Reilly :name\"),\n"
        "    sa.Column('source', sa.String(), nullable=False, default='wrong', server_default='database'),\n"
        ")\n"
    )
    engine = sa.create_engine("sqlite:///./test.db")
    old = sa.MetaData()
    users = sa.Table(
        "users", old,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
    )
    old.create_all(engine)
    with engine.begin() as conn:
        conn.execute(users.insert().values(id=1, name="Alice"))

    runner = CliRunner()
    status = runner.invoke(cli, ["status"])
    assert status.exit_code == 0, status.output
    result = runner.invoke(cli, ["make", "--autogenerate", "add_fields"])
    assert result.exit_code == 0, result.output
    migration = next((tmp_path / "migrations").glob("*.py")).read_text()
    assert "alter_column" not in migration
    assert "migration_history" not in migration

    result = runner.invoke(cli, ["migrate"])
    assert result.exit_code == 0, result.output
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT status, money, label, source FROM users")).one() == (
            0, 0, "O'Reilly :name", "database"
        )
        assert conn.execute(sa.text("SELECT count(*) FROM migration_history")).scalar_one() == 1

    result = runner.invoke(cli, ["rollback"])
    assert result.exit_code == 0, result.output
    assert [c["name"] for c in sa.inspect(engine).get_columns("users")] == ["id", "name"]
    assert sa.inspect(engine).has_table("migration_history")


def test_cli_combines_tracking_table_and_configured_exclusions(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    (tmp_path / "pyproject.toml").write_text(
        '[tool.migrify]\n'
        'db_url = "sqlite:///./test.db"\n'
        'models_module = "merge_test_models"\n'
        'migrations_table = "migration[history]"\n'
        'compare_types = false\n'
        'exclude_tables = ["legacy_*"]\n'
        'exclude_indexes = ["ix_legacy_*"]\n'
        'exclude_columns = ["users.old_column"]\n'
    )
    (tmp_path / "merge_test_models.py").write_text(
        "import sqlalchemy as sa\n"
        "metadata = sa.MetaData()\n"
        "sa.Table('users', metadata,\n"
        "    sa.Column('id', sa.Integer(), primary_key=True),\n"
        "    sa.Column('name', sa.String(200)),\n"
        "    sa.Column('new_column', sa.String()),\n"
        ")\n"
    )
    engine = sa.create_engine("sqlite:///./test.db")
    meta = sa.MetaData()
    users = sa.Table(
        "users", meta,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(100)),
        sa.Column("old_column", sa.String()),
    )
    sa.Index("ix_legacy_users", users.c.old_column)
    sa.Table("legacy_table", meta, sa.Column("id", sa.Integer(), primary_key=True))
    meta.create_all(engine)

    runner = CliRunner()
    assert runner.invoke(cli, ["status"]).exit_code == 0
    result = runner.invoke(cli, ["make", "--autogenerate", "add_column"])
    assert result.exit_code == 0, result.output
    migration = next((tmp_path / "migrations").glob("*.py")).read_text()
    upgrade = migration.split("def downgrade", 1)[0]
    assert "new_column" in upgrade
    assert "alter_column" not in upgrade
    assert "drop_" not in upgrade

    result = runner.invoke(cli, ["migrate"])
    assert result.exit_code == 0, result.output
    assert sa.inspect(engine).has_table("migration[history]")
    assert sa.inspect(engine).has_table("legacy_table")


"""Migrations without a database: branch layout, the frozen enum values and table order of
0001_initial, and the pure helpers of the CI migration gate (scripts/ci_postgres_smoke.py).
The gate itself runs against the disposable PostgreSQL in CI."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Enum, UniqueConstraint
from sqlalchemy.engine import make_url

from sim.db.models import FTS_INDEXES, Base
from sim.domain.agents import AGENTS, REGISTRY

BACKEND = Path(__file__).resolve().parents[1]


def load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


initial = load("migration_0001", BACKEND / "migrations" / "versions" / "0001_initial.py")
video_note = load("migration_0002",
                  BACKEND / "migrations" / "versions" / "0002_video_note_generation.py")
# The enum values after every revision: 0001 as frozen, then what later revisions changed.
life = load("migration_0003", BACKEND / "migrations" / "versions" / "0003_persona_life.py")
leads = load("migration_0004", BACKEND / "migrations" / "versions" / "0004_personas_leads.py")
agents = load("migration_0005", BACKEND / "migrations" / "versions" / "0005_persona_agents.py")
attention = load("migration_0006", BACKEND / "migrations" / "versions" / "0006_attention.py")
day_memory = load("migration_0007", BACKEND / "migrations" / "versions" / "0007_day_memory.py")
channels = load("migration_0009", BACKEND / "migrations" / "versions" / "0009_channels.py")
initiative = load("migration_0010", BACKEND / "migrations" / "versions" / "0010_initiative.py")
stickers = load("migration_0012", BACKEND / "migrations" / "versions" / "0012_stickers.py")
client_merge = load("migration_0013", BACKEND / "migrations" / "versions" / "0013_client_merge.py")
client_per_persona = load("migration_0015",
                          BACKEND / "migrations" / "versions" / "0015_client_per_persona.py")
reaction_kind = load("migration_0020",
                     BACKEND / "migrations" / "versions" / "0020_reaction_kind.py")
films = load("migration_0021", BACKEND / "migrations" / "versions" / "0021_persona_film.py")
customer_identity = load("migration_0024",
                         BACKEND / "migrations" / "versions" / "0024_customer_identity.py")
ENUM_CHECKS = {**initial.ENUM_CHECKS, **video_note.ENUM_CHECKS, **life.ENUM_CHECKS,
               **leads.ENUM_CHECKS, **agents.ENUM_CHECKS, **attention.ENUM_CHECKS,
               **day_memory.ENUM_CHECKS, **channels.ENUM_CHECKS, **initiative.ENUM_CHECKS,
               **client_merge.ENUM_CHECKS, **reaction_kind.ENUM_CHECKS}
# Tables in creation order over all revisions.
TABLES = (*initial.TABLES, *life.TABLES, *day_memory.TABLES, *initiative.TABLES,
          *stickers.TABLES, *client_merge.TABLES, *films.TABLES, *customer_identity.TABLES)
smoke = load("ci_postgres_smoke", BACKEND / "scripts" / "ci_postgres_smoke.py")


@pytest.fixture(scope="module")
def scripts() -> ScriptDirectory:
    return ScriptDirectory.from_config(Config(str(BACKEND / "alembic.ini")))


def test_two_branches_sim_and_procrastinate(scripts):
    assert len(scripts.get_heads()) == 2        # hence `alembic upgrade heads` everywhere
    sim_head = scripts.get_revision("sim@head")
    assert sim_head is not None and sim_head.revision == "0024"
    procrastinate_head = scripts.get_revision("procrastinate@head")
    assert procrastinate_head is not None
    assert procrastinate_head.revision.startswith("procrastinate_")


def test_sim_branch_starts_at_0001(scripts):
    bases = {scripts.get_revision(base).revision for base in scripts.get_bases()}
    assert "0001" in bases and "procrastinate_0000" in bases


def test_video_note_revision_follows_the_initial_one(scripts):
    revision = scripts.get_revision("0002")
    assert revision is not None and revision.down_revision == "0001"
    assert video_note.ENUM_CHECKS[("generation", "kind")][1][-1] == "video_note"
    assert set(video_note.PREVIOUS_KINDS) == set(initial.ENUM_CHECKS[("generation", "kind")][1])


def test_life_revision_follows_the_video_note_one(scripts):
    revision = scripts.get_revision("0003")
    assert revision is not None and revision.down_revision == "0002"
    purposes = life.ENUM_CHECKS[("llm_call", "purpose")][1]
    assert purposes[-1] == "life" and purposes[:-1] == life.PREVIOUS_PURPOSES
    assert initial.ENUM_CHECKS[("llm_call", "purpose")][1] == life.PREVIOUS_PURPOSES


def test_personas_leads_revision_follows_the_life_one(scripts):
    revision = scripts.get_revision("0004")
    assert revision is not None and revision.down_revision == "0003"
    purposes = leads.ENUM_CHECKS[("llm_call", "purpose")][1]
    assert purposes[-1] == "passport" and purposes[:-1] == leads.PREVIOUS_PURPOSES
    assert life.ENUM_CHECKS[("llm_call", "purpose")][1] == leads.PREVIOUS_PURPOSES
    # The old memory is moved into the passport before its column is dropped.
    assert "jsonb_array_elements(c.memory)" in leads.MEMORY_TO_PASSPORT


def test_agents_revision_follows_the_personas_leads_one(scripts):
    revision = scripts.get_revision("0005")
    assert revision is not None and revision.down_revision == "0004"
    # Every old model column moves to its agent («Портретист» and the later «Внимание» and
    # «Критик кадра» had no column), and no column of the model is left behind.
    assert set(agents.COLUMN_AGENTS.values()) == {spec.key.value for spec in AGENTS} - {
        "appearance", "attention", "critic"}
    persona = Base.metadata.tables["persona"]
    assert "agents" in persona.columns
    assert not set(agents.COLUMN_AGENTS) & set(persona.columns.keys())
    for column, agent in agents.COLUMN_AGENTS.items():
        assert f"'{agent}', CASE WHEN btrim({column}) <> ''" in agents.MODELS_TO_AGENTS
        assert f"{column} = coalesce(agents -> '{agent}' ->> 'model', '')" in \
            agents.AGENTS_TO_MODELS
    assert "jsonb_strip_nulls" in agents.MODELS_TO_AGENTS


def test_attention_revision_follows_the_agents_one(scripts):
    revision = scripts.get_revision("0006")
    assert revision is not None and revision.down_revision == "0005"
    purposes = attention.ENUM_CHECKS[("llm_call", "purpose")][1]
    assert purposes[-1] == "attention" and purposes[:-1] == attention.PREVIOUS_PURPOSES
    assert leads.ENUM_CHECKS[("llm_call", "purpose")][1] == attention.PREVIOUS_PURPOSES
    kinds = attention.ENUM_CHECKS[("chat_event", "kind")][1]
    assert kinds[-1] == "attention" and kinds[:-1] == attention.PREVIOUS_KINDS
    assert initial.ENUM_CHECKS[("chat_event", "kind")][1] == attention.PREVIOUS_KINDS
    persona = Base.metadata.tables["persona"]
    assert {"attention", "attention_check_at"} <= set(persona.columns.keys())
    assert "attention_instant" in Base.metadata.tables["chat"].columns


def test_day_memory_revision_follows_the_attention_one(scripts):
    revision = scripts.get_revision("0007")
    assert revision is not None and revision.down_revision == "0006"
    assert day_memory.TABLES == ("chat_day", "chat_week")
    assert "day_notes" in Base.metadata.tables["chat"].columns
    # The full-text indexes of the migration are the models' ones, by name and column.
    model_indexes = {str(index.name): (index.table.name, index.expressions[0])
                     for index in FTS_INDEXES if index.table is not None}
    assert set(model_indexes) == set(day_memory.FTS_INDEXES)
    for name, (table, column) in day_memory.FTS_INDEXES.items():
        assert model_indexes[name][0] == table
        assert column in str(model_indexes[name][1])
    # The night agents get the subscription model and their new prompts.
    sql = day_memory.reset_night_agents_sql()
    for agent in day_memory.NIGHT_AGENTS:
        assert f"#- '{{{agent},model}}'" in sql and f"#- '{{{agent},prompt}}'" in sql
        assert REGISTRY[agent].model == "codex-sub/gpt-6.1-sol"
    assert sql.startswith("UPDATE persona SET agents = agents #- ")


def test_revisions_create_every_model_table_in_fk_order():
    assert set(TABLES) == set(Base.metadata.tables)
    position = {name: i for i, name in enumerate(TABLES)}
    for table in Base.metadata.tables.values():
        for fk in table.foreign_keys:
            if fk.use_alter:
                continue                    # persona.avatar_media_id is added at the end
            target = fk.column.table.name
            assert position[target] < position[table.name], f"{table.name} -> {target}"


def test_enum_checks_after_all_revisions_match_the_enums():
    expected = {}
    for table in Base.metadata.tables.values():
        for column in table.columns:
            if isinstance(column.type, Enum):
                expected[(table.name, column.name)] = (column.type.name,
                                                       tuple(column.type.enums))
    assert expected == ENUM_CHECKS


@pytest.mark.parametrize(("definition", "values"), [
    ("CHECK (((kind)::text = 'telegram_user'::text))", {"telegram_user"}),
    ("CHECK (((status)::text = ANY ((ARRAY['new'::character varying, "
     "'connected'::character varying])::text[])))", {"new", "connected"}),
    ("CHECK ((x = 'it''s'::text))", {"it's"}),
])
def test_check_values(definition, values):
    assert smoke.check_values(definition) == values


def test_expected_checks_cover_every_enum_column():
    expected = smoke.expected_checks(Base.metadata)
    assert expected[("channel", "ck_channel_channelstatus")] == {
        "new", "connected", "error", "disabled", "pending", "challenge"}
    assert ("chat_event", "ck_chat_event_eventkind") in expected
    assert len(expected) == len(ENUM_CHECKS)


def test_compare_checks_reports_missing_and_different():
    expected = {("t", "ck_t_a"): {"x", "y"}, ("t", "ck_t_b"): {"z"}}
    actual = {("t", "ck_t_a"): {"x"}, ("other", "ck_other"): {"q"}}
    problems = smoke.compare_checks(expected, actual)
    assert len(problems) == 2
    assert "ck_t_a" in problems[0] and "missing CHECK ck_t_b" in problems[1]
    assert smoke.compare_checks(expected, expected) == []


GOOD = {"SIM_PG_DISPOSABLE": "YES", "SIM_ENV": "test",
        "SIM_PG_TEST_URL": "postgresql+psycopg://u:p@127.0.0.1:5432/ci_sim_release_test"}


def test_require_disposable_accepts_the_ci_database():
    url = smoke.require_disposable(GOOD)
    assert url.database == "ci_sim_release_test"
    assert smoke.scratch_url(url).database == "ci_sim_release_test_migrations"


@pytest.mark.parametrize("override", [
    {"SIM_PG_DISPOSABLE": "no"},
    {"SIM_ENV": "prod"},
    {"SIM_PG_TEST_URL": ""},
    {"SIM_PG_TEST_URL": "postgresql+psycopg://u:p@db.example.com/sim"},
    {"SIM_PG_TEST_URL": "sqlite+aiosqlite:///x.db"},
])
def test_require_disposable_refuses_anything_else(override):
    with pytest.raises(SystemExit):
        smoke.require_disposable({**GOOD, **override})


def test_alembic_config_passes_the_url_to_env():
    cfg = smoke.alembic_config(make_url("postgresql+psycopg://u:secret@127.0.0.1/x"))
    assert cfg.attributes["database_url"] == "postgresql+psycopg://u:secret@127.0.0.1/x"


def test_no_refusals_revision_follows_the_day_memory_one(scripts):
    revision = scripts.get_revision("0008")
    assert revision is not None and revision.down_revision == "0007"
    assert "no_refusals" in Base.metadata.tables["chat"].columns


def test_channels_revision_follows_the_no_refusals_one(scripts):
    revision = scripts.get_revision("0009")
    assert revision is not None and revision.down_revision == "0008"
    # Instagram and WhatsApp in both kind CHECKs, the two login statuses, appended.
    assert channels.KINDS[:1] == channels.PREVIOUS_KINDS == \
        initial.ENUM_CHECKS[("channel", "kind")][1]
    assert channels.KINDS[1:] == ("instagram", "whatsapp")
    assert channels.STATUSES[:4] == channels.PREVIOUS_STATUSES == \
        initial.ENUM_CHECKS[("channel", "status")][1]
    assert channels.STATUSES[4:] == ("pending", "challenge")
    assert channels.ENUM_CHECKS[("client_identity", "channel_kind")] == ("channelkind",
                                                                        channels.KINDS)
    column = Base.metadata.tables["chat"].columns["external_thread_id"]
    assert column.nullable and column.type.length == 128


def test_initiative_revision_follows_the_channels_one(scripts):
    revision = scripts.get_revision("0010")
    assert revision is not None and revision.down_revision == "0009"
    kinds = initiative.ENUM_CHECKS[("chat_event", "kind")][1]
    previous = attention.ENUM_CHECKS[("chat_event", "kind")][1]
    assert kinds[:-1] == initiative.PREVIOUS_EVENT_KINDS == previous
    assert kinds[-1] == "initiative"
    assert "calls_out" in Base.metadata.tables["chat"].columns
    assert "voice_speed" in Base.metadata.tables["persona"].columns
    persona = Base.metadata.tables["persona"].columns
    assert {"call_recording", "call_recording_days"} <= set(persona.keys())
    call = Base.metadata.tables["call"].columns
    assert call["recording_key"].nullable and call["recording_key"].type.length == 255
    assert call["recording_s"].nullable
    assert "planned_contact" in initiative.TABLES


def test_calls_out_on_revision_follows_the_initiative_one(scripts):
    revision = scripts.get_revision("0011")
    assert revision is not None and revision.down_revision == "0010"
    column = Base.metadata.tables["chat"].columns["calls_out"]
    assert str(column.server_default.arg) == "true"      # her own tool: on by default


def test_stickers_revision_follows_the_calls_out_one(scripts):
    revision = scripts.get_revision("0012")
    assert revision is not None and revision.down_revision == "0011"
    column = Base.metadata.tables["message"].columns["sticker_id"]
    assert column.nullable and next(iter(column.foreign_keys)).use_alter
    assert {"doc_id", "set_id", "set_access_hash", "emoji", "faved"} <= set(
        Base.metadata.tables["persona_sticker"].columns.keys())


def test_client_merge_revision_follows_the_stickers_one(scripts):
    revision = scripts.get_revision("0013")
    assert revision is not None and revision.down_revision == "0012"
    kinds = client_merge.ENUM_CHECKS[("chat_event", "kind")][1]
    assert kinds[:-1] == client_merge.PREVIOUS_EVENT_KINDS == initiative.ENUM_CHECKS[
        ("chat_event", "kind")][1]
    assert kinds[-1] == "client_merged"
    assert client_merge.TABLES == ("client_distinct",)
    columns = Base.metadata.tables["client_distinct"].columns
    assert {fk.column.table.name for c in ("client_id", "other_id")
            for fk in columns[c].foreign_keys} == {"client"}


def test_follow_up_revision_follows_the_client_merge_one(scripts):
    revision = scripts.get_revision("0014")
    assert revision is not None and revision.down_revision == "0013"
    follow_up = Base.metadata.tables["chat"].columns["follow_up"]
    link = Base.metadata.tables["client"].columns["registration_link"]
    assert str(follow_up.server_default.arg) == "'{}'::jsonb"
    assert str(link.server_default.arg) == "''" and not link.nullable


def test_client_per_persona_revision_follows_the_follow_up_one(scripts):
    revision = scripts.get_revision("0015")
    assert revision is not None and revision.down_revision == "0014"
    table = Base.metadata.tables["client_identity"]
    persona = table.columns["persona_id"]
    assert not persona.nullable
    assert {fk.column.table.name for fk in persona.foreign_keys} == {"persona"}
    keys = {tuple(c.name for c in constraint.columns) for constraint in table.constraints
            if isinstance(constraint, UniqueConstraint)}
    assert keys == {client_per_persona.NEW_KEY}


def test_call_phone_sound_revision_follows_the_client_per_persona_one(scripts):
    """docs/calls.md «Живой звук»: off by default, so every persona keeps her sound."""
    revision = scripts.get_revision("0016")
    assert revision is not None and revision.down_revision == "0015"
    column = Base.metadata.tables["persona"].columns["call_phone_sound"]
    assert not column.nullable and str(column.server_default.arg) == "false"


def test_call_speed_starts_as_her_voice_speed(scripts):
    """docs/calls.md «Скорость в звонках»: every persona keeps the pace of her calls."""
    revision = scripts.get_revision("0017")
    assert revision is not None and revision.down_revision == "0016"
    module = revision.module
    assert module.COPY_PACE == "UPDATE persona SET call_speed = voice_speed"
    column = Base.metadata.tables["persona"].columns["call_speed"]
    assert not column.nullable and str(column.server_default.arg) == "1.0"


def test_canon_source_starts_as_invented(scripts):
    """docs/memory.md «Память Веры»: every fact so far was made up by the persona."""
    revision = scripts.get_revision("0018")
    assert revision is not None and revision.down_revision == "0017"
    columns = Base.metadata.tables["persona_canon"].columns
    assert str(columns["source"].server_default.arg) == "'invented'"
    assert not columns["source"].nullable and not columns["vera_event_ids"].nullable


def test_media_private_marks_the_wardrobe_photos(scripts):
    """docs/persona-life.md «Гардероб»: the photos the looks point to become private."""
    revision = scripts.get_revision("0019")
    assert revision is not None and revision.down_revision == "0018"
    assert "UPDATE media_asset SET private = true" in revision.module.MARK_WARDROBE
    assert "life->'wardrobe'" in revision.module.MARK_WARDROBE
    column = Base.metadata.tables["media_asset"].columns["private"]
    assert not column.nullable and str(column.server_default.arg) == "false"


def test_reaction_kind_follows_private_media(scripts):
    """docs/reply.md «Реакция»: `message.kind` allows `reaction`, the rows before stay."""
    revision = scripts.get_revision("0020")
    assert revision is not None and revision.down_revision == "0019"
    assert reaction_kind.ENUM_CHECKS[("message", "kind")][1][-1] == "reaction"


def test_films_follow_reaction_kind(scripts):
    """docs/persona-life.md «Фильмотека»: her films are a table, one film once per persona."""
    revision = scripts.get_revision("0021")
    assert revision is not None and revision.down_revision == "0020"
    assert films.TABLES == ("persona_film",)
    table = Base.metadata.tables["persona_film"]
    assert {"persona_id", "title", "title_key", "year", "genres", "source", "favorite"} <= set(
        table.columns.keys())


def test_her_own_manner_follows_films(scripts):
    """docs/writing.md «Своя манера»: `persona.writing`, a JSON object, `{}` — none."""
    revision = scripts.get_revision("0022")
    assert revision is not None and revision.down_revision == "0021"
    column = Base.metadata.tables["persona"].columns["writing"]
    assert not column.nullable and "'{}'::jsonb" in str(column.server_default.arg)


def test_call_clone_voice_follows_the_writing_revision(scripts):
    """docs/calls.md «Клон в звонке»: off by default, so every persona keeps her call voice."""
    revision = scripts.get_revision("0023")
    assert revision is not None and revision.down_revision == "0022"
    column = Base.metadata.tables["persona"].columns["call_clone_voice"]
    assert not column.nullable and str(column.server_default.arg) == "false"


def test_customer_identity_revision_keeps_persona_boundaries(scripts):
    revision = scripts.get_revision("0024")
    assert revision is not None and revision.down_revision == "0023"
    assert customer_identity.TABLES == ("customer_identity",)
    table = Base.metadata.tables["customer_identity"]
    assert {"provider", "subject", "customer_id"} <= set(table.columns.keys())
    assert not table.foreign_keys  # no persona client migration or destructive merge

"""Settings from the environment (prefix SIM_). Secrets have no working defaults."""
from __future__ import annotations

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SIM_", env_file=".env", extra="ignore")

    env: str = "dev"                                    # dev | test | prod
    # postgresql+psycopg://user:pass@host/db — SQLAlchemy and Procrastinate share it.
    database_url: str = "postgresql+psycopg://sim:sim@localhost:5432/sim"
    public_url: str = "http://localhost:8000"
    # Fernet key or comma-separated keys (first encrypts, all decrypt) for channel credentials.
    secret_key: str = ""
    media_dir: str = "/app/media"
    static_dir: str = "/app/static"
    session_ttl_h: int = 72
    cookie_secure: bool = True

    # Academy may request one narrowly scoped passport projection after a verified Telegram login.
    # Empty disables this independent service route; do not use an admin or Broker credential.
    academy_passport_key: SecretStr = Field(default_factory=lambda: SecretStr(""))

    # CISBI partner registration is disabled unless both key and exact Marina ID are supplied.
    cisbi_api_key: SecretStr = Field(default_factory=lambda: SecretStr(""))
    cisbi_marina_persona_id: int = Field(default=0, ge=0)
    cisbi_campaign: str = Field(default="", max_length=128)

    broker_url: str = "https://aib.zapleo.com"
    broker_project_key: str = ""
    broker_poll_budget_s: float = 300.0
    # One batch long poll per process for all Broker jobs (docs/broker.md §2a); off = poll each.
    broker_batch_wait: bool = True
    # In-flight Broker jobs per lane in one process, JSON in SIM_BROKER_MAX_INFLIGHT, merged over
    # the defaults in sim/adapters/broker/http.py (DEFAULT_INFLIGHT).
    broker_max_inflight: dict[str, int] = Field(default_factory=dict)
    broker_video_budget_s: float = 900.0
    # Chat routes (sim/adapters/broker/routing.py, docs/broker.md «Маршруты и фолбэк»): where a
    # call may go when its pinned model fails, comma lists of `provider/model` or
    # `chain:<capability>`, in order. Empty (default) = the pinned model only, no fallback.
    broker_text_fallback: str = ""
    broker_files_fallback: str = ""
    # Lane of subscription-pinned text calls, sent without the pin: "chat:batch" once
    # AIbroker#267 is deployed (the Broker rotates subscriptions → free → paid Gemini);
    # "" = the pin first, then the API lane.
    broker_text_lane: str = ""
    # Broker queue of text calls (`queue=`, B1); "" = not sent.
    broker_text_queue: str = ""
    # How long a pinned subscription may keep a call waiting before a fallback direction takes
    # it (only when SIM_BROKER_TEXT_FALLBACK names one).
    broker_subscription_budget_s: float = Field(default=600.0, ge=0)

    # Dashboard login: Telegram Login Widget of this bot; admins upserted from the id list.
    tg_login_bot_token: str = ""
    tg_login_bot_username: str = ""
    superadmin_telegram_ids: str = ""

    # Vera, the owner's memory (docs/memory.md, «Память Веры»): brain-search inside the server
    # and its internal secret. `vera_memory` maps a persona id to the Vera person whose own
    # messages that persona remembers as its life, JSON in SIM_VERA_MEMORY ({"2": 18}); a
    # persona not in it never reaches Vera. Server config on purpose: no dashboard admin turns
    # it on, no persona clone inherits it. Empty URL = off for everyone.
    vera_search_url: str = ""
    vera_internal_secret: str = ""
    vera_memory: dict[int, int] = Field(default_factory=dict)
    # Whose chat is the owner's own (docs/memory.md, «Звонок»): {persona id: the owner's
    # Telegram user id}, JSON in SIM_VERA_OWNERS. Set by the server only, never the dashboard:
    # a call outside the owner's chat gets no Vera facts (the scope of a source, Dot #8328).
    vera_owners: dict[int, str] = Field(default_factory=dict)
    vera_timeout_s: float = Field(default=10.0, gt=0, le=300)
    # Vera thinks (search + her answer + agent steps), not retrieval only: text chats only, a
    # call never asks Vera (the owner, 2026-12-06: «Дай Вере думать в переписках без лимита»).
    vera_think: bool = False
    # Voices cloned from a real person (sim/services/voices.py CLONED_VOICES) and the personas
    # that may speak with them, JSON in SIM_CLONED_VOICE_PERSONAS ({"voice_…": [2]}). Not listed =
    # no persona: an audit (2026-12-06) found the owner's cloned voice open to every persona.
    cloned_voice_personas: dict[str, list[int]] = Field(default_factory=dict)

    # Closed comparison is disabled until one existing owner ID and model are configured.
    dima_preview_owner_telegram_id: int = Field(default=0, ge=0)
    dima_preview_model: str = ""

    # The userbot's api_id / api_hash / StringSession / proxy live encrypted in
    # channel.credentials_enc (JSON), not in the environment.
    tg_min_send_interval_s: float = 1.5

    # Instagram Direct (docs/channels.md): the session lives encrypted in the channel, like
    # Telegram's. Poll pace (a conversation going on / normal / quiet or her night) and send caps
    # per account; a default proxy for accounts without one.
    ig_poll_active_s: float = 45.0
    ig_poll_interval_s: float = 120.0
    ig_poll_quiet_s: float = 300.0
    ig_hourly_cap: int = 60
    ig_daily_cap: int = 400
    ig_default_proxy: str = ""
    # Clips by links (TikTok, Reels, Shorts): the proxy yt-dlp goes through; empty = the
    # Instagram default proxy, if any (docs/reply.md, «Ролик по ссылке»).
    link_proxy: str = ""

    # WhatsApp through Evolution API v2 (infra/docker-compose.yml, profile `whatsapp`). Empty
    # URL or key = the service is not installed: the dashboard says so instead of failing.
    # `evolution_webhook_base` is where Evolution posts events, as seen from its container
    # (http://api:8000/api in compose); empty = `public_url` + /api.
    evolution_url: str = ""
    evolution_api_key: str = ""
    evolution_webhook_base: str = ""

    calls_enabled: bool = True
    telegram_video_calls_enabled: bool = True
    telegram_avatar_test_pattern: bool = False
    telegram_avatar_fictional_enabled: bool = False
    telegram_avatar_persona_id: int = 0
    telegram_avatar_chat_id: int = 0
    telegram_avatar_sha256: str = ""
    call_max_seconds: int = 540
    call_ring_min_s: float = 3.0
    call_ring_max_s: float = 7.0
    # The guard in the owner's own chat (sim/services/owner.py). Off: the owner, 2026-12-12, «в
    # чате со мной выключи проверку»; true brings back the full check, the evidence one included.
    owner_guard: bool = False
    # The model's `recall` of Vera during the owner's own call (docs/calls.md). Needs a Broker
    # that carries tool calls on /v1/live; off until that and an owner preview.
    call_live_recall: bool = False

    # Context window budget for the reply model, in estimated tokens (docs/context.md).
    context_budget_tokens: int = 60_000
    context_keep_recent_events: int = 60

    @property
    def superadmin_ids(self) -> list[int]:
        return [int(x) for x in self.superadmin_telegram_ids.replace(" ", "").split(",") if x]

    @property
    def is_prod(self) -> bool:
        return self.env == "prod"

    @property
    def whatsapp_ready(self) -> bool:
        return bool(self.evolution_url and self.evolution_api_key)

    @property
    def evolution_hooks_base(self) -> str:
        return (self.evolution_webhook_base or f"{self.public_url.rstrip('/')}/api").rstrip("/")


@lru_cache
def get_settings() -> Settings:
    return Settings()

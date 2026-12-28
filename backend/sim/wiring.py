"""The one place where ports get their adapters. Every process (api, worker, telegram) calls
`wire()` and gets the same `Deps`; nothing else constructs adapters."""
from __future__ import annotations

from dataclasses import dataclass

import procrastinate
from sqlalchemy.ext.asyncio import AsyncEngine

from sim.adapters.broker import BrokerAdapters
from sim.adapters.link_video import YtDlpLinkVideo
from sim.adapters.media_tools import FfmpegMediaTools
from sim.adapters.storage import LocalMediaStorage
from sim.adapters.vera import VeraMemory
from sim.channels.routing import DbChannelRouter
from sim.clock import SystemClock
from sim.config import Settings
from sim.db.session import make_engine, make_sessionmaker
from sim.services.deps import Deps
from sim.tasks.app import POOL_SIZE, make_app
from sim.tasks.queue import ProcrastinateQueue


@dataclass
class Wired:
    deps: Deps
    tasks_app: procrastinate.App
    broker: BrokerAdapters
    engine: AsyncEngine
    vera: VeraMemory | None = None

    async def aclose(self) -> None:
        await self.broker.aclose()
        if self.vera is not None:
            await self.vera.aclose()
        await self.engine.dispose()


def wire(settings: Settings, *, pool_size: int = 5, tasks_pool_size: int = POOL_SIZE) -> Wired:
    engine = make_engine(settings.database_url, pool_size=pool_size)
    broker = BrokerAdapters.from_settings(settings)
    tasks_app = make_app(settings, pool_size=tasks_pool_size)
    sessions = make_sessionmaker(engine)
    vera = (VeraMemory(settings.vera_search_url, settings.vera_internal_secret,
                       timeout_s=settings.vera_timeout_s)
            if settings.vera_search_url and settings.vera_memory else None)
    deps = Deps(
        settings=settings,
        sessions=sessions,
        clock=SystemClock(),
        llm=broker.llm,
        transcriber=broker.transcriber,
        speech=broker.speech,
        image_gen=broker.image,
        video_gen=broker.video,
        live=broker.live,
        video_live=broker.live,
        storage=LocalMediaStorage(settings.media_dir),
        tools=FfmpegMediaTools(),
        # Sends, receipts and statuses go to the queue of the chat's messenger.
        tasks=ProcrastinateQueue(tasks_app, router=DbChannelRouter(sessions)),
        links=YtDlpLinkVideo(settings.link_proxy or settings.ig_default_proxy),
        life_memory=vera,
        voice_reply=broker.voice_reply,
    )
    return Wired(deps=deps, tasks_app=tasks_app, broker=broker, engine=engine, vera=vera)

"""`recall`: the live model asks the persona's memory in the middle of the owner's own call
(docs/calls.md, «Вспомнить во время разговора»).

The model hears a question its prompt does not answer and calls the tool; the look-up runs in
its own task (the caller's audio keeps going up), and the answer goes back with
`send_tool_result`, so her next words are part of the same turn — no second reply, unlike a
typed turn pushed into the session. Nothing found, too slow or failed: the answer says so and
she says she does not remember. Only the chat that may see his memory gets the tool.

Every look-up — and the one made while the phone rang — goes into the call's transcript as a
line of `MEMORY` (what was asked, how much was found, from which days and events, how long it
took) and into the log: after a call it is clear whether a word of hers came from his memory
(call 39, 2026-12-12)."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

log = logging.getLogger(__name__)

RECALL_NAME = "recall"
RECALL_TOOL: dict[str, Any] = {
    "name": RECALL_NAME,
    "description": ("Вспомнить из своей настоящей жизни: поиск по твоим прошлым сообщениям. "
                    "Вызывай, когда спрашивают о твоей жизни, людях, событиях или планах, а в "
                    "промпте ответа нет."),
    "parameters": {"type": "object", "required": ["query"], "properties": {
        "query": {"type": "string", "description": "О чём вопрос, несколькими словами"}}},
}
RECALL_RULE = ("\n\n## Вспомнить во время разговора\nУ тебя есть инструмент recall. Спрашивают о "
               "твоей жизни, а в промпте ответа нет — вызови его и отвечай по найденному. "
               "Ничего не нашлось — скажи «не помню точно» или уточни, не выдумывай.")
RECALL_NOTHING = ("В памяти ничего не нашлось. Скажи, что не помнишь точно, или уточни вопрос; "
                  "не выдумывай.")
RECALL_WAIT_S = 3.5     # above the look-up's own limit: the model waits for the answer
RECALL_MAX = 20         # look-ups per call
MEMORY = "memory"       # the transcript's speaker of the look-ups (docs/calls.md)
NOTE_QUERY_CHARS = 120
# A found line of `sim.services.memory.life._lines`: «- 2026-12-12 [событие 619204]: текст».
SOURCE = re.compile(r"^- (\d{4}-\d{2}-\d{2}(?: \[событие \d+\])?|\[событие \d+\]):", re.M)


def memory_note(label: str, query: str, found: str, *, seconds: float | None = None,
                failed: str = "") -> str:
    """«Вспомнить «бот Веранды» → найдено 2: 2026-12-12 [событие 619204], …, 0.8 с»."""
    count = sum(1 for line in found.splitlines() if line.startswith("- "))
    sources = SOURCE.findall(found)
    if count:
        got = f"найдено {count}" + (f": {', '.join(sources)}" if sources else "")
    else:
        got = f"ничего ({failed})" if failed else "ничего не нашлось"
    took = f", {seconds:.1f} с" if seconds is not None else ""
    asked = " ".join(query.split())[:NOTE_QUERY_CHARS]
    return f"{label} «{asked}» → {got}{took}" if asked else f"{label}: {got}{took}"


class CallRecall:
    """The tool calls of one call. `lookup(query)` returns a ready section or "" """

    def __init__(self, lookup: Callable[[str], Awaitable[str]],
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self.lookup = lookup
        self.mono = monotonic
        self.send: Callable[[str, str], Awaitable[None]] | None = None
        self.note: Callable[[str], None] | None = None
        self.tasks: dict[str, asyncio.Task[None]] = {}
        self.count = 0

    def bind(self, send: Callable[[str, str], Awaitable[None]],
             note: Callable[[str], None] | None = None) -> None:
        """`send` answers the model; `note` writes a line of the call's transcript."""
        self.send = send
        self.note = note

    def asked(self, data: Mapping[str, Any]) -> None:
        call_id = str(data.get("id") or "")
        args = data.get("args")
        query = str(args.get("query") or "").strip() if isinstance(args, Mapping) else ""
        if data.get("name") != RECALL_NAME:
            query = ""
        self.count += 1
        if self.count > RECALL_MAX:
            query = ""
        self.tasks[call_id] = asyncio.create_task(self.answer(call_id, query))

    async def answer(self, call_id: str, query: str) -> None:
        found, failed, start = "", "", self.mono()
        if not query:
            failed = "без запроса"
        else:
            try:
                found = await asyncio.wait_for(self.lookup(query), RECALL_WAIT_S)
            except TimeoutError:            # never a silent model: it gets "nothing found"
                failed = "не успела"
            except Exception as exc:
                failed = f"ошибка {type(exc).__name__}"
        self.journal(memory_note("Вспомнить", query, found, seconds=self.mono() - start,
                                 failed=failed))
        try:
            if self.send is not None:
                await self.send(call_id, found or RECALL_NOTHING)
        except Exception as exc:            # the call goes on; the Broker ends a dead socket
            log.warning("call recall: answer not sent (%s)", type(exc).__name__)
        finally:
            self.tasks.pop(call_id, None)

    def journal(self, text: str) -> None:
        log.info("call recall: %s", text)
        if self.note is not None:
            self.note(text)

    def cancel(self, call_id: str) -> None:
        """The model dropped its question (the caller talked over it)."""
        task = self.tasks.pop(call_id, None)
        if task is not None:
            task.cancel()

    async def close(self) -> None:
        pending = list(self.tasks.values())
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        self.tasks.clear()

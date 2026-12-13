"""Bounded action history, persisted as JSON lines without a database."""

from __future__ import annotations

import json
import logging
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ActionTrigger:
    source: str = "system"
    rule_id: Optional[str] = None
    rule_name: Optional[str] = None
    reason: Optional[str] = None
    parent_id: Optional[int] = None
    origin: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {key: value for key, value in asdict(self).items() if value is not None}

    def follow_up(self, source: str, parent_id: int) -> ActionTrigger:
        return replace(self, source=source, parent_id=parent_id, origin=self.origin or self.source)


class ActionHistory:
    """Keep the latest records in memory and compact an append-only file periodically.

    Used by the application's event loop. Disk errors are reported to the service
    logger; recording an action must never replace its actual device result.
    """

    def __init__(
        self,
        path: Path,
        max_entries: int = 1000,
        on_record: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> None:
        self.path = path
        self.max_entries = max_entries
        self._records: deque[dict[str, Any]] = deque(maxlen=max_entries)
        self._next_id = 1
        self._disk_entries = 0
        self._on_record = on_record

    def load(self) -> None:
        """Restore retained entries and discard incomplete lines left by a crash."""
        self._records.clear()
        self._next_id = 1
        try:
            if self.path.exists():
                with self.path.open(encoding="utf-8") as stream:
                    for line in stream:
                        try:
                            record = json.loads(line)
                            if not self._valid_record(record):
                                continue
                        except (ValueError, TypeError):
                            continue
                        self._records.append(record)
                        self._next_id = max(self._next_id, record["id"] + 1)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._compact()
        except (OSError, UnicodeError):
            logger.exception("could not load action history at %s", self.path)

    @staticmethod
    def _valid_record(record: Any) -> bool:
        return (
            isinstance(record, dict)
            and isinstance(record.get("id"), int)
            and record["id"] > 0
            and all(
                isinstance(record.get(key), str)
                for key in ("timestamp", "completed_at", "entity_id", "name", "device")
            )
            and record.get("requested_state") in ("on", "off")
            and record.get("result") in ("success", "error", "cancelled")
            and isinstance(record.get("trigger"), dict)
            and isinstance(record["trigger"].get("source"), str)
        )

    def append(self, values: dict[str, Any]) -> int:
        record = {**values, "id": self._next_id}
        self._next_id += 1
        self._records.append(record)
        try:
            if self._disk_entries >= self.max_entries * 2:
                self._compact()
            else:
                with self.path.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(record, ensure_ascii=True) + "\n")
                self._disk_entries += 1
        except OSError:
            logger.exception("could not persist action #%s at %s", record["id"], self.path)
        if self._on_record is not None:
            self._on_record({"type": "action_logged", "action": record})
        return record["id"]

    def _compact(self) -> None:
        temporary = self.path.with_name(f"{self.path.name}.tmp")
        with temporary.open("w", encoding="utf-8") as stream:
            for record in self._records:
                stream.write(json.dumps(record, ensure_ascii=True) + "\n")
        temporary.replace(self.path)
        self._disk_entries = len(self._records)

    def list(
        self,
        *,
        limit: int = 100,
        before: Optional[int] = None,
        entity_id: Optional[str] = None,
        device: Optional[str] = None,
        source: Optional[str] = None,
        result: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        records = []
        for record in reversed(self._records):
            if before is not None and record["id"] >= before:
                continue
            if entity_id is not None and record["entity_id"] != entity_id:
                continue
            if device is not None and record["device"] != device:
                continue
            if source is not None and record["trigger"]["source"] != source:
                continue
            if result is not None and record["result"] != result:
                continue
            records.append(record)
            if len(records) >= limit:
                break
        return records

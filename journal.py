import json
import os
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock


class Journal:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch()
        self.lock = Lock()

    def record(self, notification, outcome):
        entry = {
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "channel": notification.channel,
            "recipient": notification.recipient,
            "status": outcome.status,
        }
        with self.lock, self.path.open("a", encoding="utf-8", newline="\n") as file:
            file.write(json.dumps(entry, ensure_ascii=False) + "\n")
            file.flush()
            os.fsync(file.fileno())
        return entry

    def recent(self, limit=30):
        entries = deque(maxlen=limit)
        with self.lock, self.path.open("r", encoding="utf-8") as file:
            for line in file:
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(entry, dict) and {"at", "channel", "recipient", "status"} <= entry.keys():
                    entries.append(entry)
        return list(reversed(entries))

import json
import logging

logger = logging.getLogger("igwa.voice")


def log(event: str, session_id: str, *, level: int = logging.INFO, **metrics: object) -> None:
    logger.log(level, json.dumps({"event": event, "session_id": session_id, **metrics}))

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class BiliDynamic:
    dynamic_id: str
    text: str
    url: str
    timestamp: int  # unix seconds
    author: str | None = None
    image_urls: list[str] = field(default_factory=list)

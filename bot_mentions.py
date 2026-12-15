import re
from typing import Optional

_MENTION_RE = re.compile(r"(?<![\w.])@(?:r3dster_bot|redster_bot|redsterbot|redster|r3dster)\b", re.IGNORECASE)


def _strip_bot_mention(text: str) -> Optional[str]:
    """If `text` mentions the bot, return it with the mention removed.

    Returns None when the message does not mention the bot. Catches
    mentions anywhere in the text ("hey @R3dSter_Bot ..."); a leading
    mention is already handled by redster.parse_redster_message().
    """
    if not text:
        return None
    m = _MENTION_RE.search(text)
    if not m:
        return None
    return (text[:m.start()] + text[m.end():]).strip(" \t,!:.")

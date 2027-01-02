"""P1, guardrails: the check points (a pass-through stand-in until M4).

M4 builds the real checks behind these functions (Clearbuy 11.14, 14.3).
Until then each one returns its input unchanged. Like every stand-in, it
lives behind this one small module, so M4 replaces this file only.
"""


def check_stream_chunk(text: str) -> str:
    """Check one chunk of a streamed reply, before it is saved (item 192).

    The writer, replies.py, calls this first, so each chunk is checked once
    and blocked text is never stored.

    Returns:
        The text to save: today, the text unchanged.
    """
    return text

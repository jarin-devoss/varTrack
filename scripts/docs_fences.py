"""
mkdocs hook: a fence the docs tests read, such as ```yaml data fails or ```cue schema nested, is shown as the plain
language fence it is (```yaml, ```cue). The renderer takes only one word after the backticks, and a fence it does not
take pairs the closing fence of the one before with the opening of the next, which turns text between them into code.
"""
import re

_FENCE = re.compile(r"^(?P<indent>[ \t]*)(?P<ticks>`{3,})(?P<lang>[A-Za-z0-9_+-]+)[ \t]+\S.*$", re.MULTILINE)


def on_page_markdown(markdown, **_kwargs):
    return _FENCE.sub(lambda m: f"{m['indent']}{m['ticks']}{m['lang']}", markdown)

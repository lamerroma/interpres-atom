"""How languages write numbers, and a cautious guess of the source language.

Only the marks inside numbers matter here.  The guess is used when the user
left "Автовизначення": it answers "English", "Ukrainian" or "" (unknown),
and unknown is a normal answer: then "1,234" stays ambiguous.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

NBSP = "\u00a0"


@dataclass(frozen=True)
class NumberFormat:
    decimal: str
    group: str


_POINT = NumberFormat(".", ",")          # 1,234.5
_SPACE = NumberFormat(",", NBSP)         # 1 234,5
_DOT_GROUPS = NumberFormat(",", ".")     # 1.234,5

_FORMATS = {
    **dict.fromkeys(("english", "en", "англійська", "chinese", "japanese", "korean",
                     "hebrew", "hindi", "thai"), _POINT),
    **dict.fromkeys(("ukrainian", "uk", "українська", "russian", "bulgarian", "belarusian",
                     "polish", "czech", "slovak", "french", "hungarian", "finnish", "swedish",
                     "norwegian", "lithuanian", "latvian", "estonian"), _SPACE),
    **dict.fromkeys(("german", "italian", "spanish", "portuguese", "dutch", "danish",
                     "turkish", "greek", "romanian", "indonesian", "croatian", "serbian",
                     "slovenian"), _DOT_GROUPS),
}


def is_auto(lang: Optional[str]) -> bool:
    return (lang or "").strip().lower() in ("", "auto")


def number_format(lang: Optional[str]) -> Optional[NumberFormat]:
    """The marks used in ``lang``; None if the language is not listed."""
    return _FORMATS.get((lang or "").strip().lower())


# words that are frequent in English and rare in other Latin-script languages
_ENGLISH = re.compile(r"\b(?:the|and|of|with|was|were|are|shall|must|from|should|has|have|been|"
                      r"which|this|that|not|between|during)\b", re.IGNORECASE)
# without the dotless i: re.IGNORECASE makes it equal to "i"
_OTHER_LATIN = re.compile(
    r"\b(?:der|die|das|und|ist|mit|nicht|von|le|la|les|et|est|des|une|el|los|las|del|para|que|"
    r"il|di|che|per|het|een|van|og|och|att|som|jest|nie|się|oraz|dla|není|jsou|pro|este|"
    r"și|bir|ve|için)\b|[ąćęłńśźżčěřšťůžäöüßñãõçğşțăåæø]", re.IGNORECASE)


def detect(text: str) -> str:
    """"Ukrainian", "English" or "" if it is not clear."""
    cyrillic = len(re.findall(r"[а-яіїєґ]", text, re.IGNORECASE))
    latin = len(re.findall(r"[a-z]", text, re.IGNORECASE))
    if cyrillic > latin:
        return "Ukrainian" if re.search(r"[іїєґ]", text, re.IGNORECASE) else ""
    english, other = len(_ENGLISH.findall(text)), len(_OTHER_LATIN.findall(text))
    return "English" if english and english > 3 * other else ""

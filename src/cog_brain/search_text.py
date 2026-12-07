"""One tokenizer for every lexical path.

SQLite FTS5, Qdrant's sparse BM25 and the markdown fallback all call this module on
both sides — indexing and query building. Neither FTS5's ``unicode61`` splitter nor
fastembed's ``Qdrant/bm25`` folds Russian inflection, so «решения» never matched
«решение»; here every token is casefolded, ё→е, stopword-filtered and stemmed the
same way wherever it travels.

The stemmer is deliberately small: reflexive «ся/сь» first, then one ending at a
time until none fits — a regular declension ending (longest first), an infinitive
«-ть» after a vowel, a soft sign or past-tense «-л» — each stripped only while at
least ``MIN_STEM`` characters remain. Every stripped ending is Cyrillic, so English
words, identifiers, digits and words of up to three letters pass through unchanged.
"""
from __future__ import annotations

import re
import zlib
from collections import Counter
from functools import lru_cache
from itertools import pairwise

from cog_brain import config

MIN_STEM = 3
_VOWELS = "аеиоуыэюя"
_REFLEXIVE = ("сь", "ся")
# last letter -> declension endings to try, longest first (adjective and noun forms)
_ENDINGS = {
    "й": ("ей", "ой", "ый", "ий", "й"),
    "я": ("ая", "яя", "я"),
    "е": ("ое", "ее", "ые", "ие", "е"),
    "о": ("ого", "его", "о"),
    "у": ("ому", "ему", "у"),
    "ю": ("ую", "юю", "ю"),
    "ы": ("ы",),
    "и": ("ими", "ыми", "ами", "ями", "и"),
    "м": ("ям", "ам", "им", "ым", "ем", "ом"),
    "х": ("ях", "ах", "ых", "их"),
    "в": ("ов", "ев"),
    "а": ("а",),
}

_RU = """
а б в г д е ж з и й к л м н о п р с т у ф х ц ч ш щ ъ ы ь э ю я
без безо в во до для за из изо к ко на над о об обо от ото перед по под подо при про с со у через
между среди около против вдоль вокруг кроме после прежде сквозь благодаря насчет относительно спустя
и а но да или либо же ли бы пусть хоть ведь вот мол дескать якобы именно просто даже также тоже
только лишь вроде значит итого как так чем столь насколько пока однако впрочем причем притом зато
потому поэтому поскольку оттого если то тогда когда чтобы чтоб что будто
я ты он она оно мы вы они меня тебя его ее нас вас их мне тебе ему ей им мной мною тобой тобою ею ими
себя себе собой собою
мой моя мое мои моего моей моем моему моими моих
твой твоя твое твои твоего твоей твоем твоему твоими твоих
свой своя свое свои своего своей своем своему своими своих
наш наша наше наши нашего нашей нашем нашему нашими наших
ваш ваша ваше ваши вашего вашей вашем вашему вашими ваших
сам сама само сами самого самом самому самой самими самих саму
этот эта это эти этого этой этом этому этими этих
тот та то те того той тому тем теми тех ту
такой такая такое такие такого таком такому такими таких такую таков такова таково таковы
весь вся все всего всей всем всеми всех всему всею всю
всякий всякая всякое всякие всякого всякой всяком всякому всякими всяких
каждый каждая каждое каждые каждого каждой каждом каждому каждым каждую
любой любая любое любые любого любом любому любыми любую любых
другой другая другое другие другого другом другому другими другую других
иной иная иное иные иного ином иному иными иных
один одна одно одни одного одной одном одному одним одними одну одних
самый самая самое самые самого самой самом самому самыми самых самую
кто что кем чем ком кому кого чему
какой какая какое какие какого каком какому какими каких которую
чей чья чьи чьего чьему чьими чьих
который которая которое которые которого котором которому которыми которых которую
где куда откуда почему зачем сколько отчего
никто ничто никого ничего никому ничему никем ничем некого нечего некому нечему
некто нечто некоторый некоторая некоторое некоторые некоторого некоторой некоторым некоторыми
некоторых некоторому
быть был была было были буду будешь будет будем будете будут будь есть нет
может могут мог могла могли можно нельзя надо нужно необходимо
имеет имеют имел имела имели имеем имеете имеешь имеется
очень более менее наиболее совсем весьма слишком почти
сейчас теперь потом затем здесь тут там отсюда всегда никогда иногда
уже еще не ни например др пр тп
"""

_EN = """
a an the and or but if then else when while of to in on at by for with from as is are was were be
been being am do does did done have has had having i you he she it we they me him her us them
my your his its our their this that these those there here what which who whom whose why how
not no nor so than too very can will just should would could may might must shall
also any all some such only own same etc
s t d ll m re ve don didn doesn isn aren wasn weren hasn haven hadn won wouldn couldn shouldn
"""

STOPWORDS = frozenset(_RU.split() + _EN.split())

_WORD = re.compile(r"\w+")


def _shorter(word: str) -> str | None:
    """The word minus one declension ending or marker, or None when nothing may go."""
    for ending in _ENDINGS.get(word[-1], ()):
        if len(word) - len(ending) >= MIN_STEM and word.endswith(ending):
            return word[: -len(ending)]
    if len(word) >= MIN_STEM + 2 and word.endswith("ть") and word[-3] in _VOWELS:
        return word[:-2]                # infinitive: «делать» → «дела»
    if len(word) > MIN_STEM and word[-1] in "ьл":
        return word[:-1]                # «ночь» → «ноч», «делал» → «дела»
    return None


@lru_cache(maxsize=65536)
def stem(word: str) -> str:
    """Light Russian suffix stem; Latin words, identifiers and digits come back unchanged."""
    if len(word) >= MIN_STEM + 2 and word.endswith(_REFLEXIVE):    # «настроиться» → «настроить»
        word = word[:-2]
    while (shorter := _shorter(word)) is not None:
        word = shorter
    return word


def tokenize(text: str) -> list[str]:
    """Ordered content stems of ``text``: what every lexical backend indexes."""
    return [stem(word) for word in _WORD.findall(text.casefold().replace("ё", "е"))
            if word not in STOPWORDS]


def terms(text: str) -> list[str]:
    """Distinct content stems of a query, in order of first appearance."""
    return list(dict.fromkeys(tokenize(text)))


def matched(terms: list[str], tokens) -> list[str]:
    """Query terms present in a chunk's tokens; the final term also matches by prefix."""
    if not terms:
        return []
    present = set(tokens)
    found = [term for term in terms[:-1] if term in present]
    last = terms[-1]
    if last in present or any(token.startswith(last) for token in present):
        found.append(last)
    return found


def fts_query(terms: list[str], *, exact: bool) -> str:
    """FTS5 MATCH expression over a stemmed column: every term (AND) or any term (OR).
    The final term also matches by prefix, so an unfinished last word still hits."""
    operator = " AND " if exact else " OR "
    quoted = [f'"{term}"' for term in terms]
    quoted[-1] += "*"
    return operator.join(quoted)


# Qdrant/bm25's constants: the server-side IDF modifier supplies the rest of BM25.
BM25_K1, BM25_B, BM25_AVG_LEN = 1.2, 0.75, 256.0


def token_id(term: str) -> int:
    return zlib.crc32(term.encode("utf-8"))


def sparse(tokens: list[str]) -> tuple[list[int], list[float]]:
    """Document sparse vector: the BM25 term-frequency part per stemmed token."""
    norm = BM25_K1 * (1 - BM25_B + BM25_B * len(tokens) / BM25_AVG_LEN)
    weights = {token_id(term): count * (BM25_K1 + 1) / (count + norm)
               for term, count in Counter(tokens).items()}
    indices = sorted(weights)
    return indices, [weights[index] for index in indices]


def sparse_query(terms: list[str]) -> tuple[list[int], list[float]]:
    """Query sparse vector: each distinct term once, weight 1 (IDF is applied by the server)."""
    indices = sorted({token_id(term) for term in terms})
    return indices, [1.0] * len(indices)


def reranker() -> str:
    """Resolved ``COG_BRAIN_RERANKER``: ``""`` (off), ``"lexical"``, or an unsupported name."""
    value = config.RERANKER.strip().lower()
    return "" if value == "off" else value


def rerank_score(terms: list[str], matched_terms: list[str], text: str,
                 title: str, heading: str) -> float:
    """Dependency-free reranker of one candidate against the query's content terms:
    term coverage, plus bonuses for adjacent query phrases and for terms found in the
    note title (0.5) or the heading path (0.25)."""
    wanted = set(terms)
    if not wanted:
        return 0.0
    pairs = set(pairwise(tokenize(text)))
    phrase = sum(pair in pairs for pair in pairwise(terms)) / (len(terms) - 1 or 1)
    return (len(matched_terms) / len(terms)
            + 0.5 * phrase
            + 0.5 * len(wanted & set(tokenize(title))) / len(terms)
            + 0.25 * len(wanted & set(tokenize(heading))) / len(terms))

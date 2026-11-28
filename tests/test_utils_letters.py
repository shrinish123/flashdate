import sys
from copy import deepcopy
from typing import Any

import pytest
import regex as re

from flashdate.conf import settings
from flashdate.data import languages_info
from flashdate.languages import dictionary as dictionary_module
from flashdate.languages import locale as locale_module
from flashdate.languages.loader import default_loader
from flashdate.languages.locale import Locale, _Vocabulary
from flashdate.timezone_parser import _prefix_tree_pattern
from flashdate.utils import normalize_unicode
from flashdate.utils.letters import (
    ascii_letters_matched,
    case_variants,
    has_known_case,
    is_letter_free,
    is_single_alternative,
    letter_key,
    matched_letters,
    possible_words,
    required_letters,
    requires_letter,
    words,
)
from flashdate.utils.letters import letters as letters_of


@pytest.mark.parametrize(
    "text",
    ["", "2023-11-05", "12:30 +05:30", "٢٠٢٣/١١", "— 5 · 7", "①²", "1 2\t3\n"],
)
def test_text_without_letters_is_letter_free(text: str) -> None:
    assert is_letter_free(text)


@pytest.mark.parametrize(
    "text",
    ["a", "Z", "5pm", "年", "é", "ß", "ͅ", "Ⓐ", "ⓐ", "Ⅰ", "ı", "İ", "K", "ª"],
)
def test_text_with_letters_or_case_is_not_letter_free(text: str) -> None:
    assert not is_letter_free(text)


@pytest.mark.parametrize(
    "pattern",
    [
        r"(\d++[.,]?\d*+) days? ago",
        r"^(?:(?P<n>\d++[.,]?\d*+) day ago|in (?P<n>\d+) days)$",
        r"(?<=\A|\W|_)(?:12\s+)?noon(?=\Z|\W|_)",
        r"(?<=\A|\W|_)a\.m\.?(?=\Z|\W|_)",
        r"(?!(?<=\d)\d)(年|月)",
        r"x{2,3}",
        r"\bat ([01]?\d|2[0-3])h\b(?!\s+ago\b)",
        r"a\w",
        r".x",
        r"[^a]b",
    ],
)
def test_patterns_that_require_a_letter(pattern: str) -> None:
    assert requires_letter(pattern)


@pytest.mark.parametrize(
    "pattern",
    [
        r"\d+",
        r"a?",
        r"a*",
        r"a{0,2}",
        r"a{,2}",
        r"(?:a|\d)",
        r"(?=a)\d",
        r"[a-z]+",
        r"\w+",
        r".",
        r"",
        r"a|",
        r"(?:a|b)?",
        r"(a|b)*c?",
        r"\.",
        # Syntax that is not read is not trusted.
        r"(?i)a",
        r"\p{L}",
        r"(?:ab){e<=1}",
        r"x}",
        r"(a",
        r"a)",
        r"[a",
        r"a\n",
        r"(?<x>a)",
        r"(?>a)",
        r"(?P=n)a",
    ],
)
def test_patterns_that_may_not_require_a_letter(pattern: str) -> None:
    assert not requires_letter(pattern)
    assert required_letters(pattern) == ()


def test_required_letters_of_alternatives() -> None:
    # Every alternative has an "a".
    (required,) = required_letters(r"\d+ day ago|in \d+ days|\d+ hour ago")
    assert required == {"a", "A"}
    # One letter of each alternative is enough.
    (required,) = required_letters(r"\d+ day ago|in \d+ weeks|\d+ hour")
    for alternative in ("dayago", "inweeks", "hour"):
        assert required & set(alternative)
    assert required_letters(r"x(?=abc)y*z") == (frozenset("xX"), frozenset("zZ"))


@pytest.mark.parametrize(
    ("pattern", "letters"),
    [
        (r"(\d+) days? ago", "daysgo"),
        (r"(\d+):[ae]\b", "ae"),
        (r"x(?=abc)(?<!q)y", "xy"),
        (r"[.,]\d\s\W\b", ""),
        (r"[]a-]", "a"),
        (r"[1-9]h", "h"),
        (r"年|月", "年月"),
    ],
)
def test_matched_letters(pattern: str, letters: str) -> None:
    assert matched_letters(pattern) == frozenset(letters)


@pytest.mark.parametrize(
    "pattern",
    [r"a.", r"\w", r"\Dx", r"[^a]", r"[a-c]", r"\S", r"[\w]", r"\x41", r"(?i)a"],
)
def test_patterns_that_may_match_any_letter(pattern: str) -> None:
    assert matched_letters(pattern) is None


def test_letter_key() -> None:
    assert letter_key("2023-11-05T08:15:30Z") == {"T", "Z"}
    assert letter_key("12:30") == frozenset()
    # Letters that match ignoring case have variants in common.
    assert letter_key("eſt") >= {"e", "s", "S", "t"}
    assert case_variants("ς") & case_variants("σ")
    assert case_variants("K") & case_variants("k")


@pytest.mark.parametrize("language", ["en", "fr", "de", "ru", "ja", "ar", "fi", "hi"])
def test_patterns_do_not_match_text_without_their_required_letters(
    language: str,
) -> None:
    locale = default_loader.get_locale(language)
    dictionary = locale._get_dictionary(settings)
    patterns = [
        next(iter(simplification))
        for simplification in locale._get_simplifications(settings=settings)
    ]
    patterns.extend(locale._get_relative_translations(settings=settings))
    patterns.append(dictionary._get_split_relative_regex_cache())
    patterns.append(dictionary._get_match_relative_regex_cache())
    texts = [
        "2023-11-05t08:15:30z",
        "5 march 2023",
        "3 days ago",
        "in 2 weeks",
        "le 5 janvier 2020 à 10h30",
        "vor 3 tagen",
        "5 ноября 2023 г.",
        "2020年3月5日 午後3時",
        "منذ 3 أيام",
        "12:30",
        "noon",
        "tonight",
        "a.m.",
        "1h30",
        "eſt",
        "K",
    ]
    for pattern in patterns:
        assert not pattern.flags & re.VERBOSE
        required = required_letters(pattern.pattern)
        for text in texts:
            if any(letters.isdisjoint(letter_key(text)) for letters in required):
                assert not pattern.search(text), (pattern.pattern, text)


def test_few_texts_are_remembered() -> None:
    # A date string can be a whole text, so only the last few are kept.
    texts = [f"word{'x' * number} 5 2020" for number in range(100)]
    for remembered in (words, letters_of):
        remembered.cache_clear()
        for text in texts:
            assert remembered(text) == remembered.__wrapped__(text)
        assert remembered.cache_info().currsize <= 16


def test_words() -> None:
    # Digits and underscores tell words apart, like spaces and punctuation.
    assert words("5pm 3rd_of März, 2020 at10") == {"pm", "rd", "of", "März", "at"}
    assert words("2023-11-05 12:30") == frozenset()


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        (r"\d++[.,]?\d*+ days? ago", "day days ago"),
        (r"in \d+ weeks' time", "in weeks time"),
        (r"(?<=\A|\W|_)(?:12\s+)?noon(?=\Z|\W|_)", "noon"),
        (r"a\.m\.?", "a m"),
        (r"(\d+)h(\d+)", "h"),
        (r"x\s*y", "x y xy"),
        (r"centur(?:y|ies)", "century centuries"),
        (r"this ((?:early )?morning|afternoon)", "this early morning afternoon"),
        (r"(\d+)(?:st|nd|rd|th) day", "st nd rd th day"),
        (r"[ae]b", "ab eb"),
        (r"年|月", "年 月"),
        (r"abc? de", "ab abc de"),
        (r"ab(?:c|d)ef g", "abcef abdef g"),
        (r"^noon$|^mid ?night$", "noon mid night midnight"),
        (r"a]b", "a b"),
    ],
)
def test_possible_words(pattern: str, expected: str) -> None:
    assert possible_words(pattern) == frozenset(expected.split())


@pytest.mark.parametrize(
    "pattern",
    [
        r"\w+",
        r"a.",
        r"[a-z]",
        r"[^a]",
        r"(?:ha)+",
        r"x*y",
        r"a{2}",
        r"\S",
        r"(a)\1",
        r"(?i)a",
        r"\p{L}",
        r"[!-~]",
        r"(a",
        r"a)",
        r"abc*",
        r"ab{2}",
        r"ab{x",
        r"ab}c",
        r"(?x)a b",
        r"(?x: a b )",
        r"a(?#b)c",
    ],
)
def test_patterns_that_may_match_any_word(pattern: str) -> None:
    assert possible_words(pattern) is None


@pytest.mark.parametrize("pattern", [r"(?x)a b", r"(?x: a b )", r"(?ix)a", r"(?s-x:a)"])
def test_patterns_with_flags_of_their_own_are_not_read(pattern: str) -> None:
    # Reading a pattern as text does not see its flags, so the ones that
    # could set the flag to ignore whitespace must be the ones not read.
    assert possible_words(pattern) is None
    assert matched_letters(pattern) is None
    assert required_letters(pattern) == ()


def test_literals_before_a_quantifier() -> None:
    # Characters that follow each other are read together, except the one
    # that a quantifier repeats.
    assert required_letters(r"abc?") == (
        frozenset("aA"),
        frozenset("bB"),
    )
    assert required_letters(r"ab+c*") == (frozenset("aA"), frozenset("bB"))
    assert matched_letters(r"ab+c{0,2}$") == frozenset("abc")
    assert matched_letters(r"^a\.b]c") == frozenset("abc")
    assert required_letters(r"x{2}") == (frozenset("xX"),)
    assert required_letters(r"ab{x") == ()


def test_is_single_alternative() -> None:
    assert is_single_alternative(r"(?<=\A|\W|_)dopoledne(?=\Z|\W|_)")
    assert is_single_alternative(r"(?<=\A|\W|_)(?:a|b)c(?=\Z|\W|_)")
    # Only the first alternative has to start at the start of a word.
    assert not is_single_alternative(r"(?<=\A|\W|_)devet|deviti(?=\Z|\W|_)")
    assert not is_single_alternative(r"(a")


@pytest.mark.parametrize(
    "language", ["en", "fr", "de", "es", "it", "pt", "nl", "pl", "ru", "cs", "tr", "fi"]
)
def test_locale_is_not_applicable_to_text_with_a_foreign_word(language: str) -> None:
    locale = default_loader.get_locale(language)
    dictionary = locale._get_dictionary(settings)
    texts = [
        "5 march 2023",
        "3 days ago",
        "le 5 janvier 2020 à 10h30",
        "vor 3 tagen",
        "hace 3 días",
        "5 ноября 2023 г.",
        "dopoledne 472 xdeviti",
        "восемь дней назад",
        "2 settimane fa",
        "out of stock",
        "5pm",
        "3rd",
        "1h30",
        "xmay 5",
        "may5",
        "5may",
        "may_5",
        "dayſ ago",
        "n/a",
        "12:30",
    ]
    for text in texts:
        prepared = locale._prepare_to_simplify(
            normalize_unicode(locale._translate_numerals(text))
        )
        foreign = locale._has_foreign_word(prepared, settings, dictionary)
        locale._last_split = None
        applicable = locale.is_applicable(text, settings=settings)
        locale._last_split = None
        tokens = locale._split_simplified(text, settings, dictionary)
        assert tokens is not None
        assert applicable == dictionary.are_tokens_valid(tokens), (language, text)
        if foreign:
            assert not applicable, (language, text)


def test_locale_follows_skip_tokens_that_change_in_place() -> None:
    locale = default_loader.get_locale("en")
    text = "5 xx march 2024"
    changed = settings.replace(SKIP_TOKENS=["t"])
    assert locale.translate(text, settings=changed) == "5  xx  march 2024"
    changed.SKIP_TOKENS.append("xx")
    assert locale.translate(text, settings=changed) == "5 march 2024"
    assert locale.is_applicable(text, settings=changed)
    changed.SKIP_TOKENS.remove("xx")
    assert locale.translate(text, settings=changed) == "5  xx  march 2024"
    assert not locale.is_applicable(text, settings=changed)


def test_words_are_checked_first_for_any_settings_with_the_same_vocabulary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    locale = default_loader.get_locale("en")
    first = settings.replace(TIMEZONE="UTC")
    second = settings.replace(TIMEZONE="EST")
    assert first is not second
    assert not locale.is_applicable("5 janvier 2020", settings=first)

    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("the dictionary should not be needed")

    monkeypatch.setattr(type(locale), "_get_dictionary", fail)
    assert not locale.is_applicable("5 janvier 2020", settings=second)
    assert not locale.is_applicable("5 janvier 2020", settings=first)


def test_foreign_words_are_remembered_once_for_all_vocabularies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remembered: dict[str, int] = {}
    monkeypatch.setattr(locale_module, "_WORDS", remembered)
    calls: list[tuple[str, str]] = []

    def matcher(name: str, *matched: str) -> Any:
        def match(word: str) -> object:
            calls.append((name, word))
            return word if word in matched else None

        return match

    english = (matcher("en", "march", "may"), 1, 2, frozenset[str]())
    french = (matcher("fr", "mars", "mai"), 4, 8, frozenset[str]())
    unnumbered = (matcher("no", "march"), 0, 0, frozenset[str]())
    for _ in range(3):
        assert not locale_module._has_foreign_word("5 march 2020", *english)
        assert locale_module._has_foreign_word("5 mars 2020", *english)
        assert locale_module._has_foreign_word("5 march 2020", *french)
        assert not locale_module._has_foreign_word("5 mars 2020", *french)
        assert not locale_module._has_foreign_word("5 march 2020", *unnumbered)
        assert locale_module._has_foreign_word("5 mars 2020", *unnumbered)
    # Each vocabulary is asked about a word once, unless it has no bits.
    assert sorted(calls) == sorted(
        [("en", "march"), ("en", "mars"), ("fr", "march"), ("fr", "mars")]
        + [("no", "march"), ("no", "mars")] * 3
    )
    assert remembered == {"march": 1 | 8, "mars": 2 | 4}

    monkeypatch.setattr(locale_module, "_MAX_WORDS", 5)
    for number in range(40):
        word = "word" + "x" * number
        assert locale_module._has_foreign_word(f"5 {word} 2020", *english)
        assert len(remembered) <= 5
        assert remembered[word] == 2

    # A run of letters of any length is not kept.
    longest = "y" * locale_module._MAX_WORD_LENGTH
    for _ in range(2):
        assert locale_module._has_foreign_word(f"5 {longest} 2020", *english)
        assert locale_module._has_foreign_word(f"5 {longest}y 2020", *english)
    assert remembered.get(longest) == 2
    assert longest + "y" not in remembered
    assert calls.count(("en", longest)) == 1
    assert calls.count(("en", longest + "y")) == 2


def test_simplifications_are_not_remembered_for_texts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remembered: dict[Any, Any] = {}
    monkeypatch.setattr(locale_module, "_SIMPLIFICATIONS", remembered)
    locale = default_loader.get_locale("en")
    date_string = "5 march 2020"
    letters = (
        "".join(map(chr, range(0x0430, 0x0430 + 32))) + "abcdefghijklmnopqrstuvwxyz"
    )
    text = f"{letters} abcdefg {date_string}"
    assert (
        len(letter_key(date_string))
        <= locale_module._MAX_LETTERS
        < len(letter_key(text))
    )
    for _ in range(2):
        simplified = locale._simplify(date_string, settings=settings)
        assert remembered
        kept = dict(remembered)
        assert locale._simplify(text, settings=settings).endswith(simplified)
        assert remembered == kept


@pytest.mark.parametrize("language", ["en", "fr", "de", "es", "ru", "fi"])
def test_what_is_remembered_does_not_change_what_a_locale_gives(
    monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    locale = default_loader.get_locale(language)
    texts = [
        "5 march 2023",
        "March 5, 2023 10:30 PM",
        "3 days ago",
        "le 5 janvier 2020 à 10h30",
        "vor 3 tagen",
        "hace 3 días",
        "5 ноября 2023 г.",
        "восемь дней назад",
        "2 settimane fa",
        "out of stock",
        "12:30",
        "keskiviikko 5. maaliskuuta 2023",
    ]

    def outcomes() -> list[tuple[bool, str]]:
        return [
            (
                locale.is_applicable(text, settings=settings),
                locale.translate(text, settings=settings),
            )
            for text in texts * 2
        ]

    expected = outcomes()
    assert locale_module._WORDS
    assert locale_module._SIMPLIFICATIONS
    with monkeypatch.context() as context:
        # Nothing stays remembered.
        context.setattr(locale_module, "_MAX_WORDS", 0)
        context.setattr(locale_module, "_MAX_SIMPLIFICATIONS", 0)
        locale_module._WORDS.clear()
        locale_module._SIMPLIFICATIONS.clear()
        assert outcomes() == expected
        assert len(locale_module._WORDS) <= 1
        assert len(locale_module._SIMPLIFICATIONS) <= 1
    assert outcomes() == expected


def test_ascii_letters_matched() -> None:
    assert ascii_letters_matched("a") == {"a"}
    assert ascii_letters_matched("A") == {"a"}
    assert ascii_letters_matched("\u212a") == {"k"}  # the Kelvin sign
    assert ascii_letters_matched("ſ") == {"s"}
    assert ascii_letters_matched("ı") == {"i"}
    assert ascii_letters_matched("ß") == {"s"}
    assert ascii_letters_matched("ﬁ") == {"f", "i"}
    assert ascii_letters_matched("é") == frozenset()
    assert ascii_letters_matched("я") == frozenset()
    assert ascii_letters_matched("5") == frozenset()


def test_has_known_case() -> None:
    assert has_known_case("a")
    assert has_known_case("é")
    assert has_known_case("\u0301")
    assert has_known_case("年")
    # No version of Unicode gives these a meaning.
    assert not has_known_case("\uffff")
    assert not has_known_case("\U0010ffff")
    assert not has_known_case("\ud800")


def test_characters_that_match_ignoring_case_have_variants_in_common() -> None:
    # The word check of a locale goes by this for the characters that Python
    # knows: here, for every character whose case Python can change, as a
    # pattern, against every letter.
    changing = [
        character
        for character in map(chr, range(sys.maxunicode + 1))
        if not character.upper() == character.lower() == character.casefold()
    ]
    letters = "".join(c for c in map(chr, range(sys.maxunicode + 1)) if c.isalpha())
    pairs = 0
    for character in changing:
        pattern = re.compile(
            re.escape(character), re.IGNORECASE | re.UNICODE | re.VERSION0
        )
        for matched in pattern.findall(letters):
            if matched != character:
                pairs += 1
                assert case_variants(matched) & case_variants(character)
                if matched.isascii() and matched.islower():
                    assert matched in ascii_letters_matched(character)
    assert pairs > 2000


_VOCABULARY_LANGUAGES = ["en", "fr", "de", "es", "tr", "az", "el", "bg", "uk", "hi"]
_VOCABULARY_LANGUAGES += ["mr", "ar", "fa", "sr", "th", "ka", "hy", "ksh", "lt", "vi"]
_ODD_WORDS = [
    "",
    " ",
    "a",
    "I",
    "ı",
    "İ",
    "ſ",
    "\u212a",
    "ß",
    "ẞ",
    "ss",
    "ς",
    "σ",
    "Σ",
    "ﬁ",
    "ǅ",
    "\u0345",
    "µ",
    "st",
    "ST",
    "sT",
    "ſt",
    "TH",
    "5th",
    "a1",
    "a_b",
    "a b",
    "a\nb",
    "年",
    "é",
    "É",
    "e\u0301",
    "\uffff",
    "\U00010d50",
    "\U00010d70",
    "x" * 70,
    "MARCH",
    "March",
    "dayſ",
    "wee\u212a",
    "MÄRZ",
    "strasse",
    "STRASSE",
    "ЯНВАРЯ",
    "ΜΑΐΟΣ",
    "EKİM",
    "EKIM",
    "KASIM",
    "kasim",
    "yil",
    "dis",
    "k",
    "i",
    "sas",
    "σας",
    "fin",
]
_ODD_SKIP_TOKENS = ["İ", "ſt", "Ⅳ", "ß", "\u212a", "ǆ", "STRASSE", "ΣΑΣ", "É"]


def _spellings(language: str, skip_tokens: list[str] | None = None) -> set[str]:
    locale = default_loader.get_locale(language)
    used = settings
    if skip_tokens is not None:
        used = settings.replace(SKIP_TOKENS=skip_tokens)
    generated = locale._generate_vocabulary(used, locale._get_dictionary(used))
    assert generated is not None
    return generated[0]


def _changed(word: str) -> set[str]:
    changed = {
        word,
        word.upper(),
        word.title(),
        word.casefold(),
        word.swapcase(),
        word[1:],
        word[:-1],
        word + "s",
        "x" + word,
        word + word,
    }
    for old, new in [
        ("s", "ſ"),
        ("k", "\u212a"),
        ("i", "ı"),
        ("i", "İ"),
        ("ı", "i"),
        ("ss", "ß"),
        ("ß", "ss"),
        ("σ", "ς"),
        ("ς", "σ"),
        ("fi", "ﬁ"),
        ("e", "é"),
        ("é", "e"),
        ("\u0301", ""),
        ("ي", "ی"),
    ]:
        if old in word:
            changed.add(word.replace(old, new))
            changed.add(word.replace(old, new).upper())
    return changed


@pytest.mark.parametrize("language", _VOCABULARY_LANGUAGES)
@pytest.mark.parametrize(
    "skip_tokens", [None, _ODD_SKIP_TOKENS, [*_ODD_SKIP_TOKENS, "ﬁn"]]
)
def test_vocabulary_answers_as_the_pattern_of_its_words(
    language: str, skip_tokens: list[str] | None
) -> None:
    spellings = _spellings(language, skip_tokens)
    vocabulary = _Vocabulary(spellings)
    assert vocabulary._plain
    assert vocabulary._fullmatch is None
    pattern = re.compile(
        _prefix_tree_pattern(sorted(spellings)), re.IGNORECASE | re.UNICODE
    )
    asked = set(_ODD_WORDS)
    for word in spellings:
        asked |= _changed(word)
    for other in _VOCABULARY_LANGUAGES:
        asked |= _spellings(other)
    without_pattern = 0
    for word in sorted(asked):
        # As if no word had needed the pattern yet.
        vocabulary._fullmatch = None
        matched = vocabulary.match(word)
        assert matched is None or matched, word
        assert (matched is None) == (pattern.fullmatch(word) is None), word
        without_pattern += vocabulary._fullmatch is None
    if skip_tokens is None:
        assert without_pattern > len(asked) // 2


@pytest.mark.parametrize(
    ("language", "foreign", "native"),
    [
        ("en", ["hello", "janvier", "kasım", "diß", "января", "dayſя", "ok"], "dayſ"),
        ("fr", ["march", "miércoles", "fevrie", "styczeń", "μαΐου"], "FEVRIER"),
        ("bg", ["march", "січня", "яnуари", "мaрт"], "ЯНУАРИ"),
        ("hi", ["march", "जानेवारी", "জানুয়ারী"], None),
        ("de", ["dezembre", "marzo", "strase"], "MARZ"),
    ],
)
def test_vocabulary_seldom_needs_its_pattern(
    language: str, foreign: list[str], native: str | None
) -> None:
    vocabulary = _Vocabulary(_spellings(language))
    for word in foreign:
        assert vocabulary.match(word) is None, word
    for word in vocabulary._words:
        assert vocabulary.match(word)
    # None of these words took compiling the pattern of all the words.
    assert vocabulary._fullmatch is None
    if native is not None:
        # Written in another case, a word is told by the pattern.
        assert vocabulary.match(native)
        assert vocabulary._fullmatch is not None


def test_words_that_match_words_in_lowercase_ascii_letters() -> None:
    assert _Vocabulary({"march", "été", "мая"})._folded == frozenset()
    vocabulary = _Vocabulary({"march", "May", "yıl", "\u212am", "diß", "été"})
    assert vocabulary._folded == frozenset({"may", "yil", "km", "dis"})
    assert vocabulary.match("may")
    assert vocabulary.match("km")
    assert vocabulary.match("yil") is None
    assert vocabulary.match("mai") is None
    # A letter with several ASCII letters among its case variants.
    assert _Vocabulary({"march", "ﬁn"})._folded is None


def test_vocabulary_asks_its_pattern_about_what_python_does_not_know(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A character that a later version of Unicode may give a case.
    vocabulary = _Vocabulary({"march", "x\uffffy"})
    assert not vocabulary._plain
    assert vocabulary._fullmatch is not None
    assert vocabulary.match("MARCH")
    assert vocabulary.match("mars") is None

    # With the other version of the regex module, a letter matches several.
    assert _Vocabulary({"straße"}).match("STRASSE") is None
    monkeypatch.setattr(re, "DEFAULT_VERSION", re.VERSION1)
    vocabulary = _Vocabulary({"straße"})
    assert not vocabulary._plain
    assert vocabulary.match("STRASSE")
    monkeypatch.setattr(re, "DEFAULT_VERSION", re.VERSION0)
    assert vocabulary.match("strasse")

    # The version is the one in use when the words were given.
    vocabulary = _Vocabulary({"straße"})
    monkeypatch.setattr(re, "DEFAULT_VERSION", re.VERSION1)
    assert vocabulary.match("STRASSE") is None
    assert vocabulary.match("ſtraße")
    assert vocabulary.match("STRASSE") is None


def test_statuses_of_few_letters_are_remembered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(locale_module, "_MAX_STATUSES", 4)
    vocabulary = _Vocabulary(_spellings("bg"))
    for code in range(0x0561, 0x0580):  # Armenian
        assert vocabulary.match(f"{chr(code)}я") is None
        assert len(vocabulary._statuses) <= 4
    assert vocabulary._fullmatch is None


def _unused_locale(language: str) -> Locale:
    """A locale that no test has used, under a name that no pattern is kept
    for."""
    module = default_loader._loaded_languages.get(language)
    if module is None:
        default_loader.get_locale(language)
        module = default_loader._loaded_languages[language]
    info = deepcopy(module)
    info["name"] = f"{language}-unused-{id(info)}"
    return Locale(language, info)


@pytest.mark.parametrize("normalize", [True, False])
@pytest.mark.parametrize(
    ("language", "foreign", "native"),
    [
        ("en", "hello world, nothing here", "5 march 2020"),
        ("fr", "5 march 2020", "5 février 2020"),
        ("bg", "5 березня 2020", "5 март 2020"),
        ("tr", "5 ocak'ta", "5 ocak 2020"),
    ],
)
def test_locale_that_turns_a_date_string_down_compiles_no_pattern(
    monkeypatch: pytest.MonkeyPatch,
    language: str,
    foreign: str,
    native: str,
    normalize: bool,
) -> None:
    locale = _unused_locale(language)
    used = settings.replace(NORMALIZE=normalize)
    compiled: list[str] = []
    compile_ = re.compile

    def spy(pattern: str, *args: Any, **kwargs: Any) -> Any:
        compiled.append(pattern)
        return compile_(pattern, *args, **kwargs)

    monkeypatch.setattr(re, "compile", spy)
    for _ in range(2):
        assert not locale.is_applicable(foreign, settings=used)
    assert compiled == []
    assert locale.is_applicable(native, settings=used)
    assert compiled


@pytest.mark.parametrize("language", ["en", "fr", "ru", "ja", "ar", "fi", "hi", "sr"])
@pytest.mark.parametrize("normalize", [True, False])
def test_patterns_are_read_in_the_text_that_is_compiled(
    language: str, normalize: bool
) -> None:
    locale = _unused_locale(language)
    used = settings.replace(NORMALIZE=normalize)
    dictionary = locale._get_dictionary(used)
    texts = locale._get_simplification_patterns(used)
    compiled = locale._get_simplifications(used)
    assert [replacement for _, replacement in texts] == [
        replacement
        for simplification in compiled
        for replacement in simplification.values()
    ]
    pairs = list(
        zip(
            [text for text, _ in texts],
            [pattern for simplification in compiled for pattern in simplification],
            strict=True,
        )
    )
    pairs.append(
        (
            dictionary._split_relative_pattern(),
            dictionary._get_split_relative_regex_cache(),
        )
    )
    pairs.append(
        (
            dictionary._match_relative_pattern(),
            dictionary._get_match_relative_regex_cache(),
        )
    )
    for text, pattern in pairs:
        assert pattern.pattern == text
        assert not pattern.flags & re.VERBOSE


def test_every_language_is_read_without_compiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("no pattern should be compiled")

    with monkeypatch.context() as context:
        context.setattr(re, "compile", fail)
        vocabularies = 0
        for language in languages_info.language_order:
            locale = _unused_locale(language)
            dictionary = locale._get_dictionary(settings)
            generated = locale._generate_vocabulary(settings, dictionary)
            locale._generate_alphabet(settings, dictionary)
            if generated is not None:
                vocabularies += 1
                assert _Vocabulary(generated[0])._fullmatch is None
    assert vocabularies > 190


def test_known_words_pattern_compiles_each_character_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    words = sorted(
        ["march", "may", "monday", "mon", "sat", "sun", "sunday", "am", "april"],
        key=len,
        reverse=True,
    )
    asked: list[str] = []
    compile_ = re.compile

    def spy(pattern: str, *args: Any, **kwargs: Any) -> Any:
        asked.append(pattern)
        return compile_(pattern, *args, **kwargs)

    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("one pattern for each pair of characters")

    monkeypatch.setattr(re, "compile", spy)
    monkeypatch.setattr(re, "fullmatch", fail)
    pattern = dictionary_module._known_words_pattern(words)
    # The characters of the nodes with several: m, s, a; a, o; a, u; m, p;
    # and r, y.
    assert sorted(asked) == sorted("msaaoaumpry")
    monkeypatch.undo()
    assert pattern != "|".join(words)
    compiled = re.compile(pattern, re.IGNORECASE)
    for word in words:
        assert compiled.fullmatch(word.upper())
    assert not compiled.fullmatch("ma")
    # Two characters that match each other ignoring case: no prefix tree.
    for clashing in (["ab", "Ac"], ["sa", "ſb"], ["ka", "\u212ab"]):
        assert dictionary_module._known_words_pattern(clashing) == "|".join(
            map(re.escape, clashing)
        )

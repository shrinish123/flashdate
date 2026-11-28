import copy
import threading
import unicodedata
from bisect import bisect_right
from collections.abc import Iterable, Iterator, Mapping, Sequence
from functools import cached_property
from itertools import chain, count, islice, product
from typing import TYPE_CHECKING, Any, TypeVar

import regex as re

from flashdate.timezone_parser import (
    _prefix_tree_pattern,
    is_timezone_token,
    pop_tz_offset_from_string,
    word_is_tz,
)
from flashdate.utils import combine_dicts, normalize_unicode
from flashdate.utils.letters import (
    ascii_letters_matched,
    case_variants,
    has_known_case,
    is_letter_free,
    is_single_alternative,
    letter_key,
    letters,
    matched_letters,
    possible_words,
    required_letters,
    words,
)

from .dictionary import (
    ALWAYS_KEEP_TOKENS,
    KNOWN_WORD_TOKENS,
    Dictionary,
    NormalizedDictionary,
    _required_letters,
)

if TYPE_CHECKING:
    from flashdate.conf import Settings

_D = TypeVar("_D", bound=Dictionary)
_T = TypeVar("_T")

_MONTH_KEYS = KNOWN_WORD_TOKENS[
    KNOWN_WORD_TOKENS.index("january") : KNOWN_WORD_TOKENS.index("december") + 1
]

NUMERAL_PATTERN = re.compile(r"(\d+)", re.U)
_MAX_TRANSLATIONS = 16

# Arabic and Persian text is often typed with the yeh and kaf of the other
# language, so both the language data and the input of these languages use the
# Arabic letters, which are also what Unicode normalization turns ئ into.
_LETTER_VARIANTS = str.maketrans("یک", "يك")
_VARIANT_LETTERS = frozenset("یکيك")
_LETTER_VARIANT_LANGUAGES = {"ar", "fa"}


def _translate_letters(value: Any) -> Any:
    if isinstance(value, str):
        return value.translate(_LETTER_VARIANTS)
    if isinstance(value, dict):
        return {
            _translate_letters(key): _translate_letters(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_translate_letters(item) for item in value]
    return value


def _parse_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return False


def _has_foreign_word(
    prepared: str, matcher: Any, native: int, foreign: int, unbound: frozenset[str]
) -> bool:
    """Return whether *prepared*, a date string prepared to be simplified, has
    a word that *matcher* does not match, and none of the *unbound* letters,
    with which words may not stay whole.

    *native* and *foreign* are the bits that stand, in what is remembered of
    a word, for *matcher* matching it and not matching it."""
    if unbound and (
        not unbound.isdisjoint(prepared)
        if prepared.isascii()
        else any(not case_variants(c).isdisjoint(unbound) for c in set(prepared))
    ):
        return False
    for word in words(prepared):
        known = _WORDS.get(word, 0)
        if not known & foreign:
            if known & native:
                continue
            if matcher(word) is not None:
                _remember_word(word, native)
                continue
            _remember_word(word, foreign)
        # Unless a token with a line break is not kept, or lowercasing, which
        # happens again after each simplification, changes the word.
        return "\n" not in prepared and prepared == prepared.lower()
    return False


def _remember_word(word: str, bit: int) -> None:
    if not bit or len(word) > _MAX_WORD_LENGTH:
        return
    known = _WORDS.get(word)
    if known is None:
        if len(_WORDS) >= _MAX_WORDS:
            _WORDS.clear()
        known = 0
    _WORDS[word] = known | bit


class _Vocabulary:
    """The words that the tokens valid for a locale can have.

    :meth:`match` tells whether a word matches one of them ignoring case, as
    the pattern of all of them does. Most locales do not have the words of a
    given date string, and most of the time that shows without the pattern,
    which is only compiled for a word that needs it."""

    __slots__ = ("_folded", "_fullmatch", "_letters", "_plain", "_statuses", "_words")

    def __init__(self, spellings: Iterable[str]) -> None:
        self._words = frozenset(spellings)
        self._letters = frozenset().union(*self._words)
        # Whether a letter of a word can match a letter of these words, by
        # the letter of the word: no letter, only itself, or another letter.
        self._statuses: dict[str, int] = {}
        self._fullmatch: Any = None
        # What the words that are not written in lowercase ASCII letters turn
        # into to match a word that is, or None if that cannot be told.
        self._folded: frozenset[str] | None = None
        # Whether a letter of the pattern matches one letter of a word, the
        # default of the regex module, and Python knows the case variants of
        # all the letters. Otherwise only the pattern can tell.
        self._plain = re.DEFAULT_VERSION == re.VERSION0 and all(
            map(has_known_case, self._letters)
        )
        if self._plain:
            self._folded = self._fold()
        else:
            self._compile()

    def _fold(self) -> frozenset[str] | None:
        if not any(
            ascii_letters_matched(letter) for letter in self._letters - _LOWERCASE_ASCII
        ):
            return frozenset()
        folded = set()
        for word in self._words:
            if word.isascii() and word.isalpha() and word.islower():
                continue
            matched = list(map(ascii_letters_matched, word))
            if not all(matched):
                continue
            if any(len(letters) > 1 for letters in matched):
                return None
            folded.add("".join(map("".join, matched)))
        return frozenset(folded)

    def _compile(self) -> None:
        # With the version that was the default when the words were given.
        flags = _WORD_FLAGS if self._plain else re.IGNORECASE | re.UNICODE
        self._fullmatch = re.compile(
            _prefix_tree_pattern(sorted(self._words)), flags
        ).fullmatch

    def match(self, word: str) -> object:
        """Return a true value if *word* matches one of the words ignoring
        case, and ``None`` otherwise, as ``fullmatch`` of their pattern."""
        if word in self._words:
            return True
        if self._fullmatch is None:
            if word.isascii():
                folded = self._folded
                if (
                    folded is not None
                    and word not in folded
                    and word.isalpha()
                    and word.islower()
                ):
                    # A word in lowercase ASCII letters only matches a word
                    # written with the same letters, which it is not, or one
                    # that turns into it.
                    return None
            else:
                statuses = self._statuses
                only_itself = True
                for letter in word:
                    status = statuses.get(letter)
                    if status is None:
                        status = self._status(letter)
                    if status != _ONLY_ITSELF:
                        if status == _NO_LETTER:
                            return None
                        only_itself = False
                if only_itself:
                    # Letters that only match themselves only make up the
                    # word itself, which is not one of the words.
                    return None
            self._compile()
        return self._fullmatch(word)

    def _status(self, letter: str) -> int:
        status = _ANOTHER_LETTER  # also for a character that Python does not know
        if has_known_case(letter):
            # Two characters that match each other ignoring case have case
            # variants in common, and those that have are few enough to ask
            # a pattern of one character about each.
            variants = case_variants(letter)
            matched = [
                other
                for other in self._letters
                if other == letter
                or (
                    not variants.isdisjoint(case_variants(other))
                    and re.fullmatch(re.escape(other), letter, _WORD_FLAGS)
                )
            ]
            if not matched:
                status = _NO_LETTER
            elif matched == [letter]:
                status = _ONLY_ITSELF
        statuses = self._statuses
        if len(statuses) >= _MAX_STATUSES:
            statuses.clear()
        statuses[letter] = status
        return status


_LOWERCASE_ASCII = frozenset("abcdefghijklmnopqrstuvwxyz")
_NO_LETTER, _ONLY_ITSELF, _ANOTHER_LETTER = 0, 1, 2
_WORD_FLAGS = re.IGNORECASE | re.UNICODE | re.VERSION0
# The letters of the date strings that a locale is asked about are those of
# a few scripts.
_MAX_STATUSES = 256

# What the vocabularies of all locales give for the words of the last date
# strings: a number for each word, with one bit for each vocabulary that
# matches it and another for each that does not. Most locales do not have a
# given word, so it is kept once for all of them, not once by each, and this
# holds the same number of words however many locales are tried.
_WORDS: dict[str, int] = {}
_MAX_WORDS = 4096
# A longer run of letters is no word of a date, and can be of any length.
_MAX_WORD_LENGTH = 64
# Each vocabulary takes the next two bits. They are not used again, so that
# what is remembered stays true, and the vocabularies after this many, which
# takes changing the settings again and again, go without.
_MAX_VOCABULARIES = 2048
_vocabulary_numbers = count()
_numbers_lock = threading.Lock()

# The simplifications that may apply to the last date strings, by the number
# given to a collection of simplifications and the letters of a date string.
# All locales share it, for it to hold the same number of entries however
# many locales read dates.
_SIMPLIFICATIONS: dict[tuple[int, frozenset[str]], tuple[int, ...]] = {}
_MAX_SIMPLIFICATIONS = 2048
# A date string with more letters than this is a text, and is not kept.
_MAX_LETTERS = 64
_simplification_numbers = count()


def _next_number(numbers: "count[int]") -> int:
    # No two locales may be given the same number, in any thread.
    with _numbers_lock:
        return next(numbers)


def _simplification_pattern(pattern: str, no_word_spacing: bool) -> str:
    if no_word_spacing:
        # Without word boundaries, a match could still start within a number,
        # and trying one from every digit of a long number takes quadratic time.
        return rf"(?!(?<=\d)\d){pattern}"
    return rf"(?<=\A|\W|_){pattern}(?=\Z|\W|_)"


# Punctuation a word can be written next to without ceasing to be that word:
# it is looked up in the dictionary without it, and the translation carries
# it on so the text and its translation keep the same separators.
PUNCTUATION = "()\"'{}[],.،"

_WEEKDAYS = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)
_WEEKDAY_MODIFIERS = ("last", "this", "next")
_WEEKDAY_MODIFIER_ENTRIES = {
    f"{modifier} {weekday}" for modifier in _WEEKDAY_MODIFIERS for weekday in _WEEKDAYS
}
"""Translations of the entries that put a modifier before a weekday."""

_OPENING_MARKS = ("(", "[", "{", '"')
_CLOSING_MARKS = (")", "]", "}", '"')
_ENCLOSED_TIME = re.compile(r"\d{1,2}(?::\d{2}(?::\d{2})?)?(?:am|pm)?")
_ENCLOSED_WORDS = {"am", "pm", *_WEEKDAYS}
_BLANK_OR_WEEKDAYS = {"", *_WEEKDAYS}


def _first_non_weekday(chunk: Sequence[str | None], start: int) -> int:
    """Return the index of the first token of *chunk*, from index *start* on,
    that holds more than punctuation and a weekday, e.g. "5pm" or "UTC".
    Empty tokens are skipped over. Return the length of *chunk* if there is no
    such token."""
    while start < len(chunk):
        token = chunk[start]
        if token and token.strip(PUNCTUATION + " ") not in _BLANK_OR_WEEKDAYS:
            break
        start += 1
    return start


class Locale:
    """
    Class that deals with applicability and translation from a locale.

    :param shortname:
        A locale code, e.g. 'fr-PF', 'qu-EC', 'af-NA'.
    :type shortname: str

    :param language_info:
        Language info (translation data) of the language the locale belongs to.
    :type language_info: dict

    :return: A Locale instance
    """

    _dictionary: Dictionary | None = None
    _normalized_dictionary: NormalizedDictionary | None = None
    _simplifications: list[dict[re.Pattern[str], str]] | None = None
    _normalized_simplifications: list[dict[re.Pattern[str], str]] | None = None
    _simplification_patterns: list[tuple[str, str]] | None = None
    _normalized_simplification_patterns: list[tuple[str, str]] | None = None
    _splitters: dict[str, set[str]] | None = None
    _wordchars: set[str] | None = None
    _relative_translations: dict[re.Pattern[str], str] | None = None
    _normalized_relative_translations: dict[re.Pattern[str], str] | None = None
    _abbreviations: list[str] | None = None
    _sentence_splitter: re.Pattern[str] | None = None
    _split_dictionary: dict[str, str | None] | None = None
    _wordchars_for_detection: set[str] | None = None

    def __init__(
        self,
        shortname: str,
        language_info: Mapping[str, Any],
        _letter_variants: bool = True,
    ) -> None:
        self.shortname = shortname
        locale_specific_info = language_info.get("locale_specific", {}).get(
            shortname, {}
        )
        self.info = combine_dicts(language_info, locale_specific_info)
        self.info.pop("locale_specific", None)
        self._translates_letters = (
            _letter_variants
            and shortname.split("-", maxsplit=1)[0] in _LETTER_VARIANT_LANGUAGES
        )
        if self._translates_letters:
            self._language_info = language_info
            self.info = _translate_letters(self.info)
        # This locale instance is cached and shared across threads; the lock
        # guards lazy initialisation of the cached attributes below.
        self._lock = threading.RLock()
        # The last date string split into tokens: checking that this locale
        # is applicable to a date string and translating it split it the same
        # way, one after the other.
        self._last_split: (
            tuple[Any, str, bool, list[str], list[str], bool, Any] | None
        ) = None
        # What is known about the letters that the patterns of this locale
        # require, by the identity of the collection of patterns.
        self._letter_requirements: dict[int, tuple[Any, Any]] = {}
        # The last dictionary bound to settings: the dictionary, the settings,
        # their skip tokens, which the caches of a dictionary depend on, and
        # the bound dictionary.
        self._bound_dictionary: tuple[Dictionary, Any, list[str], Dictionary] | None
        self._bound_dictionary = None
        self._alphabets: dict[tuple[Any, ...], frozenset[str] | None] = {}
        # The vocabulary that was last asked for, after the skip tokens and
        # whether to normalize, which are all that it depends on.
        self._screen: tuple[list[str], bool, Any, int, int, frozenset[str]] | None = (
            None
        )
        self._vocabularies: dict[
            tuple[Any, ...], tuple[Any, int, int, frozenset[str]] | None
        ] = {}

    @cached_property
    def _native(self) -> "Locale":
        """Same locale without letter variants, to tell text written in this
        language apart from text that only matches thanks to them."""
        if not self._translates_letters:
            return self
        native = Locale(self.shortname, self._language_info, _letter_variants=False)
        # Dictionary caches are keyed by name.
        native.info["name"] += "~native"
        return native

    def is_applicable(
        self,
        date_string: str,
        strip_timezone: bool = False,
        settings: "Settings | None" = None,
        ignore_surrounding_text: bool = False,
    ) -> bool:
        """
        Check if the locale is applicable to translate date string.

        :param date_string:
            A string representing date and/or time in a recognizably valid format.
        :type date_string: str

        :param strip_timezone:
            If True, timezone is stripped from date string.
        :type strip_timezone: bool

        :param ignore_surrounding_text:
            If True, tokens that the locale does not recognise are ignored at
            the edges of the date string (``IGNORE_SURROUNDING_TEXT`` setting).
        :type ignore_surrounding_text: bool

        :return: boolean value representing if the locale is applicable for the date string or not.
        """
        if strip_timezone:
            date_string, _ = pop_tz_offset_from_string(
                date_string, as_offset=False, settings=settings
            )

        assert settings is not None
        if not ignore_surrounding_text:
            # Most locales do not have the words of a given date string, which
            # is checked first with as little work as possible.
            screen = self._screen
            if (
                screen is not None
                and screen[0] == settings.SKIP_TOKENS
                and screen[1] == bool(settings.NORMALIZE)
            ):
                prepared = date_string
                if not prepared.isascii():
                    prepared = self._translate_numerals(prepared)
                    if screen[1]:
                        prepared = normalize_unicode(prepared)
                prepared = self._prepare_to_simplify(prepared)
                if _has_foreign_word(
                    prepared, screen[2], screen[3], screen[4], screen[5]
                ):
                    return False
        dictionary = self._get_dictionary(settings)
        date_tokens = self._split_simplified(
            date_string,
            settings,
            dictionary,
            # Unless such a letter may be in a token that gets ignored.
            unless_foreign=not ignore_surrounding_text,
        )
        if date_tokens is None:
            return False
        if ignore_surrounding_text:
            date_tokens = dictionary._strip_unknown_edge_tokens(date_tokens)
        return dictionary.are_tokens_valid(date_tokens)

    def count_applicability(
        self,
        text: str,
        strip_timezone: bool = False,
        settings: "Settings | None" = None,
    ) -> list[int]:
        if strip_timezone:
            text, _ = pop_tz_offset_from_string(
                text, as_offset=False, settings=settings
            )

        text = self._simplify(text, settings=settings)
        sentences = self._sentence_split(text, settings=settings)
        tokens = []
        for sent in sentences:
            tokens.extend(self._split(sent, keep_formatting=False, settings=settings))
        return self._count_words_present_in_the_dictionary(tokens, settings)

    def _count_words_present_in_the_dictionary(
        self, words: Iterable[str], settings: "Settings | None" = None
    ) -> list[int]:
        dictionary = self.clean_dictionary(
            self._get_split_dictionary(settings=settings)
        )
        dict_cnt = 0
        skip_cnt = 0
        # The splitter keeps a weekday modifier and its weekday, e.g. "next
        # friday", as a single token, so count each of their words.
        split_words = set()
        for word in words:
            if " " in word and self._is_weekday_modifier_entry(
                word, self._get_dictionary(settings)
            ):
                split_words.update(word.split())
            else:
                split_words.add(word)
        for word in split_words:
            if word in dictionary:
                if dictionary[word]:
                    dict_cnt += 1
                else:
                    skip_cnt += 1
            elif word.isdigit():
                skip_cnt += 1
        return [dict_cnt, skip_cnt]

    @staticmethod
    def clean_dictionary(
        dictionary: dict[str, _T], threshold: int = 2
    ) -> dict[str, _T]:
        del_keys = [key for key in dictionary if len(key) < threshold]
        for del_key in del_keys:
            del dictionary[del_key]
        return dictionary

    def translate(
        self,
        date_string: str,
        keep_formatting: bool = False,
        settings: "Settings | None" = None,
        ignore_surrounding_text: bool = False,
    ) -> str:
        """
        Translate the date string to its English equivalent.

        :param date_string:
            A string representing date and/or time in a recognizably valid format.
        :type date_string: str

        :param keep_formatting:
            If True, retain formatting of the date string after translation.
        :type keep_formatting: bool

        :param ignore_surrounding_text:
            If True, tokens that the locale does not recognise are dropped from
            the edges of the date string before translation
            (``IGNORE_SURROUNDING_TEXT`` setting).
        :type ignore_surrounding_text: bool

        :return: translated date string.
        """
        translation = self._translate(
            date_string,
            keep_formatting=keep_formatting,
            settings=settings,
            ignore_surrounding_text=ignore_surrounding_text,
        )
        assert translation is not None
        return translation

    def _translate(  # noqa: PLR0912, PLR0915
        self,
        date_string: str,
        keep_formatting: bool = False,
        settings: "Settings | None" = None,
        ignore_surrounding_text: bool = False,
        alternative: int = 0,
    ) -> str | None:
        """Return the translation of *date_string* that reads its words with
        several meanings according to the combination of meanings with index
        *alternative*, where 0 is the combination that :meth:`translate` uses,
        or ``None`` if there is no such combination."""
        if alternative >= _MAX_TRANSLATIONS:
            return None
        assert settings is not None
        dictionary = self._get_dictionary(settings)
        date_string_tokens = self._split_simplified(
            date_string, settings, dictionary, keep_formatting
        )
        assert date_string_tokens is not None
        if ignore_surrounding_text:
            date_string_tokens = dictionary._strip_unknown_edge_tokens(
                date_string_tokens
            )

        relative_translations = self._get_relative_translations(settings=settings)

        ambiguous_tokens: dict[int, list[str]] = {}
        # A token that could be either a weekday or a month abbreviation (see
        # Dictionary._weekday_month_conflicts) can only be the weekday if another,
        # unambiguous month is present elsewhere in the string - otherwise it keeps
        # meaning a month, as it does everywhere else in the string's locale.
        has_unambiguous_month = any(
            dictionary._is_unambiguous_month(token.lower())
            for token in date_string_tokens
        )

        # Most tokens are numbers, separators and words without the letters
        # that every relative translation requires.
        relative_required = self._required_by_any(relative_translations)
        for i, token in enumerate(date_string_tokens):
            word = token.lower()
            if not relative_required or not (
                any(required.isdisjoint(word) for required in relative_required)
                if word.isascii()
                else is_letter_free(word)
            ):
                translated = False
                for pattern, replacement in relative_translations.items():
                    if pattern.match(word):
                        date_string_tokens[i] = pattern.sub(replacement, word)
                        translated = True
                        break
                if translated:
                    continue
            if has_unambiguous_month and word in dictionary._weekday_month_conflicts:
                date_string_tokens[i] = dictionary._weekday_month_conflicts[word]
            elif word in dictionary:
                fallback = word if keep_formatting and not word.isalpha() else ""
                date_string_tokens[i] = dictionary[word] or fallback
                meanings = dictionary._get_meanings(word)
                if len(meanings) > 1:
                    ambiguous_tokens[i] = meanings
        if alternative:
            combinations = product(*ambiguous_tokens.values())
            combination = next(islice(combinations, alternative, None), None)
            if combination is None:
                return None
            for i, meaning in zip(ambiguous_tokens, combination, strict=True):
                date_string_tokens[i] = meaning
        if "in" in date_string_tokens:
            date_string_tokens = self._clear_future_words(date_string_tokens)

        # Remove empty tokens (skip words) and handle adjacent whitespace
        # When a skip token is removed between spaces, keep the maximum number of spaces
        filtered_tokens: list[str] = []
        # Number of ' ' tokens at the end of filtered_tokens, kept up to date
        # instead of counted again for every skip word.
        trailing_spaces = 0
        i = 0
        while i < len(date_string_tokens):
            token = date_string_tokens[i]

            # Skip empty tokens (removed skip words)
            if not token:
                # Count following spaces in the remaining tokens
                next_spaces = 0
                j = i + 1
                while j < len(date_string_tokens) and date_string_tokens[j] == " ":
                    next_spaces += 1
                    j += 1

                # If surrounded by spaces, keep max(trailing_spaces, next_spaces)
                if trailing_spaces > 0 and next_spaces > 0:
                    # Add the spaces missing to reach the maximum
                    if next_spaces > trailing_spaces:
                        filtered_tokens.extend(" " * (next_spaces - trailing_spaces))
                        trailing_spaces = next_spaces

                    # Skip the empty token and all following spaces
                    i += next_spaces + 1
                    continue

                i += 1
                continue

            filtered_tokens.append(token)
            if date_string_tokens[i] == " ":
                trailing_spaces += 1
            else:
                trailing_spaces = 0
            i += 1

        return self._join(
            filtered_tokens,
            separator="" if keep_formatting else " ",
            settings=settings,
        )

    def _split_simplified(
        self,
        date_string: str,
        settings: "Settings",
        dictionary: "Dictionary",
        keep_formatting: bool = False,
        unless_foreign: bool = False,
    ) -> list[str] | None:
        """Return the tokens of *date_string* after simplifying it, or
        ``None`` if *unless_foreign* is true and the tokens are sure not to be
        valid, because *date_string* has a letter that is foreign to this
        locale."""
        last = self._last_split
        if (
            last is not None
            and last[1] == date_string
            and last[0] is settings
            and last[2] is keep_formatting
            # Settings can be changed in place.
            and last[4] == settings.SKIP_TOKENS
            and last[5] == bool(settings.NORMALIZE)
            and last[6] is dictionary
        ):
            return list(last[3])
        prepared = self._translate_numerals(date_string)
        if settings.NORMALIZE:
            prepared = normalize_unicode(prepared)
        prepared = self._prepare_to_simplify(prepared)
        if unless_foreign and (
            self._has_foreign_word(prepared, settings, dictionary)
            or self._has_foreign_letter(prepared, settings, dictionary)
        ):
            return None
        simplified = self._simplify_prepared(prepared, settings)
        tokens = dictionary.split(simplified, keep_formatting)
        self._last_split = (
            settings,
            date_string,
            keep_formatting,
            tokens.copy(),
            list(settings.SKIP_TOKENS),
            bool(settings.NORMALIZE),
            dictionary,
        )
        return tokens

    def _has_foreign_word(
        self, prepared: str, settings: "Settings", dictionary: "Dictionary"
    ) -> bool:
        """Return whether *prepared*, a date string prepared to be simplified,
        has a word that no word or pattern of this locale has, so that the
        token with that word cannot be valid."""
        vocabulary = self._get_vocabulary(settings, dictionary)
        if vocabulary is None:
            return False
        return _has_foreign_word(prepared, *vocabulary)

    def _get_vocabulary(
        self, settings: "Settings", dictionary: "Dictionary"
    ) -> tuple[Any, int, int, frozenset[str]] | None:
        """Return a function that matches the words that tokens valid for this
        locale can have, ignoring case as its patterns do, the bits for it
        matching a word and not matching it in what is remembered of words,
        and the letters with which this does not hold, or ``None`` if tokens
        can have any word."""
        key = (bool(settings.NORMALIZE), *settings.SKIP_TOKENS)
        vocabulary: tuple[Any, int, int, frozenset[str]] | None
        try:
            vocabulary = self._vocabularies[key]
        except KeyError:
            pass
        except TypeError:  # unhashable skip tokens
            return None
        else:
            self._set_screen(settings, vocabulary)
            return vocabulary
        vocabulary = None
        generated = self._generate_vocabulary(settings, dictionary)
        if generated is not None:
            spellings, unbound = generated
            number = _next_number(_vocabulary_numbers)
            native = 1 << 2 * number if number < _MAX_VOCABULARIES else 0
            vocabulary = (_Vocabulary(spellings).match, native, native << 1, unbound)
        if len(self._vocabularies) >= 8:
            self._vocabularies.clear()
        self._vocabularies[key] = vocabulary
        self._set_screen(settings, vocabulary)
        return vocabulary

    def _set_screen(
        self,
        settings: "Settings",
        vocabulary: tuple[Any, int, int, frozenset[str]] | None,
    ) -> None:
        screen = self._screen
        if vocabulary is None or (screen is not None and screen[2] is vocabulary[0]):
            return
        self._screen = (
            list(settings.SKIP_TOKENS),
            bool(settings.NORMALIZE),
            *vocabulary,
        )

    def _generate_vocabulary(
        self, settings: "Settings", dictionary: "Dictionary"
    ) -> tuple[set[str], frozenset[str]] | None:
        # Words are told apart by what is around them only where words are
        # written with spaces between them. There, a valid token is a number,
        # a word of the dictionary, or a match of a relative string, and a
        # word of the date string ends up in a token unless a simplification
        # matches it, or it is an ordinal suffix, which is dropped after a
        # number.
        if _parse_bool(self.info.get("no_word_spacing", False)) or (
            dictionary._no_word_spacing
        ):
            return None
        keys = list(dictionary)
        if not all(isinstance(key, str) and key for key in keys):
            return None
        spellings = {"st", "nd", "rd", "th"}.union(*map(words, keys))
        # The patterns are read as text, so that they are only compiled by
        # the locales that go on to split the date string.
        patterns = [
            dictionary._split_relative_pattern(),
            dictionary._match_relative_pattern(),
        ]
        unbound: set[str] = set()
        simplifications = self._get_simplification_patterns(settings)
        for pattern, replacement in simplifications:
            if "\n" in replacement:
                return None
            if not is_single_alternative(pattern):
                # A simplification with alternatives, e.g. "devet|deviti",
                # is not held to whole words: it also matches within
                # "xdeviti". That takes one of the letters that it has.
                spelled = matched_letters(pattern)
                if spelled is None or not required_letters(pattern):
                    return None
                unbound.update(*map(case_variants, spelled))
            patterns.append(pattern)
        for pattern in patterns:
            # A pattern that sets flags within itself, e.g. the flag to ignore
            # its whitespace, is not one that can be read.
            possible = possible_words(pattern)
            if possible is None:
                return None
            spellings |= possible
        if unbound and any(
            not unbound.isdisjoint(replacement) for _, replacement in simplifications
        ):
            # What a simplification puts in may have those letters as well.
            return None
        return spellings, frozenset(unbound)

    def _has_foreign_letter(
        self, prepared: str, settings: "Settings", dictionary: "Dictionary"
    ) -> bool:
        """Return whether *prepared*, a date string prepared to be simplified,
        has a letter that no word or pattern of this locale has, so that the
        token with that letter cannot be valid."""
        alphabet = self._get_alphabet(settings, dictionary)
        if alphabet is None:
            return False
        foreign = letters(prepared) - alphabet
        if not foreign or "\n" in prepared or prepared != prepared.lower():
            # A token with a line break is not kept, and lowercasing happens
            # again after each simplification.
            return False
        return any(case_variants(letter).isdisjoint(alphabet) for letter in foreign)

    def _get_alphabet(
        self, settings: "Settings", dictionary: "Dictionary"
    ) -> frozenset[str] | None:
        """Return the letters, with their case variants, that tokens valid for
        this locale can have, or ``None`` if they can have any letter."""
        key = (bool(settings.NORMALIZE), *settings.SKIP_TOKENS)
        try:
            return self._alphabets[key]
        except KeyError:
            pass
        except TypeError:  # unhashable skip tokens
            return None
        alphabet = self._generate_alphabet(settings, dictionary)
        if len(self._alphabets) >= 8:
            self._alphabets.clear()
        self._alphabets[key] = alphabet
        return alphabet

    def _generate_alphabet(
        self, settings: "Settings", dictionary: "Dictionary"
    ) -> frozenset[str] | None:
        # A valid token is a number, a word of the dictionary, or a match of a
        # relative string. A letter of the date string ends up in a token
        # unless a simplification matches it, or it is in an ordinal suffix,
        # which is dropped after a number.
        words = list(dictionary)
        if not all(isinstance(word, str) and word for word in words):
            return None
        spelled = set("stndrh").union(*words)
        patterns = [
            dictionary._split_relative_pattern(),
            dictionary._match_relative_pattern(),
        ]
        for pattern, replacement in self._get_simplification_patterns(settings):
            if "\n" in replacement:
                return None
            patterns.append(pattern)
        for pattern in patterns:
            # As for the vocabulary, a pattern with flags of its own is not
            # one that can be read.
            matched = matched_letters(pattern)
            if matched is None:
                return None
            spelled |= matched
        return frozenset().union(*map(case_variants, spelled))

    def _translate_numerals(self, date_string: str) -> str:
        if date_string.isascii():
            # Its numerals are the ones to translate to.
            return date_string
        date_string_tokens = NUMERAL_PATTERN.split(date_string)
        for i, token in enumerate(date_string_tokens):
            if token.isdecimal() and not token.isascii():
                date_string_tokens[i] = "".join(
                    str(unicodedata.decimal(c)) for c in token
                )
        return "".join(date_string_tokens)

    def _get_relative_translations(
        self, settings: "Settings | None" = None
    ) -> dict[re.Pattern[str], str]:
        assert settings is not None
        with self._lock:
            if settings.NORMALIZE:
                if self._normalized_relative_translations is None:
                    self._normalized_relative_translations = (
                        self._generate_relative_translations(normalize=True)
                    )
                return self._normalized_relative_translations
            if self._relative_translations is None:
                self._relative_translations = self._generate_relative_translations(
                    normalize=False
                )
            return self._relative_translations

    def _generate_relative_translations(
        self, normalize: bool = False
    ) -> dict[re.Pattern[str], str]:
        relative_translations = self.info.get("relative-type-regex", {})
        relative_dictionary = {}
        for key, value in relative_translations.items():
            translations = map(normalize_unicode, value) if normalize else value
            pattern = "|".join(sorted(translations, key=len, reverse=True))
            pattern = pattern.replace(r"(\d+", r"(?P<n>\d+")
            compiled_pattern = re.compile(
                rf"^(?:{pattern})$", re.UNICODE | re.IGNORECASE
            )
            relative_dictionary[compiled_pattern] = key
        return relative_dictionary

    def translate_search(  # noqa: PLR0912, PLR0915
        self, search_string: str, settings: "Settings | None" = None
    ) -> tuple[list[str], list[str]]:
        dashes = ["-", "——", "—", "～"]
        word_joint_unsupported_languages = ["zh", "ja"]
        sentences = self._sentence_split(search_string, settings=settings)
        dictionary = self._get_dictionary(settings=settings)
        translated: list[Any] = []
        original: list[Any] = []
        for sentence in sentences:
            original_tokens, simplified_tokens = self._simplify_split_align(
                sentence, settings=settings
            )
            translated_chunk: list[str | None] = []
            original_chunk: list[str] = []
            last_token_index = len(simplified_tokens) - 1
            skip_next_token = False
            # Without spaces between words, brackets enclose parts of a date,
            # e.g. the weekday of "2016年3月21日(月)".
            enclosed_dates = "no_word_spacing" not in self.info
            attached_group_end = None
            known_group_ends: dict[int, int | None] = {}
            weekday_chunk: list[str | None] | None = None
            weekdays_checked = 0
            for i, word in enumerate(simplified_tokens):
                next_word = simplified_tokens[i + 1] if i < last_token_index else ""
                current_and_next_joined = self._join_chunk(
                    [word, next_word], settings=settings
                )
                if skip_next_token:
                    skip_next_token = False
                    continue

                if (
                    enclosed_dates
                    and translated_chunk
                    and word.startswith(_OPENING_MARKS)
                ):
                    attached_group_end = self._attached_group_end(
                        simplified_tokens,
                        original_tokens,
                        i,
                        dictionary,
                        known_group_ends,
                    )
                    if translated_chunk is not weekday_chunk:
                        weekday_chunk = translated_chunk
                        weekdays_checked = 0
                    if attached_group_end is None:
                        # Only tokens added since the last bracket are looked
                        # at: the chunk only ever grows until it is replaced.
                        weekdays_checked = _first_non_weekday(
                            translated_chunk, weekdays_checked
                        )
                    if attached_group_end is None and weekdays_checked < len(
                        translated_chunk
                    ):
                        # Brackets and quotes enclose a date of their own,
                        # unless they only add a time, a timezone or a weekday
                        # to the preceding date, e.g. "8 May 2020 (16:05)", or
                        # the preceding date is only a weekday, e.g.
                        # "Thu (12 Feb 2016)".
                        translated.append(translated_chunk)
                        translated_chunk = []
                        original.append(original_chunk)
                        original_chunk = []

                if word in {"", " "}:
                    translated_chunk.append(word)
                    original_chunk.append(original_tokens[i])
                elif (
                    next_word
                    and (
                        current_and_next_joined in dictionary
                        or self._is_weekday_modifier_entry(
                            current_and_next_joined.strip(PUNCTUATION), dictionary
                        )
                    )
                    and word not in dashes
                    and self.shortname.split("-")[0]
                    not in word_joint_unsupported_languages
                ):
                    if (
                        translated_chunk
                        and self._is_weekday_modifier_entry(
                            current_and_next_joined.strip(PUNCTUATION), dictionary
                        )
                        and not self._in_dictionary(word, dictionary)
                    ):
                        # The first word would end the chunk on its own, e.g.
                        # "last" in "yesterday and last friday", so the entry
                        # starts a new chunk.
                        translated.append(translated_chunk)
                        translated_chunk = []
                        original.append(original_chunk)
                        original_chunk = []
                    translated_chunk.append(
                        self._translate_token(current_and_next_joined, dictionary)
                    )
                    original_chunk.append(
                        self._join_chunk(
                            [original_tokens[i], original_tokens[i + 1]],
                            settings=settings,
                        )
                    )
                    skip_next_token = True
                elif word in dictionary and word not in dashes:
                    translated_chunk.append(dictionary[word])
                    original_chunk.append(original_tokens[i])
                elif word.strip(PUNCTUATION) in dictionary and word not in dashes:
                    translated_chunk.append(self._translate_token(word, dictionary))
                    original_chunk.append(original_tokens[i])
                elif self._token_with_digits_is_ok(word) or (
                    translated_chunk and word_is_tz(original_tokens[i])
                ):
                    translated_chunk.append(word)
                    original_chunk.append(original_tokens[i])
                elif translated_chunk:
                    translated.append(translated_chunk)
                    translated_chunk = []
                    original.append(original_chunk)
                    original_chunk = []
                last_index = i + 1 if skip_next_token else i
                if (
                    enclosed_dates
                    and translated_chunk
                    and last_index != attached_group_end
                    and simplified_tokens[last_index]
                    .rstrip(",.;:")
                    .endswith(_CLOSING_MARKS)
                ):
                    translated.append(translated_chunk)
                    translated_chunk = []
                    original.append(original_chunk)
                    original_chunk = []
            if translated_chunk:
                translated.append(translated_chunk)
                original.append(original_chunk)
        for i in range(len(translated)):
            if "in" in translated[i]:
                translated[i] = self._clear_future_words(translated[i])
            tokens = list(filter(bool, translated[i]))
            if "no_word_spacing" in self.info and tokens:
                # "1hour ago" parses, "1hourago" does not.
                tokens = [
                    " ago" if j and word == "ago" else word
                    for j, word in enumerate(tokens)
                ]
                # Digits from two tokens, e.g. "2020-9-1" and "2 day ago", stay apart.
                tokens = [
                    f" {word}"
                    if j and word[:1].isdigit() and tokens[j - 1][-1:].isdigit()
                    else word
                    for j, word in enumerate(tokens)
                ]
                # The full-width colon of a label, e.g. "日期：2020年12月28日",
                # sticks to the date that follows it.
                if tokens[0] == ":" and tokens[1:2] and tokens[1][:1].isdigit():
                    tokens = tokens[1:]
            translated[i] = self._join_chunk(tokens, settings=settings)
            original[i] = self._join_chunk(
                list(filter(bool, original[i])), settings=settings
            )
        return translated, original

    def _get_abbreviations(self, settings: "Settings | None") -> list[str]:
        dictionary = self._get_dictionary(settings=settings)
        with self._lock:
            if self._abbreviations is None:
                self._abbreviations = [
                    item for item in dictionary if item.endswith(".") and len(item) > 1
                ]
            return self._abbreviations

    def _get_sentence_splitter(self, settings: "Settings | None") -> re.Pattern[str]:
        with self._lock:
            if self._sentence_splitter is not None:
                return self._sentence_splitter

            abbreviations = self._get_abbreviations(settings=settings)
            digit_abbreviations = ["[0-9]"]  # numeric date with full stop
            abbreviation_string = ""

            for abbreviation in abbreviations:
                abbreviation_string += (
                    "(?<! " + abbreviation[:-1] + ")"
                )  # negative lookbehind

            # The full stop of an abbreviated month name, e.g. "31 Jul. 1999"
            # or French "5 déc. 2020".
            #
            # Which spellings of a month are abbreviations is not something the
            # translation data records, and it cannot be inferred from their
            # length: a shorter spelling is as likely to be another full form,
            # e.g. Russian "август" beside the genitive "августа". So every
            # spelling is accepted here, and the full stop is kept only where a
            # day number or a year around it makes the whole a date. That is
            # what keeps a sentence ending in a month name, e.g. "The event is
            # in May. 12 people attended.", splitting as before.
            month_names = [
                name for key in _MONTH_KEYS for name in self.info.get(key, [])
            ]
            if month_names:
                months = "(?i:" + "|".join(map(re.escape, month_names)) + ")"
                space = r"[^\S\r\n]"
                abbreviation_string += (
                    # "31 Jul. 1999", and "10. jul. 2017" for the locales whose
                    # day number keeps its own full stop below.
                    r"(?!(?<=\b\d{1,2}\.?" + space + r"{1,3}" + months + r")"
                    r"\.(?=" + space + r"*\d{4}\b))"
                    # "Jan. 5, 2020"
                    r"(?!(?<=\b" + months + r")\."
                    r"(?="
                    + space
                    + r"*\d{1,2}(?:st|nd|rd|th)?,?"
                    + space
                    + r"*\d{4}\b))"
                )
            # "a.m."/"p.m." in either case, which the splitter would otherwise
            # treat as the ends of two separate one-letter sentences.
            abbreviation_string += (
                r"(?!(?<=\b(?i:[ap]))\.(?=(?i:m\.)))"
                r"(?!(?<=\b(?i:[ap]\.m))\.)"
            )

            if self.shortname in ["fi", "cs", "hu", "de", "da"]:
                for digit_abbreviation in digit_abbreviations:
                    abbreviation_string += (
                        "(?<!" + digit_abbreviation + ")"
                    )  # negative lookbehind

            # Lookbehinds make groups 3, 4 and 6 match a punctuation run only
            # from its start, so that a long run not followed by whitespace is
            # scanned once.
            splitters_dict = {
                1: r"[\.!?;…\r\n]+(?:\s|$)*",  # most European, Tagalog, Hebrew,
                # Georgian, Indonesian, Vietnamese
                2: r"[\.!?;…\r\n]+(\s*[¡¿]*|$)|[¡¿]+",  # Spanish
                3: r"(?<![|!?;])[|!?;\r\n]+(?:\s|$)+",  # Hindi and Bangla
                4: r"(?<![。…‥\.!?？！;])[。…‥\.!?？！;\r\n]+(?:\s|$)+",  # Japanese
                # and Chinese
                5: r"[\r\n]+",  # Thai
                6: r"(?<![؟!\.…])[\r\n؟!\.…]+(?:\s|$)+",
            }  # Arabic and Farsi
            # Full stops of fractional seconds and of dates like 13.07.2016.
            abbreviation_string += (
                r"(?!(?<=:\d\d)\.\d|(?<=\d)\.\d+\.\d|(?<=\d\.\d+)\.\d)"
            )
            split_reg = (
                abbreviation_string
                + splitters_dict[self.info.get("sentence_splitter_group", 1)]
            )
            self._sentence_splitter = re.compile(split_reg)
            return self._sentence_splitter

    def _sentence_split(
        self, string: str, settings: "Settings | None"
    ) -> Iterator[str]:
        return filter(
            None, self._get_sentence_splitter(settings=settings).split(string)
        )

    def _simplify_split_align(
        self, original: str, settings: "Settings | None"
    ) -> tuple[list[str], list[str]]:
        # TODO: Switch to new split method.
        original_tokens = self._word_split(
            self._break_standalone_marks(original), settings=settings
        )
        simplified_tokens = self._word_split(
            self._simplify(normalize_unicode(original), settings=settings),
            settings=settings,
        )
        if len(original_tokens) == len(simplified_tokens):
            return original_tokens, simplified_tokens

        original_keys = [normalize_unicode(token.lower()) for token in original_tokens]
        if len(original_tokens) < len(simplified_tokens):
            original_tokens = self._pad_with_empties(
                original_tokens, original_keys, simplified_tokens
            )
        else:
            simplified_tokens = self._pad_with_empties(
                simplified_tokens, simplified_tokens, original_keys
            )
        return original_tokens, simplified_tokens

    @staticmethod
    def _pad_with_empties(
        tokens: list[str], keys: list[str], other_keys: list[str]
    ) -> list[str]:
        """Return ``tokens``, the shorter of two lists, padded with empty
        strings to ``len(other_keys)`` items so that it lines up with the other
        list. ``keys[i]`` and ``other_keys[j]`` are the forms of ``tokens[i]``
        and of the other list's j-th token that are compared.

        A token is held back by an empty string when it does not match the
        other list's token at its position, but only after one token that
        did not match has been kept in place. The empty strings are appended,
        never inserted into the list, and the surplus ones, if any, are dropped
        in one more pass, so the time grows linearly with the lengths.
        """
        padded: list[str] = []
        position = 0
        add_empty = False
        for key in other_keys:
            if position < len(tokens):
                if keys[position] == key:
                    add_empty = False
                elif add_empty:
                    padded.append("")
                    continue
                else:
                    add_empty = True
                padded.append(tokens[position])
                position += 1
            else:
                padded.append("")
        # Tokens left over make the list too long: the first empty strings
        # go, which there are enough of, as the other list is longer.
        surplus = len(tokens) - position
        padded.extend(tokens[position:])
        if not surplus:
            return padded
        kept: list[str] = []
        for token in padded:
            if surplus and not token:
                surplus -= 1
            else:
                kept.append(token)
        return kept

    def _get_split_dictionary(
        self, settings: "Settings | None"
    ) -> dict[str, str | None]:
        assert settings is not None
        with self._lock:
            if self._split_dictionary is None:
                # The split dictionary is always built from the normalized
                # dictionary, regardless of the ``NORMALIZE`` setting.
                dictionary = self._bind_settings(
                    self._get_normalized_dictionary(settings), settings
                )
                self._split_dictionary = self._split_dict(dictionary)
            return self._split_dictionary

    def _split_dict(self, dictionary: Dictionary) -> dict[str, str | None]:
        newdict = {}
        for item in dictionary:
            if " " in item:
                items = item.split()
                for i in items:
                    newdict[i] = dictionary[item]
            else:
                newdict[item] = dictionary[item]
        return newdict

    @staticmethod
    def _break_standalone_marks(string: str) -> str:
        """Insert a word break after a standalone spacing-modifier mark
        (e.g. the acute accent "´" in "C´1997") when it is glued to
        non-space characters on both sides.
        """
        last = len(string) - 1
        pieces: list[str] = []
        for i, char in enumerate(string):
            pieces.append(char)
            if (
                0 < i < last
                and not char.isspace()
                and normalize_unicode(char) == " "
                and not string[i - 1].isspace()
                and not string[i + 1].isspace()
            ):
                pieces.append(" ")
        return "".join(pieces)

    def _word_split(self, string: str, settings: "Settings | None") -> list[str]:
        if "no_word_spacing" in self.info:
            return self._split(string, keep_formatting=True, settings=settings)
        return string.split()

    def _split(
        self,
        date_string: str,
        keep_formatting: bool,
        settings: "Settings | None" = None,
    ) -> list[str]:
        tokens = [date_string]
        tokens = list(self._split_tokens_with_regex(tokens, r"(\d+)"))
        return list(
            self._split_tokens_by_known_words(
                tokens, keep_formatting, settings=settings
            )
        )

    def _split_tokens_with_regex(self, tokens: list[Any], regex: str) -> Iterator[str]:
        tokens = tokens[:]
        for i, token in enumerate(tokens):
            tokens[i] = re.split(regex, token)
        return filter(bool, chain.from_iterable(tokens))

    def _split_tokens_by_known_words(
        self,
        tokens: list[Any],
        keep_formatting: bool,
        settings: "Settings | None" = None,
    ) -> list[str]:
        dictionary = self._get_dictionary(settings)
        for i, token in enumerate(tokens):
            tokens[i] = dictionary.split(token, keep_formatting)
        return list(chain.from_iterable(tokens))

    @staticmethod
    def _is_weekday_modifier_entry(token: str, dictionary: Dictionary) -> bool:
        return token in dictionary and dictionary[token] in _WEEKDAY_MODIFIER_ENTRIES

    @staticmethod
    def _in_dictionary(token: str, dictionary: Dictionary) -> bool:
        return token in dictionary or token.strip(PUNCTUATION) in dictionary

    @staticmethod
    def _translate_token(token: str, dictionary: Dictionary) -> str | None:
        """Translate *token*, keeping the punctuation around it if *dictionary*
        only knows it without punctuation."""
        if token in dictionary:
            return dictionary[token]
        translation = dictionary[token.strip(PUNCTUATION)]
        if not translation:
            return translation
        start = len(token) - len(token.lstrip(PUNCTUATION))
        end = len(token.rstrip(PUNCTUATION))
        return token[:start] + translation + token[end:]

    @staticmethod
    def _attached_group_end(
        simplified_tokens: list[str],
        original_tokens: list[str],
        start: int,
        dictionary: Dictionary,
        known_ends: dict[int, int | None],
    ) -> int | None:
        """Return the index of the token that closes the group *start* opens,
        if the group only holds a time, a timezone or a weekday, which belong
        to the date before it.

        *known_ends* is filled with every result found on the way, so that
        passing the same dictionary for several groups of the same tokens
        looks at each token only a constant number of times, instead of
        scanning to the end of the tokens for every group.
        """
        if start in known_ends:
            return known_ends[start]
        end = None
        last = len(simplified_tokens) - 1
        for i in range(start, len(simplified_tokens)):
            token = simplified_tokens[i].rstrip(",.;:")
            bare = token.strip(PUNCTUATION)
            original_bare = original_tokens[i].strip(PUNCTUATION + ",.;:")
            if bare and not (
                _ENCLOSED_TIME.fullmatch(bare)
                or (
                    bare in dictionary
                    and (not dictionary[bare] or dictionary[bare] in _ENCLOSED_WORDS)
                )
                or (original_bare.isupper() and is_timezone_token(original_bare))
            ):
                last = i
                break
            if token.endswith(_CLOSING_MARKS) and (i > start or len(token) > 1):
                end = i
                last = i if i == start else i - 1
                break
        # Each group that opens between *start* and *last* is scanned over the
        # same tokens, to the same end: no token in between closes a group, or
        # the scan would have stopped there. *last* is the token where the scan
        # stopped, except for a closing token: a lone quote or bracket closes
        # a group only if it does not open it, so it is not *last* then.
        for i in range(start, last + 1):
            known_ends[i] = end
        return end

    def _join_chunk(self, chunk: Sequence[str], settings: "Settings | None") -> str:
        if "no_word_spacing" in self.info:
            return self._join(chunk, separator="", settings=settings)
        return re.sub(r"\s{2,}", " ", " ".join(chunk))

    def _token_with_digits_is_ok(self, token: str) -> bool:
        if "no_word_spacing" in self.info:
            return re.search(r"[\d\.:\-/]+", token) is not None

        return re.search(r"\d+", token) is not None

    def _simplify(self, date_string: str, settings: "Settings | None" = None) -> str:
        return self._simplify_prepared(self._prepare_to_simplify(date_string), settings)

    def _prepare_to_simplify(self, date_string: str) -> str:
        date_string = date_string.lower()
        if self._translates_letters:
            date_string = _translate_letters(date_string)
        return date_string

    def _simplify_prepared(
        self, date_string: str, settings: "Settings | None" = None
    ) -> str:
        simplifications = self._get_simplifications(settings=settings)

        if self.info.get("name") == "ru":
            date_string = self._process_russian_compound_ordinals(
                date_string, simplifications
            )
        else:
            date_string = self._apply_simplifications(date_string, simplifications)

        return date_string

    def _apply_simplifications(
        self,
        date_string: str,
        simplifications: Sequence[Mapping[re.Pattern[str], str]],
    ) -> str:
        start = 0
        if date_string == date_string.lower():
            # A simplification that requires letters that the date string
            # lacks leaves it as it is, lowercase.
            key = letter_key(date_string)
            candidates = self._simplifications_for(simplifications, key)
            position = 0
            while position < len(candidates):
                index = candidates[position]
                position += 1
                pattern, replacement = next(iter(simplifications[index].items()))
                simplified = pattern.sub(replacement, date_string).lower()
                if simplified == date_string:
                    continue
                date_string = simplified
                if date_string != date_string.lower():
                    start = index + 1
                    break
                new_key = letter_key(date_string)
                if new_key != key:
                    key = new_key
                    candidates = self._simplifications_for(simplifications, key)
                    position = bisect_right(candidates, index)
            else:
                return date_string
        for simplification in islice(simplifications, start, None):
            pattern, replacement = next(iter(simplification.items()))
            date_string = pattern.sub(replacement, date_string).lower()
        return date_string

    def _simplifications_for(
        self,
        simplifications: Sequence[Mapping[re.Pattern[str], str]],
        key: frozenset[str],
    ) -> tuple[int, ...]:
        """Return the indexes of the *simplifications* that may apply to a
        string with *key* as its :func:`letter_key`."""
        known = self._letter_requirements.get(id(simplifications))
        if known is None or known[0] is not simplifications:
            requirements = tuple(
                _required_letters(next(iter(simplification)))
                for simplification in simplifications
            )
            known = self._remember_letter_requirement(
                simplifications,
                (requirements, _next_number(_simplification_numbers)),
            )
        requirements, number = known[1]
        indexes: tuple[int, ...] | None = _SIMPLIFICATIONS.get((number, key))
        if indexes is None:
            indexes = tuple(
                index
                for index, required in enumerate(requirements)
                if not any(letters.isdisjoint(key) for letters in required)
            )
            if len(key) <= _MAX_LETTERS:
                if len(_SIMPLIFICATIONS) >= _MAX_SIMPLIFICATIONS:
                    _SIMPLIFICATIONS.clear()
                _SIMPLIFICATIONS[number, key] = indexes
        return indexes

    def _required_by_any(
        self, patterns: Iterable[re.Pattern[str]]
    ) -> tuple[frozenset[str], ...]:
        """Return sets of letters such that a string can only match one of
        *patterns* if it has a letter of each set (see
        :func:`required_letters`)."""
        known = self._letter_requirements.get(id(patterns))
        if known is None or known[0] is not patterns:
            required: tuple[frozenset[str], ...] = ()
            if not any(pattern.flags & re.VERBOSE for pattern in patterns):
                required = required_letters(
                    "|".join(f"(?:{pattern.pattern})" for pattern in patterns)
                )
            known = self._remember_letter_requirement(patterns, required)
        result: tuple[frozenset[str], ...] = known[1]
        return result

    def _remember_letter_requirement(
        self, patterns: Any, requirement: Any
    ) -> tuple[Any, Any]:
        # The collections of patterns of a locale are few and live as long as
        # it does; anything else is forgotten.
        if len(self._letter_requirements) >= 8:
            self._letter_requirements.clear()
        known = self._letter_requirements[id(patterns)] = (patterns, requirement)
        return known

    def _process_russian_compound_ordinals(
        self,
        date_string: str,
        simplifications: Sequence[Mapping[re.Pattern[str], str]],
    ) -> str:
        """Process Russian compound ordinals mathematically (двадцать + первое = 21)."""
        date_string = self._apply_simplifications(date_string, simplifications)

        def replace_number_pairs(match: re.Match[str]) -> str:
            first, second = match.groups()
            # Numbers can be too long for int(), so check their digits first.
            if first not in ("20", "30") or len(second) != 1:
                return match.group(0)
            try:
                result = int(first) + int(second)
            except ValueError:
                # A digit that the regular expression matches but int() does not
                # know, e.g. one added to Unicode after this Python version.
                return match.group(0)
            if second != "0" and result <= 31:
                return str(result)
            return match.group(0)

        number_pair_pattern = r"\b(\d+)\s+(\d+)\b"
        return re.sub(number_pair_pattern, replace_number_pairs, date_string)

    def _get_simplifications(
        self, settings: "Settings | None" = None
    ) -> list[dict[re.Pattern[str], str]]:
        assert settings is not None
        with self._lock:
            patterns = self._get_simplification_patterns(settings)
            if settings.NORMALIZE:
                if self._normalized_simplifications is None:
                    # Assign only once fully built so other threads never observe
                    # a partially-populated list.
                    self._normalized_simplifications = [
                        {re.compile(pattern, flags=re.I | re.U): replacement}
                        for pattern, replacement in patterns
                    ]
                return self._normalized_simplifications

            if self._simplifications is None:
                self._simplifications = [
                    {re.compile(pattern, flags=re.I | re.U): replacement}
                    for pattern, replacement in patterns
                ]
            return self._simplifications

    def _get_simplification_patterns(
        self, settings: "Settings"
    ) -> list[tuple[str, str]]:
        """Return the text of the pattern of each simplification and what it
        puts in. The patterns are only compiled to simplify a date string:
        the words and the letters that they can match are read in their text,
        and most locales turn a date string down by those."""
        no_word_spacing = _parse_bool(self.info.get("no_word_spacing", False))
        with self._lock:
            if settings.NORMALIZE:
                if self._normalized_simplification_patterns is None:
                    self._normalized_simplification_patterns = [
                        (_simplification_pattern(pattern, no_word_spacing), replacement)
                        for simplification in self._generate_simplifications(
                            normalize=True
                        )
                        for pattern, replacement in [next(iter(simplification.items()))]
                    ]
                return self._normalized_simplification_patterns
            if self._simplification_patterns is None:
                self._simplification_patterns = [
                    (_simplification_pattern(pattern, no_word_spacing), replacement)
                    for simplification in self._generate_simplifications(
                        normalize=False
                    )
                    for pattern, replacement in [next(iter(simplification.items()))]
                ]
            return self._simplification_patterns

    def _generate_simplifications(
        self, normalize: bool = False
    ) -> list[dict[str, str]]:
        simplifications = []
        for simplification in self.info.get("simplifications", []):
            c_simplification: dict[str, str] = {}
            key, value = next(iter(simplification.items()))
            if normalize:
                key = normalize_unicode(key)

            if isinstance(value, int):
                c_simplification[key] = str(value)
            else:
                c_simplification[key] = normalize_unicode(value) if normalize else value

            simplifications.append(c_simplification)
        return simplifications

    def _clear_future_words(self, words: list[str]) -> list[str]:
        freshness_words = {
            "century",
            "decade",
            "fortnight",
            "day",
            "week",
            "month",
            "year",
            "hour",
            "minute",
            "second",
        }
        # A unit keeps the punctuation it was written next to, so "2 hours,"
        # becomes "hour,". That is still the unit of a future expression, and
        # dropping the "in" of one is what turns it into a past date.
        bare_words = {word.strip(PUNCTUATION) for word in words if word}
        if bare_words.isdisjoint(freshness_words):
            words[words.index("in")] = ""
        return words

    def _join(
        self,
        tokens: Sequence[str],
        separator: str = " ",
        settings: "Settings | None" = None,
    ) -> str:
        if not tokens:
            return ""

        capturing_splitters = self._get_splitters(settings)["capturing"]
        joined = tokens[0]
        for i in range(1, len(tokens)):
            left, right = tokens[i - 1], tokens[i]
            if left not in capturing_splitters and right not in capturing_splitters:
                joined += separator
            joined += right

        return joined

    def _get_dictionary(self, settings: "Settings | None" = None) -> Dictionary:
        assert settings is not None
        dictionary: Dictionary
        if not settings.NORMALIZE:
            dictionary = self._get_base_dictionary()
        else:
            dictionary = self._get_normalized_dictionary(settings)
        # The same settings ask for the same dictionary for every date string.
        bound = self._bound_dictionary
        if (
            bound is not None
            and bound[0] is dictionary
            and bound[1] is settings
            and bound[2] == settings.SKIP_TOKENS
        ):
            return bound[3]
        result = self._bind_settings(dictionary, settings)
        self._bound_dictionary = (
            dictionary,
            settings,
            list(settings.SKIP_TOKENS),
            result,
        )
        return result

    def _get_base_dictionary(self) -> Dictionary:
        with self._lock:
            if self._dictionary is None:
                self._generate_dictionary()
            assert self._dictionary is not None
            return self._dictionary

    def _get_normalized_dictionary(
        self, settings: "Settings | None" = None
    ) -> NormalizedDictionary:
        with self._lock:
            if self._normalized_dictionary is None:
                self._generate_normalized_dictionary()
            assert self._normalized_dictionary is not None
            return self._normalized_dictionary

    @staticmethod
    def _bind_settings(dictionary: _D, settings: "Settings") -> _D:
        # A shallow copy shares the heavy state (translations, regex caches) by
        # reference but gets its own settings, so the shared, cached dictionary
        # instance is not mutated per call.
        bound = copy.copy(dictionary)
        bound._settings = settings
        return bound

    def _get_wordchars(self, settings: "Settings | None" = None) -> set[str]:
        with self._lock:
            if self._wordchars is None:
                self._set_wordchars(settings)
            assert self._wordchars is not None
            return self._wordchars

    def _get_splitters(self, settings: "Settings | None" = None) -> dict[str, set[str]]:
        with self._lock:
            if self._splitters is None:
                self._set_splitters(settings)
            assert self._splitters is not None
            return self._splitters

    def _set_splitters(self, settings: "Settings | None" = None) -> None:
        splitters: dict[str, set[str]] = {
            # The ones that split string only if they are not surrounded by letters from both sides:
            "wordchars": set(),
            # The ones that are not filtered out from tokens after split:
            "capturing": set(),
        }
        splitters["capturing"] |= set(ALWAYS_KEEP_TOKENS)

        wordchars = self._get_wordchars(settings)
        skip = set(self.info.get("skip", [])) | splitters["capturing"]
        for token in skip:
            if not re.match(r"^\W+$", token, re.UNICODE):
                continue
            if token in wordchars:
                splitters["wordchars"].add(token)

        self._splitters = splitters

    def _set_wordchars(self, settings: "Settings | None" = None) -> None:
        wordchars: set[str] = set()
        for word in self._get_dictionary(settings):
            if re.match(r"^[\W\d_]+$", word, re.UNICODE):
                continue
            for char in word:
                wordchars.add(char.lower())

        self._wordchars = wordchars - {" "} | {
            "0",
            "1",
            "2",
            "3",
            "4",
            "5",
            "6",
            "7",
            "8",
            "9",
        }

    def get_wordchars_for_detection(self, settings: "Settings | None") -> set[str]:
        with self._lock:
            if self._wordchars_for_detection is not None:
                return self._wordchars_for_detection
            wordchars: set[str] = set()
            for word in self._get_dictionary(settings):
                if re.match(r"^[\W\d_]+$", word, re.UNICODE):
                    continue
                for char in word:
                    wordchars.add(char.lower())
            self._wordchars_for_detection = wordchars - {
                "0",
                "1",
                "2",
                "3",
                "4",
                "5",
                "6",
                "7",
                "8",
                "9",
                ":",
                "(",
                ")",
                "'",
                "q",
                "a",
                "m",
                "p",
                " ",
            }
        return self._wordchars_for_detection

    def _generate_dictionary(self, settings: "Settings | None" = None) -> None:
        self._dictionary = Dictionary(self.info, settings=settings)

    def _generate_normalized_dictionary(
        self, settings: "Settings | None" = None
    ) -> None:
        self._normalized_dictionary = NormalizedDictionary(self.info, settings=settings)

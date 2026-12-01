"""Pluggable dictionary entry parser abstraction for Yomitan and MDict (.mdx) dictionaries."""

from hiroba.dictionaries.parsers import (
    AudioRef,
    DictionaryEntryParser,
    DictionaryParserRegistry,
    GenericHtmlEntryParser,
    LdoceEntryParser,
    OaldpeEntryParser,
    POSSection,
    ParsedEntry,
    YomitanEntryParser,
    default_parser_registry,
    extract_audio_refs_from_entries,
    normalize_english_pos,
    parse_term_entries,
    parse_term_entry,
    register_dictionary_parser,
)

__all__ = [
    "AudioRef",
    "DictionaryEntryParser",
    "DictionaryParserRegistry",
    "GenericHtmlEntryParser",
    "LdoceEntryParser",
    "OaldpeEntryParser",
    "POSSection",
    "ParsedEntry",
    "YomitanEntryParser",
    "default_parser_registry",
    "extract_audio_refs_from_entries",
    "normalize_english_pos",
    "parse_term_entries",
    "parse_term_entry",
    "register_dictionary_parser",
]

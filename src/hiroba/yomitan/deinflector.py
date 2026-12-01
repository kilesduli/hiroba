"""Rule-based Japanese verb and adjective deinflector for Yomitan lookups."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

# Public dictionary-form condition identifiers matching Yomitan term bank rules
DICT_RULES = frozenset({"v1", "v5", "vs", "vk", "vz", "adj-i"})

# Internal intermediate condition markers (filtered out from final dictionary results)
_V1 = frozenset({"v1"})
_V5 = frozenset({"v5"})
_VS = frozenset({"vs"})
_VK = frozenset({"vk"})
_VZ = frozenset({"vz"})
_ADJ_I = frozenset({"adj-i"})
_TE = frozenset({"te"})
_DE = frozenset({"de"})
_SURFACE = frozenset()  # Only matches raw input (uninflected start)


@dataclass(frozen=True)
class _Rule:
    kana_in: str
    kana_out: str
    rules_in: frozenset[str]
    rules_out: frozenset[str]
    reason: str
    whole_word: bool = False


@dataclass
class DeinflectionCandidate:
    """A candidate dictionary form produced by Japanese deinflection."""

    term: str
    rules: frozenset[str] = field(default_factory=frozenset)
    reasons: list[str] = field(default_factory=list)


def _build_rules() -> list[_Rule]:
    rules: list[_Rule] = []

    def add(
        kana_in: str,
        kana_out: str,
        rules_in: frozenset[str],
        rules_out: frozenset[str],
        reason: str,
        whole_word: bool = False,
    ) -> None:
        rules.append(_Rule(kana_in, kana_out, rules_in, rules_out, reason, whole_word))

    # --- Godan stem mappings ---
    # i-row (masu-stem) -> u-row (dictionary form)
    godan_i_to_u = (
        ("い", "う"),
        ("き", "く"),
        ("ぎ", "ぐ"),
        ("し", "す"),
        ("ち", "つ"),
        ("に", "ぬ"),
        ("び", "ぶ"),
        ("み", "む"),
        ("り", "る"),
    )
    # a-row (nai/passive/causative stem) -> u-row
    godan_a_to_u = (
        ("わ", "う"),
        ("か", "く"),
        ("が", "ぐ"),
        ("さ", "す"),
        ("た", "つ"),
        ("な", "ぬ"),
        ("ば", "ぶ"),
        ("ま", "む"),
        ("ら", "る"),
    )
    # e-row (potential/conditional/imperative stem) -> u-row
    godan_e_to_u = (
        ("え", "う"),
        ("け", "く"),
        ("げ", "ぐ"),
        ("せ", "す"),
        ("て", "つ"),
        ("ね", "ぬ"),
        ("べ", "ぶ"),
        ("め", "む"),
        ("れ", "る"),
    )
    # o-row (volitional stem) -> u-row
    godan_o_to_u = (
        ("お", "う"),
        ("こ", "く"),
        ("ご", "ぐ"),
        ("そ", "す"),
        ("と", "つ"),
        ("の", "ぬ"),
        ("ぼ", "ぶ"),
        ("も", "む"),
        ("ろ", "る"),
    )

    # --- 1. Polite forms (ます / ました / ません / ませんでした / ましょう / まして) ---
    polite_suffixes = (
        ("ます", "polite"),
        ("ました", "polite past"),
        ("ません", "polite negative"),
        ("ませんでした", "polite negative past"),
        ("ましょう", "polite volitional"),
        ("まして", "polite -te"),
    )
    for suf, reason in polite_suffixes:
        # Ichidan
        add(suf, "る", _SURFACE, _V1, reason)
        # Godan
        for i_kana, u_kana in godan_i_to_u:
            add(f"{i_kana}{suf}", u_kana, _SURFACE, _V5, reason)
        # Suru
        add(f"し{suf}", "する", _SURFACE, _VS, reason)
        # Kuru
        add(f"き{suf}", "くる", _SURFACE, _VK, reason)
        add(f"来{suf}", "来る", _SURFACE, _VK, reason)
        # Zuru
        add(f"じ{suf}", "ずる", _SURFACE, _VZ, reason)

    # Special honorific godan verbs whose masu-stem uses い instead of り
    for hon_stem, hon_dict in (
        ("いらっしゃい", "いらっしゃる"),
        ("おっしゃい", "おっしゃる"),
        ("ください", "くださる"),
        ("ござい", "ござる"),
        ("なさい", "なさる"),
        ("仰い", "仰る"),
        ("下さい", "下さる"),
    ):
        for suf, reason in polite_suffixes:
            add(f"{hon_stem}{suf}", hon_dict, _SURFACE, _V5, reason, whole_word=True)

    # --- 2. Progressive / subsidiary verbs chaining onto -te / -de ---
    for aux_te, aux_de, aux_out, reason in (
        ("ている", "でいる", _V1, "progressive"),
        ("てる", "でる", _V1, "progressive"),
        ("ておる", "でおる", _V5, "progressive"),
        ("てしまう", "でしまう", _V5, "-te shimau"),
        ("ておく", "でおく", _V5, "-te oku"),
        ("てみる", "でみる", _V1, "-te miru"),
        ("てある", "である", _V5, "-te aru"),
        ("てくる", "でくる", _VK, "-te kuru"),
        ("て来る", "で来る", _VK, "-te kuru"),
        ("ていく", "でいく", _V5, "-te iku"),
        ("て行く", "で行く", _V5, "-te iku"),
        ("てくださる", "でくださる", _V5, "-te kudasaru"),
        ("てくれる", "でくれる", _V1, "-te kureru"),
        ("てあげる", "であげる", _V1, "-te ageru"),
        ("てもらう", "でもらう", _V5, "-te morau"),
        ("ていただく", "でいただく", _V5, "-te itadaku"),
    ):
        add(aux_te, "て", aux_out, _TE, reason)
        add(aux_de, "で", aux_out, _DE, reason)

    # Colloquial contractions (ちゃう / じゃう / とく / どく / てください)
    add("ちゃう", "て", _V5, _TE, "-te shimau")
    add("じゃう", "で", _V5, _DE, "-te shimau")
    add("とく", "て", _V5, _TE, "-te oku")
    add("どく", "で", _V5, _DE, "-te oku")
    add("てください", "て", _SURFACE, _TE, "polite request")
    add("でください", "で", _SURFACE, _DE, "polite request")

    # --- 3. Past (-た/-だ), -te (-て/-で), -tara, -tari ---
    for t_suf, d_suf, in_t, in_d, reason in (
        ("て", "で", _TE, _DE, "-te"),
        ("た", "だ", _SURFACE, _SURFACE, "past"),
        ("たら", "だら", _SURFACE, _SURFACE, "conditional -tara"),
        ("たり", "だり", _SURFACE, _SURFACE, "-tari"),
    ):
        # Ichidan
        add(t_suf, "る", in_t, _V1, reason)
        # Godan: った -> う/つ/る
        add(f"っ{t_suf}", "う", in_t, _V5, reason)
        add(f"っ{t_suf}", "つ", in_t, _V5, reason)
        add(f"っ{t_suf}", "る", in_t, _V5, reason)
        # Irregular 行く / いく
        add(f"行っ{t_suf}", "行く", in_t, _V5, reason)
        add(f"いっ{t_suf}", "いく", in_t, _V5, reason)
        # Godan: いた -> く, いだ -> ぐ
        add(f"い{t_suf}", "く", in_t, _V5, reason)
        add(f"い{d_suf}", "ぐ", in_d, _V5, reason)
        # Godan: した -> す
        add(f"し{t_suf}", "す", in_t, _V5, reason)
        # Godan: んだ -> ぬ/ぶ/む
        add(f"ん{d_suf}", "ぬ", in_d, _V5, reason)
        add(f"ん{d_suf}", "ぶ", in_d, _V5, reason)
        add(f"ん{d_suf}", "む", in_d, _V5, reason)
        # Suru
        add(f"し{t_suf}", "する", in_t, _VS, reason)
        # Kuru
        add(f"き{t_suf}", "くる", in_t, _VK, reason)
        add(f"来{t_suf}", "来る", in_t, _VK, reason)
        # Zuru
        add(f"じ{t_suf}", "ずる", in_t, _VZ, reason)

    # --- 4. Negative (ない / ず / ずに / ぬ / ん) ---
    # `ない` conjugates as adj-i so chaining adj-i rules (なかった, なくて, なければ)
    # automatically feeds into these rules!
    add("ない", "る", _ADJ_I, _V1, "negative")
    for a_kana, u_kana in godan_a_to_u:
        add(f"{a_kana}ない", u_kana, _ADJ_I, _V5, "negative")
    add("しない", "する", _ADJ_I, _VS, "negative")
    add("こない", "くる", _ADJ_I, _VK, "negative")
    add("来ない", "来る", _ADJ_I, _VK, "negative")
    add("じない", "ずる", _ADJ_I, _VZ, "negative")
    add("くない", "い", _ADJ_I, _ADJ_I, "negative")

    for neg_suf, reason in (("ず", "negative -zu"), ("ずに", "negative -zuni"), ("ぬ", "archaic negative"), ("ん", "negative")):
        add(neg_suf, "る", _SURFACE, _V1, reason)
        for a_kana, u_kana in godan_a_to_u:
            add(f"{a_kana}{neg_suf}", u_kana, _SURFACE, _V5, reason)
        add(f"せ{neg_suf}", "する", _SURFACE, _VS, reason)
        add(f"こ{neg_suf}", "くる", _SURFACE, _VK, reason)
        add(f"来{neg_suf}", "来る", _SURFACE, _VK, reason)

    # --- 5. Passive / Potential / Causative (all conjugate as v1) ---
    # Causative-passive
    add("させられる", "る", _V1, _V1, "causative-passive")
    add("させられる", "する", _V1, _VS, "causative-passive")
    add("こさせられる", "くる", _V1, _VK, "causative-passive")
    add("来させられる", "来る", _V1, _VK, "causative-passive")
    for a_kana, u_kana in godan_a_to_u:
        add(f"{a_kana}せられる", u_kana, _V1, _V5, "causative-passive")
        add(f"{a_kana}される", u_kana, _V1, _V5, "causative-passive")

    # Causative
    add("させる", "る", _V1, _V1, "causative")
    add("させる", "する", _V1, _VS, "causative")
    add("こさせる", "くる", _V1, _VK, "causative")
    add("来させる", "来る", _V1, _VK, "causative")
    for a_kana, u_kana in godan_a_to_u:
        add(f"{a_kana}せる", u_kana, _V1, _V5, "causative")

    # Passive / Ichidan potential
    add("られる", "る", _V1, _V1, "passive/potential")
    add("れる", "る", _V1, _V1, "potential")  # ra-nuki colloquial potential
    add("される", "する", _V1, _VS, "passive")
    add("こられる", "くる", _V1, _VK, "passive/potential")
    add("来られる", "来る", _V1, _VK, "passive/potential")
    for a_kana, u_kana in godan_a_to_u:
        add(f"{a_kana}れる", u_kana, _V1, _V5, "passive")

    # Godan potential (e-row + る)
    for e_kana, u_kana in godan_e_to_u:
        add(f"{e_kana}る", u_kana, _V1, _V5, "potential")

    # --- 6. Desire (-たい / -たがる) & masu-stem auxiliaries ---
    add("たい", "る", _ADJ_I, _V1, "desire")
    for i_kana, u_kana in godan_i_to_u:
        add(f"{i_kana}たい", u_kana, _ADJ_I, _V5, "desire")
    add("したい", "する", _ADJ_I, _VS, "desire")
    add("きたい", "くる", _ADJ_I, _VK, "desire")
    add("来たい", "来る", _ADJ_I, _VK, "desire")

    for aux_suf, aux_in, reason in (
        ("すぎる", _V1, "excessive"),
        ("過ぎる", _V1, "excessive"),
        ("やすい", _ADJ_I, "easy to"),
        ("にくい", _ADJ_I, "hard to"),
        ("ながら", _SURFACE, "while"),
        ("なさい", _SURFACE, "polite imperative"),
        ("そう", _SURFACE, "seeming"),
    ):
        add(aux_suf, "る", aux_in, _V1, reason)
        for i_kana, u_kana in godan_i_to_u:
            add(f"{i_kana}{aux_suf}", u_kana, aux_in, _V5, reason)
        add(f"し{aux_suf}", "する", aux_in, _VS, reason)
        add(f"き{aux_suf}", "くる", aux_in, _VK, reason)
        add(f"来{aux_suf}", "来る", aux_in, _VK, reason)

    # --- 7. Conditional (-ば) ---
    add("れば", "る", _SURFACE, _V1, "conditional")
    for e_kana, u_kana in godan_e_to_u:
        add(f"{e_kana}ば", u_kana, _SURFACE, _V5, "conditional")
    add("すれば", "する", _SURFACE, _VS, "conditional")
    add("くれば", "くる", _SURFACE, _VK, "conditional")
    add("来れば", "来る", _SURFACE, _VK, "conditional")
    add("ければ", "い", _SURFACE, _ADJ_I, "conditional")

    # --- 8. Volitional (-よう / -おう) ---
    add("よう", "る", _SURFACE, _V1, "volitional")
    for o_kana, u_kana in godan_o_to_u:
        add(f"{o_kana}う", u_kana, _SURFACE, _V5, "volitional")
    add("しよう", "する", _SURFACE, _VS, "volitional")
    add("こよう", "くる", _SURFACE, _VK, "volitional")
    add("来よう", "来る", _SURFACE, _VK, "volitional")

    # --- 9. Imperative ---
    add("ろ", "る", _SURFACE, _V1, "imperative")
    add("よ", "る", _SURFACE, _V1, "imperative")
    for e_kana, u_kana in godan_e_to_u:
        add(e_kana, u_kana, _SURFACE, _V5, "imperative")
    add("しろ", "する", _SURFACE, _VS, "imperative")
    add("せよ", "する", _SURFACE, _VS, "imperative")
    add("こい", "くる", _SURFACE, _VK, "imperative")
    add("来い", "来る", _SURFACE, _VK, "imperative")

    # --- 10. I-adjective inflections ---
    add("かった", "い", _SURFACE, _ADJ_I, "past")
    add("かったら", "い", _SURFACE, _ADJ_I, "conditional -tara")
    add("かったり", "い", _SURFACE, _ADJ_I, "-tari")
    add("くて", "い", _SURFACE, _ADJ_I, "-te")
    add("く", "い", _SURFACE, _ADJ_I, "adverbial")
    add("さ", "い", _SURFACE, _ADJ_I, "noun form")
    add("そう", "い", _SURFACE, _ADJ_I, "seeming")
    add("すぎる", "い", _V1, _ADJ_I, "excessive")
    add("過ぎる", "い", _V1, _ADJ_I, "excessive")

    # Irregular いい / よい / 良い
    for irr_in, irr_reason in (
        ("よかった", "past"),
        ("よくて", "-te"),
        ("よく", "adverbial"),
        ("よければ", "conditional"),
        ("よくない", "negative"),
        ("よくなかった", "negative past"),
        ("よさ", "noun form"),
    ):
        add(irr_in, "いい", _SURFACE, _ADJ_I, irr_reason, whole_word=True)
        add(irr_in, "よい", _SURFACE, _ADJ_I, irr_reason, whole_word=True)

    for irr_in, irr_reason in (
        ("良かった", "past"),
        ("良くて", "-te"),
        ("良く", "adverbial"),
        ("良ければ", "conditional"),
        ("良くない", "negative"),
        ("良くなかった", "negative past"),
        ("良さ", "noun form"),
    ):
        add(irr_in, "良い", _SURFACE, _ADJ_I, irr_reason, whole_word=True)

    return rules


_RULES: list[_Rule] = _build_rules()
_RULES_BY_LAST_CHAR: dict[str, list[_Rule]] = {}
for _r in _RULES:
    if _r.kana_in:
        _RULES_BY_LAST_CHAR.setdefault(_r.kana_in[-1], []).append(_r)


def deinflect(text: str, max_depth: int = 5) -> list[DeinflectionCandidate]:
    """Return candidate dictionary forms for an inflected Japanese word.

    The first candidate is always the original input with empty rules/reasons.
    """
    text = text.strip()
    if not text:
        return []

    results: list[DeinflectionCandidate] = [
        DeinflectionCandidate(term=text, rules=frozenset(), reasons=[])
    ]
    seen_states: set[tuple[str, frozenset[str]]] = {(text, frozenset())}

    queue: deque[tuple[str, frozenset[str], list[str], int]] = deque(
        [(text, frozenset(), [], 0)]
    )

    while queue:
        cur_term, cur_rules, cur_reasons, depth = queue.popleft()
        if depth >= max_depth or not cur_term:
            continue

        for rule in _RULES_BY_LAST_CHAR.get(cur_term[-1], ()):
            # Rule applicability:
            # - If cur_rules is empty (initial surface form), any rule can start.
            # - Otherwise, the rule's expected input condition must overlap cur_rules.
            if cur_rules:
                if not rule.rules_in or not (cur_rules & rule.rules_in):
                    continue

            if rule.whole_word:
                if cur_term != rule.kana_in:
                    continue
                new_term = rule.kana_out
            else:
                if not cur_term.endswith(rule.kana_in):
                    continue
                stem_len = len(cur_term) - len(rule.kana_in)
                # Require non-empty stem unless mapping entire short irregular verb
                if stem_len <= 0 and rule.kana_out not in ("する", "くる", "来る", "行く", "いく"):
                    continue
                new_term = cur_term[:stem_len] + rule.kana_out

            if not new_term:
                continue

            state = (new_term, rule.rules_out)
            if state in seen_states:
                continue
            seen_states.add(state)

            new_reasons = cur_reasons + [rule.reason]
            if rule.rules_out & DICT_RULES:
                results.append(
                    DeinflectionCandidate(
                        term=new_term,
                        rules=rule.rules_out & DICT_RULES,
                        reasons=new_reasons,
                    )
                )

            queue.append((new_term, rule.rules_out, new_reasons, depth + 1))

    return results


def rules_match(
    candidate_rules: frozenset[str],
    entry_rules: list[str],
    entry_def_tags: list[str] | None = None,
) -> bool:
    """Validate whether a dictionary entry's POS/deinflection rules match a candidate."""
    if not candidate_rules:
        return True

    def _matches_tag_list(tags: list[str]) -> bool:
        for raw in tags:
            t = raw.strip().lower()
            if not t:
                continue
            if t in candidate_rules:
                return True
            if "v5" in candidate_rules and (t.startswith("v5") or t in ("v", "vt", "vi")):
                return True
            if "v1" in candidate_rules and (t.startswith("v1") or t in ("v", "vt", "vi")):
                return True
            if "vs" in candidate_rules and t.startswith("vs"):
                return True
            if "vk" in candidate_rules and t.startswith("vk"):
                return True
            if "vz" in candidate_rules and t.startswith("vz"):
                return True
            if "adj-i" in candidate_rules and t.startswith("adj-i"):
                return True
        return False

    if entry_rules:
        return _matches_tag_list(entry_rules)

    if entry_def_tags:
        return _matches_tag_list(entry_def_tags)

    # Minimalist dictionaries without POS/rule annotations: allow as fallback
    return True

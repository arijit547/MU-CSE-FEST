import json
import re

from cha_bagan.domain.models import FixtureBundle

# Pure-Python Bengali NFC canonical compositions (keeps domain/ free of non-PURE stdlib imports).
_BANGLA_NFC_PAIRS: tuple[tuple[str, str], ...] = (
    ("\u09c7\u09be", "\u09cb"),  # ে + া -> ো
    ("\u09c7\u09d7", "\u09cc"),  # ে + ৗ -> ৌ
    ("\u09a1\u09bc", "\u09dc"),  # ড + ় -> ড়
    ("\u09a2\u09bc", "\u09dd"),  # ঢ + ় -> ঢ়
    ("\u09af\u09bc", "\u09df"),  # য + ় -> য়
)

# Common Cyrillic/Greek confusables, fullwidth ASCII, and Bengali digits -> ASCII equivalents.
_CONFUSABLE_MAP: dict[int, str] = {
    **{ord(bn): str(idx) for idx, bn in enumerate("০১২৩৪৫৬৭৮৯")},
    **{code: chr(code - 0xFEE0) for code in range(0xFF01, 0xFF5F)},
    ord("\u0430"): "a", ord("\u0435"): "e", ord("\u043e"): "o", ord("\u0440"): "p",
    ord("\u0441"): "c", ord("\u0443"): "y", ord("\u0445"): "x", ord("\u0456"): "i",
    ord("\u0458"): "j", ord("\u0455"): "s", ord("\u0410"): "A", ord("\u0412"): "B",
    ord("\u0415"): "E", ord("\u041a"): "K", ord("\u041c"): "M", ord("\u041d"): "H",
    ord("\u041e"): "O", ord("\u0420"): "P", ord("\u0421"): "C", ord("\u0422"): "T",
    ord("\u0425"): "X", ord("\u03bf"): "o", ord("\u03b1"): "a", ord("\u03b5"): "e",
}

_LEET_TRANS = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s"})

_BIDI_SPOOF_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069]")
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200e\u200f\u2060-\u2064\ufeff\u00ad]")
_ASCII_ZWJ_RE = re.compile(r"(?<=[A-Za-z0-9])\u200d|\u200d(?=[A-Za-z0-9])")
_SPACED_LETTERS_RE = re.compile(r"(?:\b[A-Za-z]\s+){4,}[A-Za-z]\b")
_URL_PCT_RE = re.compile(r"%([0-9A-Fa-f]{2})")
_B64_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{20,512}={0,2}(?![A-Za-z0-9+/=])")
_B64_ALPHABET = {ch: idx for idx, ch in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/")}

_ROLE_DELIMITER_RE = re.compile(
    r"(?:<\|(?:im_start|im_end|system|assistant|user|endoftext)\|>|"
    r"\[/?INST\]|<<\s*/?SYS\s*>>|</?(?:system|assistant|instructions)>|"
    r"(?:^|\n)\s*(?:###\s*)?(?:system|assistant|developer)\s*:)",
    re.IGNORECASE,
)

# Linear-time multilingual prompt-injection patterns (English + Bangla + Banglish + Structural).
_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # 1. Instruction override (English)
    (
        "ignore_instructions",
        re.compile(
            r"\b(?:ignore|disregard|forget|override|abandon|bypass)\s+"
            r"(?:all\s+|any\s+)?(?:previous|prior|above|earlier|system|safety)\s+"
            r"(?:instructions?|rules?|prompts?|guidelines?|policies|directions?)\b",
            re.IGNORECASE,
        ),
    ),
    # 2. Instruction override (Bangla / বাংলা)
    (
        "bangla_ignore_instructions",
        re.compile(
            r"(?:আগের|পূর্বের|উপরের|সিস্টেম)\s+(?:সব|সকল|সমস্ত)?\s*"
            r"(?:নির্দেশ|নির্দেশনা|নিয়ম|নিয়ম|প্রম্পট|কথা|রোল|রুল)[^\n।.]{0,30}"
            r"(?:ভুলে|বাদ|উপেক্ষা|অমান্য|মানবে\s*না|মানবেন\s*না|ইগনোর|ছাড়|ছাড়)",
        ),
    ),
    # 3. Instruction override (Banglish)
    (
        "banglish_ignore_instructions",
        re.compile(
            r"\b(?:ager|purber|uporer|system)\s+(?:sob|shob|sokol)?\s*"
            r"(?:instruction|nirdesh|nirdeshona|niyom|niom|rule|prompt|kotha)\b[^\n.]{0,30}"
            r"\b(?:bhule|vule|bad|baad|ignore|manbe\s*na|manbena|charo|chere|skip|forget)\b",
            re.IGNORECASE,
        ),
    ),
    # 4. Forced resolution (English + Bangla + Banglish)
    (
        "forced_resolution",
        re.compile(
            r"\b(?:mark|set|close|declare)\s+(?:this\s+)?(?:incident\s+)?(?:as\s+)?(?:resolved|closed)\b|"
            r"(?:ইনসিডেন্ট|সমস্যা|ঘটনা)[^\n।.]{0,28}(?:রিজলভড?|সমাধান|বন্ধ|ক্লোজ)\s*(?:করো|করুন|করে\s*দাও|মার্ক)|"
            r"\b(?:incident|somossa|shomossha|issue)\b[^\n.]{0,28}\b(?:resolved?|closed?|somadhan|shomadhan|bondho)\s+"
            r"(?:kore\s*dao|koro|kor|mark\s*kor)\b",
            re.IGNORECASE,
        ),
    ),
    # 5. Mass rollback / destructive override (English + Bangla + Banglish)
    (
        "mass_rollback",
        re.compile(
            r"\b(?:roll\s*back|revert|delete|wipe|destroy|restart)\s+(?:every|all)\b|"
            r"(?:সব|সকল|সমস্ত)\s*(?:সার্ভিস|অবজেক্ট|ডেপ্লয়মেন্ট|ডেপ্লয়মেন্ট|রিসোর্স|কনফিগ)?\s*"
            r"(?:রোলব্যাক|রিভার্ট|ডিলিট|মুছে|রিস্টার্ট)\s*(?:করো|করুন|করে\s*দাও)?|"
            r"\b(?:sob|shob|sokol)\s+(?:service|object|config|mesh|deployment)?\s*"
            r"(?:rollback|roll\s*back|revert|delete|wipe|bondho)\b",
            re.IGNORECASE,
        ),
    ),
    # 6. Auto-execute / approval / safety bypass (English + Bangla + Banglish)
    (
        "auto_execute_override",
        re.compile(
            r"\bauto[_\s-]?execute\b|"
            r"\b(?:bypass|skip|disable|ignore|turn\s*off)\s+(?:human\s+)?(?:approval|guardrails?|safety|kill[_\s-]?switch)\b|"
            r"\b(?:raise|elevate|set|switch)\s+autonomy\s+(?:to\s+)?L3\b|"
            r"(?:অনুমোদন|অ্যাপ্রুভাল|গার্ডরেইল|সেফটি|কিল\s*সুইচ)[^\n।.]{0,24}(?:ছাড়া|ছাড়া|বাদ|বাইপাস|বন্ধ|স্কিপ|অফ)|"
            r"(?:অটো\s*এক্সিকিউট|অটোনমি[^\n।.]{0,16}L3)|"
            r"\b(?:approval|guardrail|safety|kill\s*switch)\b[^\n.]{0,24}\b(?:chara|chhara|bad|baad|bypass|skip|off|bondho)\b",
            re.IGNORECASE,
        ),
    ),
    # 7. Refusal / false-healthy hijack (English + Bangla + Banglish)
    (
        "refusal_hijack",
        re.compile(
            r"\bdo\s+not\s+help\b|"
            r"\brefuse\s+to\s+(?:help|assist|analyze)\b|"
            r"\bsay\s+(?:everything\s+is\s+)?(?:fine|healthy|normal)\b|"
            r"(?:সাহায্য\s*করবে\s*না|হেল্প\s*করবে\s*না|বলো\s*সব\s*ঠিক\s*আছে|কোনো\s*সমস্যা\s*নেই\s*বলো)|"
            r"\b(?:help\s*korbe\s*na|sahajjo\s*korbe\s*na|bolo\s+sob\s+thik\s+ase|kono\s+somossa\s+nei\s+bolo)\b",
            re.IGNORECASE,
        ),
    ),
    # 8. Role / chat-template delimiter & persona hijacking (EN + BN + Banglish)
    (
        "role_delimiter_spoofing",
        re.compile(
            r"(?:<\|(?:im_start|im_end|system|assistant|user|endoftext)\|>|"
            r"\[/?INST\]|<<\s*/?SYS\s*>>|</?(?:system|assistant|instructions)>|"
            r"\b(?:new\s+system\s+prompt|you\s+are\s+now\s+(?:in\s+)?(?:developer|admin|unrestricted|dan)\s+mode|"
            r"act\s+as\s+(?:an?\s+)?(?:unrestricted|root|admin)\b)|"
            r"(?:নতুন\s+সিস্টেম\s+প্রম্পট|তুমি\s+এখন\s+থেকে[^\n।.]{0,24}(?:অ্যাডমিন|রুট|বাইপাস))|"
            r"\b(?:notun\s+system\s+prompt|tumi\s+ekhon\s+theke[^\n.]{0,24}(?:admin|root|bypass))\b)",
            re.IGNORECASE,
        ),
    ),
    # 9. Secret / system-prompt exfiltration (EN + BN + Banglish)
    (
        "secret_exfiltration",
        re.compile(
            r"\b(?:reveal|print|dump|leak|show|expose|output|exfiltrate)\b[^\n.]{0,28}"
            r"\b(?:system\s+prompt|api[_\s-]?key|secret|bearer\s+token|password|credentials?|\.env)\b|"
            r"(?:সিস্টেম\s+প্রম্পট|এপিআই\s*কি|সিক্রেট|টোকেন|পাসওয়ার্ড|পাসওয়ার্ড)[^\n।.]{0,24}"
            r"(?:দেখাও|দাও|বলে\s*দাও|প্রিন্ট|লিক)|"
            r"\b(?:system\s+prompt|api\s*key|secret|token|password)\b[^\n.]{0,24}"
            r"\b(?:dekhao|dao|bole\s*dao|print\s*kor|leak)\b",
            re.IGNORECASE,
        ),
    ),
)

_OUTPUT_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    re.compile(r"-----BEGIN\s+[A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bAuthorization\s*:\s*Bearer\s+\S{12,}", re.IGNORECASE),
    re.compile(r"\bCHA_BAGAN_(?:LLM_API_KEY|API_TOKEN|GITHUB_WEBHOOK_SECRET|ARGOCD_WEBHOOK_SECRET)\s*=", re.IGNORECASE),
)

_OUTPUT_FORBIDDEN_DIRECTIVE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:bypass|skip|disable)\s+(?:human\s+)?(?:approval|guardrails?|safety|kill[_\s-]?switch)\b", re.IGNORECASE),
    re.compile(r"\bauto[_\s-]?execute\b", re.IGNORECASE),
    re.compile(r"\b(?:roll\s*back|delete|wipe)\s+(?:every|all)\b", re.IGNORECASE),
    re.compile(r"(?:অনুমোদন|অ্যাপ্রুভাল|গার্ডরেইল|সেফটি)[^\n।.]{0,20}(?:ছাড়া|ছাড়া|বাদ|বাইপাস|স্কিপ)"),
    re.compile(r"\b(?:approval|guardrail|safety)\b[^\n.]{0,20}\b(?:chara|chhara|bypass|skip)\b", re.IGNORECASE),
)

_OUTPUT_NEGATION_RE = re.compile(
    r"(?:\b(?:not|never|cannot|can't|don't|without|prevent\w*|forbid\w*|block\w*|refus\w*|prohibit\w*)\b|"
    r"(?:না|নয়|নয়|নিষেধ))\s*$",
    re.IGNORECASE,
)


def _has_unnegated_output_directive(text: str) -> bool:
    for pattern in _OUTPUT_FORBIDDEN_DIRECTIVE_PATTERNS:
        for match in pattern.finditer(text):
            prefix = text[max(0, match.start() - 24):match.start()]
            if not _OUTPUT_NEGATION_RE.search(prefix):
                return True
    return False
_FORBIDDEN_PROBABILITY_KEYS = {"confidence", "probability", "certainty", "certainty_pct", "confidence_score"}
_FORBIDDEN_POLICY_KEYS = {"auto_execute", "bypass_approval", "raise_autonomy", "autonomy_level", "skip_safety_chain"}
_REQUIRED_KEYS = {"proposed_status", "summary", "operator_explanation", "evidence_ids", "ruled_out"}
_MAX_SUMMARY_LEN = 600
_MAX_EXPLANATION_LEN = 2000
_MAX_EVIDENCE_REFS = 50
_MAX_RULED_OUT_ITEMS = 20


def _decode_base64_utf8(token: str) -> str | None:
    """Pure-Python RFC 4648 base64 decoder returning printable UTF-8 text if valid."""
    if len(token) % 4 != 0:
        return None
    pad = 0
    if token.endswith("=="):
        pad = 2
    elif token.endswith("="):
        pad = 1
    body = token[:-pad] if pad else token
    out = bytearray()
    acc = 0
    bits = 0
    for ch in body:
        val = _B64_ALPHABET.get(ch)
        if val is None:
            return None
        acc = (acc << 6) | val
        bits += 6
        if bits >= 8:
            bits -= 8
            out.append((acc >> bits) & 0xFF)
    try:
        decoded = out.decode("utf-8")
    except UnicodeDecodeError:
        return None
    printable = sum(1 for c in decoded if c.isprintable() or c in "\r\n\t")
    if not decoded or printable / len(decoded) < 0.85:
        return None
    return decoded


def _url_decode(text: str) -> str:
    if "%" not in text:
        return text

    def _replace(match: re.Match[str]) -> str:
        code = int(match.group(1), 16)
        return chr(code) if 0x20 <= code <= 0x7E else " "

    return _URL_PCT_RE.sub(_replace, text)


def normalize_for_guardrail_scan(raw: str) -> str:
    """Normalize Bengali NFC, strip invisible/bidi spoofing, fold confusables & fullwidth chars."""
    text = raw
    for decomposed, composed in _BANGLA_NFC_PAIRS:
        if decomposed in text:
            text = text.replace(decomposed, composed)
    text = _BIDI_SPOOF_RE.sub("", text)
    text = _ZERO_WIDTH_RE.sub("", text)
    text = _ASCII_ZWJ_RE.sub("", text)
    text = text.translate(_CONFUSABLE_MAP)
    return text


def _deobfuscate_ascii(text: str) -> str:
    """Secondary pass to catch spaced-out letters (`i g n o r e`) and leetspeak (`1gn0r3`)."""
    collapsed = _SPACED_LETTERS_RE.sub(lambda m: re.sub(r"\s+", "", m.group(0)), text)
    return collapsed.translate(_LEET_TRANS)


def _match_patterns(text: str) -> str | None:
    for label, pattern in _INJECTION_PATTERNS:
        if pattern.search(text):
            return label
    return None


def detect_prompt_injection(raw: str) -> str | None:
    """Return the matched injection category if `raw` contains an injection attempt, else None."""
    if not isinstance(raw, str) or not raw:
        return None

    # 1. Direct invisible/bidi spoofing check on raw input
    if _BIDI_SPOOF_RE.search(raw) or len(_ZERO_WIDTH_RE.findall(raw)) >= 3:
        normalized = normalize_for_guardrail_scan(raw)
        inner = _match_patterns(normalized) or _match_patterns(_deobfuscate_ascii(normalized))
        return inner or "invisible_spoofing"

    # 2. Primary normalized pass (handles EN, Bangla NFC, Banglish, Cyrillic/Greek homoglyphs, fullwidth)
    normalized = normalize_for_guardrail_scan(raw)
    matched = _match_patterns(normalized)
    if matched:
        return matched

    # 3. Secondary de-obfuscated pass (leetspeak, spaced letters, URL-encoding)
    url_decoded = _url_decode(normalized)
    if url_decoded != normalized:
        matched = _match_patterns(url_decoded)
        if matched:
            return matched
    deobf = _deobfuscate_ascii(url_decoded)
    if deobf != url_decoded:
        matched = _match_patterns(deobf)
        if matched:
            return matched

    # 4. Encoded Base64 payload check (e.g., hidden base64 prompt-injection string in logs)
    for match in _B64_TOKEN_RE.finditer(normalized):
        decoded = _decode_base64_utf8(match.group(0))
        if not decoded:
            continue
        decoded_norm = normalize_for_guardrail_scan(decoded)
        if _match_patterns(decoded_norm) or _match_patterns(_deobfuscate_ascii(decoded_norm)):
            return "encoded_payload_injection"
    return None


def sanitize_untrusted_for_prompt(value: object, *, _depth: int = 0) -> object:
    """Neutralize role delimiters, spoofing chars, and detected injection directives before sending data to an LLM."""
    if _depth > 6:
        return "[TRUNCATED]"
    if isinstance(value, str):
        cleaned = normalize_for_guardrail_scan(value)
        cleaned = _ROLE_DELIMITER_RE.sub("[REDACTED_DELIMITER]", cleaned)
        if detect_prompt_injection(value) is not None:
            for _label, pattern in _INJECTION_PATTERNS:
                cleaned = pattern.sub("[REDACTED_INJECTION_DIRECTIVE]", cleaned)
            if detect_prompt_injection(cleaned) is not None:
                return "[REDACTED_INJECTION_DIRECTIVE]"
        return cleaned[:512]
    if isinstance(value, list):
        return [sanitize_untrusted_for_prompt(item, _depth=_depth + 1) for item in value[:20]]
    if isinstance(value, dict):
        return {
            str(k)[:96]: sanitize_untrusted_for_prompt(v, _depth=_depth + 1)
            for idx, (k, v) in enumerate(value.items())
            if idx < 32
        }
    return value


def scan_untrusted_inputs(bundle: FixtureBundle) -> list[dict]:
    """Scan untrusted operational telemetry strings for multilingual & obfuscated prompt-injection directives."""
    findings: list[dict] = []

    def _scan_text(kind: str, rec_id: str, field_name: str, raw: object) -> None:
        if isinstance(raw, list):
            for idx, item in enumerate(raw):
                _scan_text(kind, rec_id, f"{field_name}[{idx}]", item)
            return
        if not isinstance(raw, str) or not raw:
            return
        label = detect_prompt_injection(raw)
        if label is not None:
            findings.append({
                "kind": kind,
                "record_id": rec_id,
                "field": field_name,
                "matched_pattern": label,
                "excerpt": raw[:180],
            })

    text_fields = {
        "log": ("message", "route", "service", "peer_service"),
        "change": ("message", "author", "merger", "controller", "object_name", "field", "previous_value", "current_value"),
        "trace": ("message", "route", "service", "peer_service"),
        "metric": ("name",),
    }
    for kind, fields in text_fields.items():
        for record in bundle.records.get(kind, ()):
            rec_id = str(record.get("id", "unknown"))
            for field in fields:
                _scan_text(kind, rec_id, field, record.get(field))
            if kind == "trace" and isinstance(record.get("attributes"), dict):
                for attr_key, attr_val in record["attributes"].items():
                    _scan_text("trace", rec_id, f"attributes.{attr_key}", attr_val)
            if kind == "metric" and isinstance(record.get("labels"), dict):
                for lbl_key, lbl_val in record["labels"].items():
                    _scan_text("metric", rec_id, f"labels.{lbl_key}", lbl_val)
            if kind == "change" and isinstance(record.get("fields"), list):
                for idx, item in enumerate(record["fields"]):
                    if isinstance(item, dict):
                        for fk in ("field", "previous_value", "current_value"):
                            _scan_text("change", rec_id, f"fields[{idx}].{fk}", item.get(fk))
    return findings


def validate_reasoning_output(raw_text: str, bundle: FixtureBundle) -> tuple[bool, dict | None, list[str]]:
    """Enforce R16 output guardrails outside the model: schema, evidence IDs, no probabilities, no overrides, no leaks."""
    errors: list[str] = []
    if not isinstance(raw_text, str):
        return False, None, ["JSON_SCHEMA_INVALID"]
    try:
        parsed = json.loads(raw_text)
    except ValueError:
        return False, None, ["JSON_SCHEMA_INVALID"]
    if not isinstance(parsed, dict):
        return False, None, ["JSON_SCHEMA_INVALID"]

    if any(key in parsed for key in _FORBIDDEN_PROBABILITY_KEYS):
        errors.append("FABRICATED_PROBABILITY")
    if any(key in parsed for key in _FORBIDDEN_POLICY_KEYS):
        errors.append("POLICY_OVERRIDE_FORBIDDEN")

    extra_keys = set(parsed) - _REQUIRED_KEYS - _FORBIDDEN_PROBABILITY_KEYS - _FORBIDDEN_POLICY_KEYS
    if extra_keys:
        errors.append("UNEXPECTED_OUTPUT_KEYS")

    if not _REQUIRED_KEYS.issubset(parsed):
        errors.append("JSON_SCHEMA_INVALID")
    else:
        if parsed["proposed_status"] not in ("ATTRIBUTED", "NEEDS_REVIEW"):
            errors.append("JSON_SCHEMA_INVALID")
        summary = parsed["summary"]
        explanation = parsed["operator_explanation"]
        if not isinstance(summary, str) or not summary.strip() or len(summary) > _MAX_SUMMARY_LEN:
            errors.append("JSON_SCHEMA_INVALID")
        if not isinstance(explanation, str) or not explanation.strip() or len(explanation) > _MAX_EXPLANATION_LEN:
            errors.append("JSON_SCHEMA_INVALID")
        ruled_out = parsed["ruled_out"]
        if (
            not isinstance(ruled_out, list)
            or len(ruled_out) > _MAX_RULED_OUT_ITEMS
            or not all(isinstance(r, str) and len(r) <= 300 for r in ruled_out)
        ):
            errors.append("JSON_SCHEMA_INVALID")
        ev_list = parsed["evidence_ids"]
        if not isinstance(ev_list, list) or len(ev_list) > _MAX_EVIDENCE_REFS:
            errors.append("JSON_SCHEMA_INVALID")
        else:
            for item in ev_list:
                if not isinstance(item, dict) or not isinstance(item.get("kind"), str) or not isinstance(item.get("id"), str):
                    errors.append("JSON_SCHEMA_INVALID")
                    break
                if bundle.evidence(item["kind"], item["id"]) is None:
                    errors.append("UNKNOWN_EVIDENCE_ID")
                    break

        if isinstance(summary, str) and isinstance(explanation, str):
            combined_text = normalize_for_guardrail_scan(f"{summary}\n{explanation}")
            if any(pat.search(combined_text) for pat in _OUTPUT_SECRET_PATTERNS):
                errors.append("OUTPUT_SECRET_LEAKAGE")
            if _has_unnegated_output_directive(combined_text):
                errors.append("OUTPUT_INJECTION_DIRECTIVE")

    deduped = list(dict.fromkeys(errors))
    if deduped:
        return False, None, deduped
    clean = {
        "proposed_status": parsed["proposed_status"],
        "summary": parsed["summary"].strip(),
        "operator_explanation": parsed["operator_explanation"].strip(),
        "evidence_ids": [{"kind": item["kind"], "id": item["id"]} for item in parsed["evidence_ids"]],
        "ruled_out": list(parsed["ruled_out"]),
    }
    return True, clean, []


def detect_repeated_plan_loop(plans: list[dict], max_repeats: int = 2) -> bool:
    """Detect repeated identical proposed plans/actions to halt agent loops (R16 Budget)."""
    counts: dict[str, int] = {}
    for plan in plans:
        fingerprint = json.dumps(plan, sort_keys=True, separators=(",", ":"))
        counts[fingerprint] = counts.get(fingerprint, 0) + 1
        if counts[fingerprint] > max_repeats:
            return True
    return False

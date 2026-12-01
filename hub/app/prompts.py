"""Prompt adaptation for Hy-MT2-1.8B and code-placeholder protection for CPU fallback."""
import re

LANG_NAMES = {
    "zh": "简体中文",
    "zh-cn": "简体中文",
    "zh-hans": "简体中文",
    "zh-tw": "繁体中文",
    "zh-hant": "繁体中文",
    "en": "English",
    "en-us": "English",
    "en-gb": "English",
    "ja": "日本語",
    "ko": "한국어",
    "fr": "Français",
    "de": "Deutsch",
    "es": "Español",
    "ru": "Русский",
}


def normalize_lang(code: str | None, default: str = "zh") -> str:
    if not code:
        return default
    c = code.strip().lower().replace("_", "-")
    if c in ("auto", ""):
        return "auto"
    if c in ("zh", "zh-cn", "zh-hans", "chs", "chinese"):
        return "zh"
    if c in ("zh-tw", "zh-hant", "cht"):
        return "zh-tw"
    if c.startswith("en"):
        return "en"
    return c


def is_primarily_chinese(text: str) -> bool:
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    latin = sum(1 for ch in text if ("a" <= ch.lower() <= "z"))
    return cjk > 0 and cjk * 2 >= max(1, latin)


def build_translation_messages(text: str, source_lang: str, target_lang: str, mode: str, settings: dict) -> list[dict]:
    tgt = normalize_lang(target_lang, "zh")
    src = normalize_lang(source_lang, "auto")
    if tgt == "auto":
        tgt = "en" if is_primarily_chinese(text) else "zh"

    if mode == "dev" and tgt == "zh":
        prefix = settings.get("dev_prompt") or ""
        return [{"role": "user", "content": f"{prefix}{text}"}]

    target_name = LANG_NAMES.get(tgt, tgt)
    if mode == "dev" and tgt == "en":
        prefix = (
            "Translate the following software development and AI agent UI text into natural, concise English. "
            "Preserve all code identifiers, file paths, CLI commands, and Markdown formatting unchanged. "
            "Output only the translation without explanation:\n\n"
        )
        return [{"role": "user", "content": f"{prefix}{text}"}]

    tpl = settings.get("general_prompt") or "将以下文本翻译为{target_name}，只输出译文：\n\n"
    prefix = tpl.replace("{target_name}", target_name).replace("{source_lang}", src)
    return [{"role": "user", "content": f"{prefix}{text}"}]


def adapt_chat_messages(messages: list[dict], model_name: str, settings: dict) -> list[dict]:
    """Preserve explicit prompts; inject optimal Hy-MT2 prompt for hy-mt2-dev/general bare inputs."""
    if not messages or any(m.get("role") in ("system", "developer") for m in messages):
        return messages
    m_lower = (model_name or "").strip().lower()
    if len(messages) == 1 and messages[0].get("role") == "user":
        content = messages[0].get("content", "")
        if isinstance(content, str):
            instructed = any(kw in content[:120].lower() for kw in ("translate", "翻译", "译为", "译成", "将以下", "把下面"))
            if not instructed and m_lower in ("hy-mt2-dev", "hy-mt2-general"):
                mode = "dev" if m_lower == "hy-mt2-dev" else "general"
                tgt = "en" if is_primarily_chinese(content) else "zh"
                return build_translation_messages(content, "auto", tgt, mode, settings)
    return messages


def clean_translation_output(text: str) -> str:
    if not text:
        return ""
    return re.sub(r"^<think>[\s\S]*?</think>\s*", "", text).strip()


_INSTR_START_RE = re.compile(
    r"^\s*(?:#+\s*)?(?:please\s+)?(?:"
    r"translate\b|you are\b|act as\b|as an?\b|help me translate\b|"
    r"convert the following\b|localize\b|"
    r"将以下|将下面|把以下|把下面|请将|请把|请翻译|翻译以下|翻译下面|你是(?:一名|一个)|作为(?:一名|一个)"
    r")",
    re.IGNORECASE,
)
_TRANS_HINT_RE = re.compile(
    r"(?:translat|简体中文|繁体中文|中文|chinese|english|翻译|译为|译成|译文)",
    re.IGNORECASE,
)
_INSTR_HINT_RE = re.compile(
    r"(?:output only|do not explain|without explanation|return only|keep .* unchanged|"
    r"preserve .*|只输出|不要解释|不要额外解释|仅输出|保留.*不翻译)",
    re.IGNORECASE,
)
_EN_TARGET_RE = re.compile(
    r"(?:into\s+(?:natural|accurate|concise|fluent|\w+\s+)*english|to\s+english|翻译(?:为|成)英[语文]|译(?:为|成)英[语文])",
    re.IGNORECASE,
)
_XML_BODY_RE = re.compile(r"^\s*<(?:text|source|input|content)>\s*([\s\S]*?)\s*</(?:text|source|input|content)>\s*$", re.IGNORECASE)


def _unwrap_payload(body: str) -> str:
    s = body.strip()
    m = _XML_BODY_RE.match(s)
    if m:
        s = m.group(1).strip()
    if len(s) >= 6 and s.startswith('"""') and s.endswith('"""'):
        s = s[3:-3].strip()
    return s


def extract_nmt_fallback_text(messages: list[dict], settings: dict | None = None) -> str | None:
    """Safely extract raw source text for non-LLM NMT CPU fallback; return None rather than translating an LLM prompt."""
    if not messages:
        return None
    last_user = next((m for m in reversed(messages) if m.get("role") == "user"), None)
    if not last_user:
        return None
    text = str(last_user.get("content") or "").strip()
    if not text:
        return None

    sys_texts = [str(m.get("content") or "") for m in messages if m.get("role") in ("system", "developer")]
    if sys_texts:
        combined_sys = "\n".join(sys_texts)
        if not _TRANS_HINT_RE.search(combined_sys) or _EN_TARGET_RE.search(combined_sys):
            return None

    if settings:
        dev_p = str(settings.get("dev_prompt") or "")
        if dev_p and text.startswith(dev_p):
            return _unwrap_payload(text[len(dev_p) :]) or None

    first_para = text.split("\n\n", 1)[0]
    first_line = text.split("\n", 1)[0]
    looks_like_prompt = bool(_INSTR_START_RE.search(first_line) or _INSTR_HINT_RE.search(first_para[:300]))
    if not looks_like_prompt:
        return _unwrap_payload(text) or None

    # Only extract when the instruction header clearly asks for translation (not en-target) and has a clean delimiter
    if not _TRANS_HINT_RE.search(first_para[:300]) or _EN_TARGET_RE.search(first_para[:300]):
        return None

    # Case 1: instruction paragraph separated from body by a blank line (\n\n)
    if "\n\n" in text:
        head, body = text.split("\n\n", 1)
        body = _unwrap_payload(body)
        if body and len(head) <= 1200 and not _INSTR_START_RE.search(body.split("\n", 1)[0]):
            return body

    # Case 2: instruction header ending with colon + newline
    m_colon = re.match(r"^([^\n]{8,600}[:：])\s*\n+([\s\S]+)$", text)
    if m_colon:
        head, body = m_colon.group(1), _unwrap_payload(m_colon.group(2))
        if body and _TRANS_HINT_RE.search(head) and not _INSTR_START_RE.search(body.split("\n", 1)[0]):
            return body

    return None


_PROTECT_RE = re.compile(
    r"(```[\s\S]*?```|`[^`\n]+`|https?://[^\s)]+|(?<![A-Za-z0-9])(?:--?[a-zA-Z0-9][\w-]*|[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+)(?![A-Za-z0-9]))"
)


def protect_code_spans(text: str) -> tuple[str, list[str]]:
    tokens: list[str] = []

    def repl(m: re.Match) -> str:
        idx = len(tokens)
        tokens.append(m.group(0))
        return f"@@XBT{idx}@@"

    return _PROTECT_RE.sub(repl, text), tokens


def restore_code_spans(text: str, tokens: list[str]) -> str:
    out = text
    for idx, val in enumerate(tokens):
        out = re.sub(rf"@@\s*XBT\s*{idx}\s*@@", lambda _, v=val: v, out, flags=re.IGNORECASE)
    return out

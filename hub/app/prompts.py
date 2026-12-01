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

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

BRAND_WORDS = (
    "GPT",
    "ChatGPT",
    "Gemini",
    "Claude",
    "OpenAI",
    "Anthropic",
    "Grok",
    "xAI",
    "Llama",
    "Mistral",
    "Qwen",
    "DeepSeek",
    "OpenCode",
)


def _headline_and_first_paragraph(text: str) -> tuple[str, str]:
    lines = text.splitlines()
    h1_index = next(i for i, line in enumerate(lines) if line.startswith("# "))
    paragraph: list[str] = []
    for line in lines[h1_index + 1 :]:
        if not line.strip():
            if paragraph:
                break
            continue
        paragraph.append(line)
    return lines[h1_index], " ".join(paragraph)


def test_readme_headline_has_no_brand() -> None:
    headline, paragraph = _headline_and_first_paragraph(
        (ROOT / "README.md").read_text(encoding="utf-8")
    )
    assert paragraph, "README needs a first paragraph under the H1"
    for word in BRAND_WORDS:
        pattern = re.compile(rf"\b{re.escape(word)}\b", re.IGNORECASE)
        assert not pattern.search(headline), word
        assert not pattern.search(paragraph), word

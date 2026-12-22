"""AI-authorship marks in a pull request's description and commit messages."""

from __future__ import annotations

import re
from collections.abc import Iterator

from tryout.mine import markdown
from tryout.mine.github import PRRecord

_AGENTS = "claude|copilot|cursor|codex|devin|grok|opencode|gemini|chatgpt|openai|anthropic"
_VENDOR = r"(?:(?:github|openai|anthropic|google|microsoft)(?:['\u2019]s)?\s+)"
# A co-author trailer, and an agent named on it as a whole word.
_TRAILER_KEY = re.compile("co-authored-by:", re.IGNORECASE)
_AGENT = re.compile(rf"(?<![A-Za-z])(?:{_AGENTS}|cursoragent)(?![A-Za-z])", re.IGNORECASE)
# A person who shares a name with a tool: "Claude Martin <claude.martin@example.org>".
_PERSON = re.compile(
    r"\s*(?:claude|devin)\s+(?!(?:code|opus|sonnet|haiku|fable|ai|agent|assistant|bot|max|instant)\b)"
    r"(?-i:[A-Z])[\w'\u2019-]+\s*<(?P<local>[^<>@]*)@(?P<domain>[^<>@]*)>",
    re.IGNORECASE,
)
_VENDOR_DOMAINS = (
    "anthropic.com",
    "cognition.ai",
    "cognition-labs.com",
    "devin.ai",
    "claude.ai",
    "claude.com",
)
# An agent credited as the generator: the whole word, and Cursor only with its capital.
_GENERATED = re.compile(
    rf"generated (?:with|by) [\[*_`]*{_VENDOR}?((?-i:Cursor)|(?!cursor)(?:{_AGENTS}))"
    r"(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_ROBOT = re.compile(r"🤖\s*generated", re.IGNORECASE)

# The tools a statement can name. Atomic, so a follow word cannot be dodged by matching less.
_TOOL = (
    r"(?>claude(?:\s+(?:code|opus|sonnet|haiku)(?:\s*\d+(?:\.\d+)?)?)?"
    r"|(?:opus|sonnet|haiku)\s*\d+(?:\.\d+)?|chatgpt|gpt(?:-?\d+(?:\.\d+)?[a-z]?)?"
    r"|copilot(?:\s+chat)?|codex|gemini|opencode|grok|devin(?!['\u2019]s)|(?-i:Cursor)"
    r"|ai(?:\s+(?:tools?|assistants?|agents?))?|(?:large\s+)?language\s+models?|llms?)"
)
_TOOL_WORD = re.compile(rf"\b{_TOOL}\b", re.IGNORECASE)
_TOOL_NAME = re.compile(rf"{_VENDOR}?{_TOOL}", re.IGNORECASE)
_LEAD = rf"(?:(?:a|an|the|some|both|local|generative|small|new)\s+){{0,3}}{_VENDOR}?"
# Not a tool that did the work: an API, a plugin, and so on. An extension used to write is one.
_NOT_A_PRODUCT = (
    r"(?![\s-]+(?:api|sdk|client|integration|plugin|provider|support|position|movement|partition"
    r"|extension(?!\s+to\s+(?:write|draft|generate|create|implement|fix|debug|review)\b))s?\b)"
)
_ITEM = rf"{_LEAD}{_TOOL}\b{_NOT_A_PRODUCT}"
# The list is bounded: a pattern that may start at any tool must not read a long chain from each.
_TOOLS = rf"(?P<tools>{_ITEM}(?:(?:\s*,\s*|\s+(?:and|or)\s+|\s*[&+/]\s*){_ITEM}){{0,5}})"

# Only these words may stand between "I" or "we" and the verb. A noun or pronoun there means
# someone else did it ("I saw someone using X"), and a negation is not among them.
_FILLER = (
    r"used\s+to|ended\s+up|ha(?:ve|s|d)\s+to"
    r"|to|able|chose|decided|managed|needed|successfully"
    r"|am|are|was|were|be|been|being|have|has|had|do|does|did"
    r"|will|would|can|could|may|might|must|should"
    r"|started|began|tried|kept|continued"
    r"|actually|additionally|afterwards|again|all|also|always|basically|both|briefly|currently"
    r"|definitely|even|extensively|first|frequently|further|heavily|however|indeed|initially"
    r"|instead|just|largely|later|lightly|mainly|mostly|now|occasionally|often|once|only"
    r"|originally|partially|partly|personally|previously|primarily|rarely|really|recently"
    r"|simply|sometimes|somewhat|sparingly|specifically|still|subsequently|then|too|twice|usually"
)
_SUBJECT = rf"\b(?:I|we)(?:['\u2019](?:ve|m|re|d))?\b(?:\s+(?:{_FILLER})){{0,3}}?"
_HELP = r"with\s+(?:(?:the|some)\s+)?(?:help|assistance)\s+(?:of|from)"
_HOW = r"(?:(?:mostly|partly|partially|largely|entirely|primarily|also|initially)\s+){0,2}"
_MADE = (
    r"(?:written|drafted|created|generated|coded|implemented|developed|authored|refactored|made)"
)
# The start of a sentence; a new line counts only with a capital, as wrapped prose has none.
_START = r"(?:\A|[.!?:;]\s+|\n(?=(?-i:[A-Z])))\W{0,8}?"
_TASK = (
    r"(?:write|draft|generate|create|implement|fix|debug|review|refactor|find|help|add"
    r"|investigate|analy[sz]e|produce|reproduce)"
)
# What an admission has to be about, so that a product's own output is not one.
_WORK = (
    r"(?:code|tests?|docs?|documentation|changes?|fix|patch|pr|pull\s+request)\b"
    r"(?![\s-]+(?:blocks?|snippets?|samples?|points?|fences?|spans?)\b)"
)
_DETERMINER = r"(?:the|this|these|those|its|my|our|some|all|most)\s+"
_DESCRIBED = r"(?:(?:of|the|a|an|new|unit|regression|initial|actual|whole)\s+){0,3}"
_THE_WORK = rf"(?:{_DETERMINER})?{_DESCRIBED}{_WORK}"
# What may follow the tools on a disclosure line; "were not used" and a placeholder may not.
_ENDS = (
    r"(?=[*_]{0,2}[ \t]*(?:\Z|\n|[.;:,(\u2013\u2014]|-\s"
    r"|(?:for|to|with|was\s+used|used|helped|assisted)\b))"
)

# A template line still offering choices, looked for a little way along the line only.
_UNFILLED = (
    r"(?![^\n]{0,80}?(?:\bor\s+none\b|,\s*(?:other|none)\b|\betc\b|\bdelete\b"
    r"|\bif\s+(?:not\s+used|applicable|none)\b))"
)

_STATEMENTS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        # "I used X", "we're using X", "I asked X".
        rf"{_SUBJECT}\s+(?P<verb>used|use|using|leveraged|relied\s+on|asked)\s+{_TOOLS}",
        # "I wrote this using X".
        rf"{_SUBJECT}\s+(?:wrote|written|drafted|made|created|implemented|developed|built|coded"
        r"|fixed|generated|refactored|prepared|debugged)"
        r"(?:\s+(?:this|it|these|them|all|the|a|my|of|most|some|part|pr|patch|change|changes"
        r"|code|tests?|docs?|documentation|description|commit|fix)){0,4}"
        rf"\s+(?:with|using|{_HELP})\s+{_TOOLS}",
        # "Used X to write the tests", with no subject.
        rf"{_START}(?:(?:also|then)\s+)?(?:used|using)\s+{_TOOLS}(?:\s+extension)?"
        rf"\s+(?:to\s+(?:help\s+(?:me\s+)?)?{_TASK}\b"
        r"|for\s+(?:this|(?:the\s+)?(?:tests?|code|docs?|fix|pr|change|description))\b)",
        # "Written with X", "This PR was drafted using X".
        rf"{_START}(?:(?:this|the)\s+(?:(?:pr|patch|change|commit|code|tests?|docs?"
        rf"|description)\s+)?(?:(?:was|were|is|has\s+been)\s+)?)?{_HOW}{_MADE}\s+"
        rf"(?:with|using|by|{_HELP})\s+{_TOOLS}(?!\s+(?-i:[A-Z][a-z]))",
        # "X was used to write the tests".
        rf"{_START}(?:yes,\s+)?{_TOOLS}\s+(?:was|were|has\s+been|have\s+been)\s+{_HOW}used\s+"
        rf"(?:to\s+(?:help\s+(?:me\s+)?)?{_TASK}|for)\s+{_THE_WORK}",
        # "X wrote the tests".
        rf"{_START}{_TOOLS}\s+(?:also\s+)?(?P<alone>wrote)\s+{_THE_WORK}",
        # "X generated the patch"; without "the", "AI generated tests" describes tests.
        rf"{_START}{_TOOLS}\s+(?:also\s+)?"
        r"(?P<alone>drafted|implemented|created|generated|refactored|fixed|developed|authored|coded"
        rf"|made|prepared|updated|added)\s+{_DETERMINER}{_DESCRIBED}{_WORK}",
        # "AI disclosure: X".
        r"\bAI\s+(?:disclosure|assistance)[*_]{0,3}[ \t]*:"
        rf"{_UNFILLED}[ \t*_]{{0,8}}"
        rf"(?:yes\b[,.:]?[ \t]+)?(?:used[ \t]+)?(?>{_TOOLS}){_ENDS}",
        # "with help from X".
        rf"\b{_HELP}\s+{_TOOLS}",
        # "X helped me write this".
        rf"\b{_TOOLS}\s+(?:also\s+)?(?:helped|assisted)\s+(?:(?:me|us)\b|(?:to\s+)?{_TASK}\b)",
    )
)
# A statement led by one of these is a condition or a denial.
_LED_BY = re.compile(r"\b(?:if|when|whenever|unless|whether|no|not|without)\s+\Z", re.IGNORECASE)


# A ticked box is a statement like any other; an unticked one, with its wrapped lines, is not.
_TICKED = re.compile(r"^([ \t>*+-]{0,8})\[[xX]\][ \t]*", re.MULTILINE)
_UNTICKED_ITEM = re.compile(
    r"^[ \t>]*(?:[-*+]|\d{1,9}[.)])[ \t]+\[[ \t]*\](?!\S).*(?:\n(?:> )*[ \t]+.*)*", re.MULTILINE
)


_BLANK_LINE = re.compile(r"\n[ \t]*\n")


def is_tool_name(text: str) -> bool:
    return _TOOL_NAME.fullmatch(text) is not None


def _tool_name(written: str) -> str:
    """``Claude Code`` and ``Opus 4.6`` as ``claude``, ``GPT-5`` as ``gpt``, and so on."""
    words = written.lower().split()
    if words[-1].startswith(("llm", "model")):
        return "llm"
    if words[0].startswith(("opus", "sonnet", "haiku")):
        return "claude"
    return "gpt" if words[0].startswith("gpt") else words[0]


def _trailer_names(text: str) -> list[str]:
    """For each co-author trailer in ``text``, the first agent named on it."""
    names: list[str] = []
    for line in text.split("\n"):
        keys = list(_TRAILER_KEY.finditer(line))
        ends = [key.start() for key in keys[1:]] + [len(line)]
        for key, end in zip(keys, ends, strict=False):
            trailer = line[key.end() : end]
            person = _PERSON.match(trailer)
            if person and not (
                person["domain"].lower() in _VENDOR_DOMAINS
                or "noreply" in person["local"].lower()
                or "[bot]" in trailer
            ):
                continue
            if agent := _AGENT.search(trailer):
                names.append(agent[0].lower().removesuffix("agent"))
    return names


def _statements(prose: str) -> Iterator[str]:
    """The tools named by each admission in ``prose``."""
    prose = _TICKED.sub(r"\1", prose)
    # Brackets left by a reference link with no definition: "[Claude Code][1]".
    prose = _REFERENCE.sub(r"\1", prose)
    for pattern in _STATEMENTS:
        for match in pattern.finditer(prose):
            if _LED_BY.search(prose, max(match.start() - 12, 0), match.start()):
                continue
            said = match.groupdict()
            # Devin is also a person: "asked Devin" and "Devin wrote" may mean one.
            person = (said.get("verb") or "").lower() == "asked" or said.get("alone") is not None
            for tool in _TOOL_WORD.findall(match["tools"]):
                name = _tool_name(tool)
                if not (person and name == "devin"):
                    yield name


_REFERENCE = re.compile(r"\[([^\[\]]*)\](?:\[[^\[\]]*\])?")


def _line_names(line: str) -> list[str]:
    """The tools credited by trailers and "Generated with" marks on one line."""
    names = _trailer_names(line) + [m[1].lower() for m in _GENERATED.finditer(line)]
    if not names and _ROBOT.search(line):
        names = ["generated"]
    return names


def _passages(pr: PRRecord) -> Iterator[markdown.Passage]:
    """The description as Markdown; each commit message so too, then as the plain text it is."""
    yield from markdown.read(pr.body, is_tool_name)
    for message in pr.commit_messages:
        yield from markdown.read(message, is_tool_name)
        plain = _UNTICKED_ITEM.sub("", message.replace("\r\n", "\n"))
        for paragraph in _BLANK_LINE.split(plain):
            yield markdown.Passage(paragraph, paragraph)


def ai_markers(pr: PRRecord) -> list[str]:
    """The AI tools the pull request credits, lower case, each once.

    They are listed message by message (description first), passage by passage. A
    ``🤖 Generated`` mark that names no known agent is reported as ``generated``.
    """
    found: dict[str, None] = {}
    for passage in _passages(pr):
        for line in passage.shown.split("\n"):
            found.update(dict.fromkeys(_line_names(line)))
        if passage.prose is not None:
            found.update(dict.fromkeys(_statements(passage.prose)))
    return list(found)

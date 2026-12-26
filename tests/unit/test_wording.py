"""One word for one thing, on every page (DESIGN_RULES.md, "Words"). This reads what a student can see: the text and labels of the
templates, the strings of the scripts and the messages of the server. Comments, prompts for the language model and logs don't count."""
import ast
import os
import re

import pytest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
APOSTROPHE = r"[A-Za-z]'(t|s|re|ve|ll|d|m)\b"
RULES = {
    "Syllabix AI is the chat and what uses the language model, Syllabix everything else": r"Syllabix Intelligence|\bTerra\b|[Aa]ctive Lisp",
    "log in, log out": r"\b[Ss]ign(ed|ing)?[ -](in|out)\b",
    "buttons are written like sentences": r"Rebalance Week|Rescue My Week|Start Focus|Mark Done",
    "time zone": r"\b[Tt]imezones?\b",
    "done, not done": r"[Mm]ark(ed)?( as)? (in)?complete",
    "course": r"\b[Ss]ubjects?\b",
    "badges": r"\b[Aa]chievements?\b",
    "American spelling": r"(?i)\b(colou?rs? of|favourite|organis|behaviour|catalogue|cancell(ed|ing)|prioriti[s]|recognis|minimis|summaris|personalis|centre|grey|honour|"
                         r"judgement|programme|apologis|synchronis|optimis(e|ing)|analyse|learnt|whilst)",
    "typographic apostrophes": APOSTROPHE,
}
ALLOWED = [
    r"Sign-In and Security",                                                     # a menu at Apple
    r"'(sessions logout sign out devices browsers|logout log out sign out|subject class category|achievements reset trophies)'",      # words for the search in Settings
    r"outlook\.timezone|^, timezone$",                                           # for Microsoft, and for the language model
    r"[Ss]ubject to (Section|these Terms)|understandings on the subject",        # lawyers' English
]


def template_texts(source):
    source = re.sub(r"\{#.*?#\}|<!--.*?-->|<(script|style|svg)\b.*?</\1>", " ", source, flags=re.S)
    for tag in re.findall(r"\{[{%](.*?)[%}]\}", source, re.S):
        for one, two in re.findall(r"'((?:[^'\\]|\\.)*)'|\"((?:[^\"\\]|\\.)*)\"", tag):
            if " " in (one or two):
                yield f"'{one or two}'"
    source = re.sub(r"\{[{%].*?[%}]\}", " ", source, flags=re.S)
    yield from re.findall(r'(?:aria-label|title|placeholder|alt|data-title|data-body)\s*=\s*"([^"]*)"', source)
    yield from (" ".join(text.split()) for text in re.findall(r">([^<>]+)<", source))


def script_texts(source):
    for comment, text in re.findall(r"""(//[^\n]*|/\*.*?\*/)|("(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|`(?:[^`\\]|\\.)*`)""", source, re.S):
        if not comment and re.search(r"[A-Za-z]{2}.* |^.[A-Z][a-z]+.$", text):
            yield re.sub(r"\$\{[^}]*\}|<[^>]*>|^[^<>]*[\"']>", " ", text[1:-1])


PROMPT = re.compile(r"You (turn|extract|compile) a student|^HOW TO PLAN|LIVE (STUDENT )?CONTEXT|^OUTPUT \(strict|^Data note|the student's|[Ss]tudent's courses|"
                    r"^Write down what the speaker|^The student has|course / subject|timezone [{:]|COACHING TONE|STARTTLS|database doesn't")


def server_texts(source):
    tree, skip = ast.parse(source), set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef)) and node.body and isinstance(node.body[0], ast.Expr):
            skip.add(id(getattr(node.body[0], "value", None)))
        if isinstance(node, ast.Call) and re.search(r"log(ger)?\b|execute$|_run$|re\.|click\.|raise|each$|RuntimeError|ValueError", ast.unparse(node.func)):
            skip.update(id(child) for child in ast.walk(node) if isinstance(child, ast.Constant))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip and " " in node.value.strip():
            if re.search(r"[A-Za-z]{3}", node.value) and not re.search(r"\b(SELECT|INSERT|UPDATE|DELETE|FROM|WHERE|CREATE|ALTER|AND|VALUES|JOIN)\b|^\w+(, ?\w+)+$|\w\.\w+, ", node.value) and not PROMPT.search(node.value):
                yield " ".join(node.value.split())


def everything():
    for folder, ending, texts in (("templates", ".html", template_texts), ("static", ".js", script_texts), ("backend", ".py", server_texts)):
        for where, dirs, names in os.walk(os.path.join(ROOT, folder)):
            dirs[:] = [d for d in dirs if d not in ("vendor", "__pycache__", "lisp_engine")]
            for name in sorted(names):
                if name.endswith(ending):
                    with open(os.path.join(where, name), encoding="utf-8") as fh:
                        for text in texts(fh.read()):
                            yield name, text.replace("\\u2019", "’").replace("&#39;", "'")


@pytest.fixture(scope="module")
def seen():
    return list(everything())


def test_all_of_them_are_read(seen):
    texts = " | ".join(text for _name, text in seen)
    assert len(seen) > 2500
    for text in ("Rebalance week", "Couldn’t add “", "Password updated. Other devices were logged out.", "Your unique name in Syllabix. It can’t be changed."):
        assert text in texts, text


@pytest.mark.parametrize("rule", RULES)
def test_one_word_for_one_thing(seen, rule):
    found = []
    for name, text in seen:
        rest = re.sub("|".join(ALLOWED), " ", text)
        if re.search(RULES[rule], rest):
            found.append(f"{name}: {text[:160]}")
    assert not found, f"{rule}:\n" + "\n".join(found)

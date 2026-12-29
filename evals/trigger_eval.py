"""Offline lexical proxy for the search trigger, independent of any model or runtime."""

from collections import Counter
from pathlib import Path
import re

SKILL = Path(__file__).resolve().parents[1] / "SKILL.md"

# Labels are used only after classification. Include internal single-step negatives
# and multi-step personal tasks so counting verbs or tool names alone won't suffice.
PROMPTS = (
    ("Check our team calendar, then book a free conference room.", True),
    ("What does PTO mean?", False),
    ("File a bug in our issue tracker and link it to the release.", True),
    ("Sort my local photos by month and rename each folder.", False),
    ("Find a duplicate receipt in the company portal before submitting my claim.", True),
    ("Look up the title of one ticket in our tracker.", False),
    ("Use the staff directory to identify the owner, then request workspace access.", True),
    ("Explain how a calendar invitation works.", False),
    ("Reconcile inventory against receipts in our warehouse and record the discrepancy.", True),
    ("Check my personal calendar and book a table for dinner.", False),
    ("Update the internal rota after checking who can cover the shift.", True),
    ("Say hello in Italian.", False),
    ("Compare our shipping records with the courier portal and update the order.", True),
    ("What is the difference between an incident and a defect?", False),
    ("Run the usual month-end reconciliation across Finance and Purchasing.", True),
    ("Check the syntax of this local script and summarize the result.", False),
)

# Shared concept vocabulary for BOTH the frontmatter clauses and the unlabeled prompt.
# Routing requires evidence for at least two concepts. Skip on ties.
CONCEPTS = {
    "internal": r"\b(internal|our|company|team|staff|workplace)\b",
    "sequence": r"\b(sequence|then|before|after|and|across|multi-step)\b",
    "tool": r"\b(tool|tools|calendar|portal|directory|tracker|inventory|rota|workspace)\b",
    "general": r"\b(general|questions?|explain|what|why|how|define)\b",
    "lookup": r"\b(lookup|look up|trivial|single|one)\b",
    "outside": r"\b(outside|personal|local|private|casual)\b",
}


def concepts(text: str) -> set[str]:
    return {name for name, pattern in CONCEPTS.items() if re.search(pattern, text, re.I)}


def directives(path: Path) -> tuple[set[str], set[str]]:
    """Read the repository's folded description without a YAML dependency."""
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines or lines[0] != "---" or "---" not in lines[1:]:
        raise ValueError("Missing SKILL.md frontmatter")
    header = "\n".join(lines[1:lines.index("---", 1)])
    match = re.search(r"^description: *>-?\n((?:[ \t]+[^\n]+(?:\n|$))+)", header, re.M)
    if not match:
        raise ValueError("Expected a folded description in SKILL.md")
    description = " ".join(match[1].split())
    clauses = re.fullmatch(r"INVOKE WHEN (.+?) SKIP WHEN (.+)", description)
    if not clauses:
        raise ValueError("Missing INVOKE WHEN or SKIP WHEN clause")
    invoke, skip = concepts(clauses[1]), concepts(clauses[2])
    # Shared concepts cannot distinguish the two directives.
    return invoke - skip, skip - invoke


def evaluate(path: Path = SKILL) -> list[tuple[str, bool, bool]]:
    invoke, skip = directives(path)
    rows = []
    for prompt, expected in PROMPTS:
        words = concepts(prompt)
        yes, no = len(words & invoke), len(words & skip)
        rows.append((prompt, expected, yes >= 2 and yes > no))
    return rows


def percent(n: int, d: int) -> str:
    return f"{n / d:.1%}" if d else "n/a"


def summary(rows: list[tuple[str, bool, bool]]) -> str:
    counts = Counter((expected, predicted) for _, expected, predicted in rows)
    tp, fp = counts[True, True], counts[False, True]
    fn, tn = counts[True, False], counts[False, False]
    return (
        "| Trigger proxy | TP | FP | FN | TN | Precision | Recall | Accuracy |\n"
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |\n"
        f"| {len(rows)} prompts | {tp} | {fp} | {fn} | {tn} | {percent(tp, tp+fp)} "
        f"| {percent(tp, tp+fn)} | {percent(tp+tn, len(rows))} |"
    )


if __name__ == "__main__":
    results = evaluate()
    print(summary(results))
    print("\n| Prompt | Expected | Predicted |\n| --- | --- | --- |")
    for text, expected, predicted in results:
        print(f"| {text} | {'search' if expected else 'skip'} | {'search' if predicted else 'skip'} |")

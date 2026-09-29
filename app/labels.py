"""Item / smell labels: treat casing as the same name."""

from collections import Counter
from typing import Dict, Iterable, List


def canonical_item(value: str) -> str:
    return (value or "").strip().casefold()


def pick_display_name(spellings: Dict[str, int]) -> str:
    """Choose one spelling to show: most samples, then mixed/title case."""
    if not spellings:
        return ""

    def score(name: str) -> tuple:
        samples = spellings.get(name, 0)
        mixed = 1 if name and name != name.lower() and name != name.upper() else 0
        titled = 1 if name[:1].isupper() else 0
        return (samples, mixed, titled, name)

    return max(spellings, key=score)


def unify_item_labels(values: Iterable) -> List[str]:
    cleaned = [(str(value).strip() if value is not None else "") for value in values]
    groups: Dict[str, Counter] = {}
    for text in cleaned:
        if not text:
            continue
        groups.setdefault(canonical_item(text), Counter())[text] += 1
    chosen = {key: pick_display_name(dict(counter)) for key, counter in groups.items()}
    out = []
    for text in cleaned:
        if not text:
            out.append(text)
        else:
            out.append(chosen[canonical_item(text)])
    return out


def unify_ranking(ranking: List[dict], predicted: str) -> tuple:
    """Merge probability rows that only differ by letter case."""
    grouped: Dict[str, dict] = {}
    for row in ranking or []:
        name = str(row.get("item") or "").strip()
        key = canonical_item(name)
        if not key:
            continue
        bucket = grouped.setdefault(key, {"spellings": Counter(), "confidence": 0.0})
        conf = float(row.get("confidence") or 0)
        bucket["spellings"][name] += max(int(round(conf * 10)), 1)
        bucket["confidence"] += conf
    merged = []
    for key, bucket in grouped.items():
        merged.append(
            {
                "item": pick_display_name(dict(bucket["spellings"])) or key,
                "confidence": round(bucket["confidence"], 1),
            }
        )
    merged.sort(key=lambda row: row["confidence"], reverse=True)
    pred_key = canonical_item(predicted)
    match = next((row for row in merged if canonical_item(row["item"]) == pred_key), None)
    if match is None and merged:
        match = merged[0]
    if match is None:
        return (predicted or "").strip(), 0.0, []
    return match["item"], match["confidence"], merged

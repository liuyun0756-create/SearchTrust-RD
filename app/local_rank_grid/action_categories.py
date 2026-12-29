"""Count businesses, not positions. This is independent of rival eligibility and ranking."""

from __future__ import annotations

from collections import Counter, defaultdict
import re

from app.local_rank_grid.action_models import ActionFact, GridAction, Omission
from app.local_rank_grid.comparison_models import BusinessComparison
from app.local_rank_grid.models import GridBusinessResult, GridListing
from app.local_rank_grid.provenance import Source


PLUMBING = ("Plumber", "Drainage service", "Septic system service")
HEATING = ("Heating contractor", "Furnace repair service", "HVAC contractor")
COOLING = ("Air conditioning contractor", "Air conditioning repair service", "HVAC contractor")


def allowed_categories(query: str) -> tuple[str, ...]:
    # A business-line label alone cannot turn an unrelated query into an HVAC term.
    text = re.sub(r"[\W_]+", " ", query.casefold())
    heating = re.search(r"\b(?:furnaces?|heating|heat pumps?|boilers?)\b", text)
    cooling = re.search(r"\b(?:ac|air conditioning|cooling)\b", text)
    if heating and cooling:
        return HEATING + COOLING[:2]
    if heating:
        return HEATING
    if cooling:
        return COOLING
    if re.search(r"\bhvac\b", text):
        return HEATING + COOLING[:2]
    if re.search(r"\b(?:plumbers?|plumbing|drainage|drains?|septic|water heaters?|repiping|sewers?|"
                 r"leak detection|toilets?|garbage disposal|sump pumps?|pipes?)\b", text):
        return PLUMBING
    return ()


def _ahead(line):
    for point in line.points:
        if not point.qualified or point.local_rank == 1:
            continue
        local = [r for r in sorted(point.listings, key=lambda r: r.rank) if r.locality != "remote"]
        yield from (local if point.local_rank is None else local[:point.local_rank - 1])


def _identities(rows: list[GridListing]):
    """An observed unique ID bridge can join a place-only row to a numeric ID.

    A shared ambiguous alias is not a license to join different branches.
    """
    owners = defaultdict(set)
    for row in rows:
        if row.cid and not row.conflicting_ids:
            for token in row.tokens():
                owners[token].add(row.cid)
    for row in rows:
        if row.conflicting_ids:
            continue
        tokens = row.tokens()
        known = {value for token in tokens if len(owners[token]) == 1 for value in owners[token]}
        if row.cid:
            yield row.cid, row
        elif len(known) == 1:
            yield next(iter(known)), row
        elif tokens and not any(owners[t] for t in tokens):
            yield tokens[0], row


def support(line: GridBusinessResult) -> tuple[int, Counter]:
    groups = defaultdict(set)
    for key, row in _identities(list(_ahead(line))):
        groups[key].update(text.casefold() for text in row.categories)
    return len(groups), Counter(word for group in groups.values() for word in group)


def _overlap(query, category):
    def words(text):
        return {word.removesuffix("s") for word in re.findall(r"[a-z]+", text.casefold())
                if word not in {"a", "an", "and", "for", "of", "in", "near", "me", "the", "service", "services"}}
    return bool(words(query) & words(category))


def category_actions(line: GridBusinessResult, comparison: BusinessComparison, customer, name: str, source: Source):
    line_id = line.business_line_id
    scope = dict(business_lines=[line_id], kind="google_category")
    allowed = allowed_categories(line.query)
    if not allowed:
        return [Omission(**scope, reason="not_applicable")]
    if not customer or not customer.value or not line.qualified_points:
        return [Omission(**scope, reason="not_checked")]
    current = {v.casefold() for v in customer.value}
    missing = [label for label in allowed if label.casefold() not in current]
    total, counts = support(line)
    if not missing or not total:
        return [Omission(**scope, reason="no_gap" if not missing or not any(_ahead(line)) else "not_checked")]
    main = comparison.main_rival
    ranked = sorted(missing, key=lambda c: (not _overlap(line.query, c), -counts[c.casefold()], c))
    actions, facts = [], []
    for label in ranked:
        count = counts[label.casefold()]
        sources = [source, customer.source]
        fact = f"{count} of the {total} local businesses ahead of {name} list it."
        if main:
            pair = main.categories
            sources.append(pair.rival.source)
            if not pair.rival.value or pair.result == "comparison_time_gap":
                fact += f" No comparable category record is available for {main.name}, the main rival."
            else:
                listed = label.casefold() in {c.casefold() for c in pair.rival.value}
                fact += f" {main.name}, the main rival, {'does' if listed else 'does not'}."
        else:
            fact += " No main rival was selected for this service."
        if count < 3 or 3 * count < total:
            facts.append(ActionFact(fact=f"{label}: {fact}", sources=sources, business_line_id=line_id))
            continue
        actions.append(GridAction(
            **scope, where="Google Business Profile → Business category",
            current=f"{name} lists {', '.join(customer.value)}.",
            change_to=f'Add "{label}" as an additional category. Leave the primary category as it is.',
            basis=[ActionFact(fact=fact, sources=sources, business_line_id=line_id)],
            confirm_first=(f'Confirm that {name} provides this service and that "{label}" describes what the '
                           "business is, not just something it offers."),
            check_after=f'Open the saved profile, verify that "{label}" is listed and check that the primary category is unchanged.',
        ))
        if len(actions) == 2:
            break
    return actions or [Omission(**scope, reason="insufficient_support", basis=facts)]

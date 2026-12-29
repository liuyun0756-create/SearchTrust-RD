"""A single continuing review practice, supported by each eligible main rival."""

from app.local_rank_grid.action_models import ActionFact, GridAction, Omission


def _count(value):
    return f"{value} review" if value == 1 else f"{value} reviews"


def review_program(lines, name):
    active, facts, skipped, current = [], [], [], []
    for line in lines:
        main = line.main_rival
        scope = dict(business_lines=[line.business_line_id], kind="review_program")
        if not main:
            skipped.append(Omission(**scope, reason="not_checked"))
            continue
        total, recent, rating = main.review_count, main.reviews_90d, main.rating
        reasons = {total.result, recent.result}
        if "rival_higher" not in reasons:
            reason = ("comparison_time_gap" if "comparison_time_gap" in reasons else
                      "no_gap" if reasons & {"equal", "rival_lower"} else "not_checked")
            skipped.append(Omission(**scope, reason=reason))
            continue

        active.append(line.business_line_id)
        if total.result == "rival_higher":
            evidence = [total.customer.source, total.rival.source]
            show_rating = rating.result in {"equal", "rival_higher", "rival_lower"}
            if show_rating:
                evidence += [rating.customer.source, rating.rival.source]
            for subject, count, score in ((name, total.customer.value, rating.customer.value),
                                          (main.name, total.rival.value, rating.rival.value)):
                value = f"{subject} has {_count(count)}"
                value += f" at {score:.1f}." if show_rating else "."
                if value not in current:
                    current.append(value)
            facts.append(ActionFact(
                business_line_id=line.business_line_id, sources=evidence,
                fact=(f'For the search "{line.query}", {main.name} has {_count(total.rival.value)} '
                      f"and {name} has {_count(total.customer.value)}."),
            ))
        if recent.result == "rival_higher":
            statement = (f"In the 90-day samples, {main.name} has {recent.rival.value.display} reviews "
                         f"and {name} has {recent.customer.value.display}.")
            if total.result != "rival_higher":
                current.append(statement)
            facts.append(ActionFact(business_line_id=line.business_line_id, fact=statement,
                                    sources=[recent.customer.source, recent.rival.source]))

    if not active:
        return skipped
    return [*skipped, GridAction(
        business_lines=active, kind="review_program", where="Google Business Profile → Reviews and job follow-up",
        current=" ".join(current), basis=facts, readiness="ready", confirm_first=None,
        change_to=(f"After each completed job, ask every customer for an honest review using the Google review "
                   f"link or QR code for {name}. Reply to new reviews. Never offer discounts or gifts for reviews. "
                   "Google guidance: https://support.google.com/business/answer/3474122"),
        check_after="Each month, use the same method to record the total review count, rating and replies in the sample.",
    )]

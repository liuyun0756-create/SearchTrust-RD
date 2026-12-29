"""Select local_rank_grid_selection_v1 rivals from immutable observations, without I/O."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from fractions import Fraction

from app.api.v2.models import CompetitorCandidate, DataGap
from app.competitors_v22.candidates import _blocked_domain, _competitor_id, market_candidate_records
from app.competitors_v22.models import CandidateRankingResult
from app.competitors_v22.map_panel import cid_of, panel_order
from app.competitors_v22.normalization import canonical_competitor_url, normalize_domain
from app.industry_profiles.catalog import CATALOG
from app.local_rank_grid.identity import google_ids
from app.local_rank_grid.models import GridBusinessResult, LocalRankGridSnapshot
from app.local_rank_grid.rival_contracts import MIN_AHEAD, BusinessRivals, GridRivals, PanelEntry, Rival


_SIGNALS = {line["id"]: line["signals"] for line in CATALOG["plumbing_hvac"]["lines"]}
# #47's saved fixture used "heating" before the form adopted the edition1 id.
_SIGNALS["heating"] = _SIGNALS["hvac"]


def _observations(grid, market):
    """Grid takes precedence over 14z, then the latest non-null observation wins."""
    for run in market.query_runs:
        for row in run.results:
            if row.result_type in {"local_pack", "maps"}:
                ids = google_ids(dict(cid=row.provider_cid, data_id=row.provider_data_id, place_id=row.provider_place_id))
                yield 0, row.observed_at, ids, row.review_count, row.normalized_domain or normalize_domain(str(row.url))
    for line in grid.businesses:
        for point in line.points:
            if point.qualified:
                for listing in point.listings:
                    if listing.locality == "local" or grid.center.customer.matches(listing):
                        yield (1, point.queried_at or grid.started_at, listing,
                               listing.review_count, normalize_domain(listing.website))


def _identity_index(grid, market, business):
    """Reject a conflicting branch as a whole, never join branches by name or host."""
    customer = grid.center.customer
    own_tokens = set(customer.tokens())
    domains = {normalize_domain(str(business.site_url)), business.normalized_domain.casefold().removeprefix("www.")}
    excluded = set()
    by_token, by_cid = defaultdict(set), defaultdict(set)
    reviews = {}
    own = None
    for priority, when, ids, count, domain in _observations(grid, market):
        cid = ids.cid
        if ids.conflicting_ids:
            if cid:
                excluded.add(cid)
            continue
        if cid:
            if (domain and domain in domains) or own_tokens.intersection(ids.tokens()):
                excluded.add(cid)
            for key in ("data_id", "place_id"):
                if token := getattr(ids, key):
                    by_token[(key, token)].add(cid)
                    by_cid[(cid, key)].add(token)
        if count is not None:
            value = (priority, when, count)
            if customer.matches(ids) and (own is None or value > own):
                own = value
            if cid and (cid not in reviews or value > reviews[cid]):
                reviews[cid] = value
    for cids in by_token.values():
        if len(cids) > 1:
            excluded.update(cids)
    excluded.update(cid for (cid, _), tokens in by_cid.items() if len(tokens) > 1)
    return excluded, {cid: value[-1] for cid, value in reviews.items()}, own[-1] if own else None


@dataclass(frozen=True)
class _Score:
    cid: str
    name: str
    domain: str | None
    ranks: tuple[int, ...]
    review_count: int | None
    customer_reviews: int | None
    business: GridBusinessResult

    @property
    def order(self):
        # Only winning positions contribute. Fractions avoid rounding ties.
        missing = self.review_count is None
        distance = abs(self.review_count - self.customer_reviews) if not missing and self.customer_reviews is not None else 0
        return (-len(self.ranks), -self.ranks.count(1), -sum(rank <= 3 for rank in self.ranks),
                Fraction(sum(self.ranks), len(self.ranks)), missing, distance, int(self.cid))

    def public(self, selected: dict[str, str]) -> Rival:
        return Rival(competitor_id=selected.get(self.cid), name=self.name, ahead_points=len(self.ranks),
                     first_place_points=self.ranks.count(1), review_count=self.review_count)

    def candidate(self, query_count: int, customer_name: str) -> CompetitorCandidate:
        return CompetitorCandidate(
            competitor_id=_competitor_id("cid:" + self.cid), business_name=self.name[:240],
            website_url=canonical_competitor_url(f"https://{self.domain}"),
            public_gbp_url=f"https://www.google.com/maps?cid={self.cid}",
            query_appearance_count=query_count, best_position=min(self.ranks), confidence="high",
            relevance_reason=(f"Ahead of {customer_name} at {len(self.ranks)} of {self.business.qualified_points} "
                              f'checked points for "{self.business.query}"'),
        )


def _scores(line, signals, excluded, reviews, own):
    wins = defaultdict(dict)
    evidence = defaultdict(list)
    for point in line.points:
        if not point.qualified:
            continue
        local_rank = 0
        for row in sorted(point.listings, key=lambda item: item.rank):
            if row.locality == "remote":
                continue
            local_rank += 1  # Unknown coordinates retain a position, but cannot win.
            if (row.locality != "local" or not row.coordinates or not row.cid or row.cid in excluded
                    or row.conflicting_ids or not any(s in (row.category or "").casefold() for s in signals)):
                continue
            evidence[row.cid].append((point.queried_at or datetime.min.replace(tzinfo=timezone.utc), row))
            if point.status == "not_in_top_20" or local_rank < point.local_rank:
                # Multiple listings for a branch in one point still cast one vote.
                wins[row.cid].setdefault(point.direction, local_rank)

    choices = []
    for cid, points in wins.items():
        if len(points) < MIN_AHEAD:
            continue
        rows = sorted(evidence[cid], key=lambda item: (item[0], item[1].name, item[1].website or ""), reverse=True)
        domain = next((host for _, row in rows if (host := normalize_domain(row.website)) and not _blocked_domain(host)), None)
        choices.append(_Score(cid, rows[0][1].name, domain, tuple(points.values()), reviews.get(cid), own, line))

    seen = set()
    for score in sorted(choices, key=lambda item: item.order):
        if score.domain:
            if score.domain in seen:
                continue
            seen.add(score.domain)
        yield score


@dataclass(frozen=True)
class _Choice:
    line: GridBusinessResult
    main: _Score | None
    closer: _Score | None
    reason: str | None
    closer_reason: str | None

    def summary(self, selected: dict[str, str]) -> BusinessRivals:
        ranks = [p.local_rank for p in self.line.points if p.status == "ranked"]
        return BusinessRivals(
            business_line_id=self.line.business_line_id, query=self.line.query,
            qualified_points=self.line.qualified_points, top_3_points=sum(r <= 3 for r in ranks),
            top_10_points=sum(r <= 10 for r in ranks), top_20_points=len(ranks),
            main_rival=self.main.public(selected) if self.main else None,
            closer_target=self.closer.public(selected) if self.closer else None,
            no_main_reason=self.reason, no_closer_reason=self.closer_reason,
        )


def _choose(line, excluded, reviews, own):
    signals = _SIGNALS.get(line.business_line_id.casefold())
    if not line.can_conclude or not signals:
        reason = "insufficient_qualified_points" if not line.can_conclude else "unsupported_business_line"
        return _Choice(line, None, None, reason, reason)
    pool = list(_scores(line, signals, excluded, reviews, own))
    if not pool:
        return _Choice(line, None, None, "no_rival_ahead_at_three_points", "no_rival_ahead_at_three_points")
    if own is None:
        return _Choice(line, pool[0], None, None, "customer_reviews_unavailable")
    closer = next((score for score in pool[1:]
                   if score.review_count is not None and 2 * score.review_count <= 3 * own), None)
    return _Choice(line, pool[0], closer, None, None if closer else "no_eligible_closer_target")


def choose_lines(grid: LocalRankGridSnapshot, market, business):
    """Share the exact ranked identities, including rivals outside the research panel."""
    excluded, reviews, own = _identity_index(grid, market, business)
    order = {key: i for i, key in enumerate(_SIGNALS)}
    lines = sorted(grid.businesses, key=lambda b: (order.get(b.business_line_id.casefold(), len(order)),
                                                   b.business_line_id.casefold()))
    return [_choose(line, excluded, reviews, own) for line in lines], excluded


def select_rivals(grid: LocalRankGridSnapshot, market, request):
    """Two main slots, then closer targets by score, then the existing single-point panel."""
    business = request.business_identity
    choices, excluded = choose_lines(grid, market, business)
    mains = [choice.main for choice in choices if choice.main]
    closer = [choice.closer for choice in choices if choice.closer]
    # Never re-introduce a website-less or blocked grid rival as a panel website.
    seen_cids = {score.cid for score in mains + closer}
    hosts, branches = set(), set()
    leads = []
    for group in (mains, closer):
        # Strongest branch per host within each tier; render main slots in business order.
        winners = []
        for score in sorted(group, key=lambda item: item.order):
            if not score.domain or score.domain in hosts or score.cid in branches:
                continue
            hosts.add(score.domain)
            branches.add(score.cid)
            winners.append(score)
        if group is mains:
            winners.sort(key=mains.index)
        leads.extend(winners)
    selected = {s.cid: _competitor_id("cid:" + s.cid) for s in leads[:3]}
    candidates = [s.candidate(sum(item.cid == s.cid for item in mains + closer), business.business_name)
                  for s in leads]
    sources = [PanelEntry(competitor_id=c.competitor_id, source="grid") for c in candidates]

    records = market_candidate_records(market, business=business, primary_service=request.primary_service,
                                       target_market=request.target_market, industry=True)
    blocked = excluded | seen_cids
    eligible = [record for record in records if record.disposition == "eligible" and record.candidate
                and cid_of(record.candidate.public_gbp_url) not in blocked
                and record.identity.normalized_domain not in hosts]
    fill = panel_order(eligible, market, business, request.primary_service, request.target_market,
                       limit=6 - len(candidates))
    for record in fill:
        candidate = record.candidate
        reason = "From the market panel, not the grid. " + candidate.relevance_reason
        candidates.append(candidate.model_copy(update={"relevance_reason": reason}))
        sources.append(PanelEntry(competitor_id=candidate.competitor_id, source="panel_order"))

    rivals = GridRivals(businesses=[choice.summary(selected) for choice in choices],
                        recommended=sources[:3], alternates=sources[3:])
    gaps = [] if candidates else [DataGap(
        gap_code="INSUFFICIENT_COMPETITORS", message="No eligible competitors were found.", blocking=True,
        resolution="Adjust the confirmed queries or market before trying again.",
    )]
    return CandidateRankingResult(candidates=candidates, audit_records=records, ready_for_confirmation=bool(candidates),
                                  data_gaps=gaps), rivals

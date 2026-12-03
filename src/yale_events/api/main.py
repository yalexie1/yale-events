from collections import Counter
from collections.abc import Iterator
import logging
import os
import re
from dataclasses import asdict
from functools import cache
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Annotated, Literal

import anthropic
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session, sessionmaker

from yale_events.api.ical import to_ics
from yale_events.api.query import (
    EventFilters, apply_cursor, build_query, encode_cursor, parse_when, sort_by, split_values, validate,
)
from yale_events.api.schemas import (
    AreaOut, AskFiltersOut, AskIn, AskOut, BuildingOut, CategoryOut, DayOut, EventOut, EventPage,
    OrgOut, SourceOut, SuggestionOut,
)
from yale_events.ask import MAX_QUESTION, AnswerCache, Asker, default_asker, default_limiter
from yale_events.config import load_sources
from yale_events.db import make_session_factory
from yale_events.health import check_sources
from yale_events.models import Event, EventCategory, ScrapeRun, Source
from yale_events.normalize import default_normalizer
from yale_events.normalize.time import NEW_HAVEN
from yale_events.orgs import default_orgs, sort_key
from yale_events.stats import feed_query, record, visitor_hash

log = logging.getLogger(__name__)

DEFAULT_DAYS = 90
ICS_PAST_DAYS = 7
MAX_LIMIT = 500
ICS_MAX_EVENTS = 5000
ICS_MEDIA_TYPE = "text/calendar; charset=utf-8"
WEB_DIR = Path(__file__).resolve().parent.parent / "web"
TRACKED = {"view", "link", "gcal"}  # hits the page reports through POST /track; the rest are counted server-side
EVENT_ID = re.compile(r"[\w-]{1,64}")


_DEFAULT = object()


def create_app(session_factory: sessionmaker[Session] | None = None, asker: Asker | None = _DEFAULT) -> FastAPI:
    app = FastAPI(
        title="Yale Events",
        version="0.1.0",
        description=(
            "A unified feed of Yale events. Every filter on `/events` also works on `/events.ics`, "
            "so any filtered view can be subscribed to as a calendar."
        ),
    )
    app.state.session_factory = session_factory or make_session_factory()
    app.state.asker = default_asker() if asker is _DEFAULT else asker
    app.state.ask_limiter = default_limiter()
    app.state.ask_cache = AnswerCache()
    register_routes(app)
    return app


def get_session(request: Request) -> Iterator[Session]:
    with request.app.state.session_factory() as session:
        yield session


SessionDep = Annotated[Session, Depends(get_session)]


def client_ip(request: Request) -> str:
    # Fly's proxy puts the visitor's address in Fly-Client-IP; request.client is the proxy.
    return request.headers.get("fly-client-ip") or (request.client.host if request.client else "")


def count_hit(
    request: Request, background: BackgroundTasks, kind: str, event_id: str | None = None, query: str | None = None
) -> None:
    """Record a hit for `yev stats` after the response is sent, so a scrape holding the write lock can't slow it."""
    ip = client_ip(request)
    ua = request.headers.get("user-agent", "")
    background.add_task(record, request.app.state.session_factory, kind, ip, ua, event_id, query)


@cache
def index_html() -> str:
    """The web page, with GoatCounter's script when YEV_GOATCOUNTER names a site code."""
    html = (WEB_DIR / "index.html").read_text()
    if code := os.environ.get("YEV_GOATCOUNTER"):
        tag = f'<script data-goatcounter="https://{code}.goatcounter.com/count" async src="//gc.zgo.at/count.js"></script>'
        html = html.replace("</head>", tag + "\n</head>", 1)
    return html


def event_filters(
    start: Annotated[
        str | None, Query(description="YYYY-MM-DD or ISO datetime (New Haven time if no offset). Default: now.")
    ] = None,
    end: Annotated[str | None, Query(description="YYYY-MM-DD (inclusive) or ISO datetime.")] = None,
    category: Annotated[list[str] | None, Query(description="Any of these; repeat or comma-separate.")] = None,
    area: Annotated[list[str] | None, Query(description="Any of these areas, see /areas.")] = None,
    location: Annotated[list[str] | None, Query(description="Any of these buildings, see /locations.")] = None,
    source: Annotated[list[str] | None, Query(description="Any of these sources, see /sources.")] = None,
    org: Annotated[
        list[str] | None, Query(description="Any of these colleges, schools, departments, or organizations, see /orgs.")
    ] = None,
    q: Annotated[str | None, Query(description="Text search: every word must appear in the title, description, venue, or hosts. Shorthands match their full names (YPU, SOM, HQ; see aliases.yaml).")] = None,
    free_food: bool | None = None,
    include_ongoing: Annotated[
        bool, Query(description="Include ongoing listings: daily occurrences of long-running exhibitions, and events that began on an earlier day than start and are still running.")
    ] = False,
    only_ongoing: Annotated[
        bool, Query(description="Only ongoing listings: exhibitions, long-running programs without set session dates, and events already underway when the window starts.")
    ] = False,
    include_cancelled: bool = False,
) -> EventFilters:
    f = EventFilters(
        start=parse_when(start, "start"),
        end=parse_when(end, "end", end=True),
        category=split_values(category),
        area=split_values(area),
        location=split_values(location),
        source=split_values(source),
        org=split_values(org),
        q=q.strip() or None if q else None,
        free_food=free_food,
        include_ongoing=include_ongoing,
        only_ongoing=only_ongoing,
        include_cancelled=include_cancelled,
        underway_is_ongoing=True,
    )
    validate(f)
    return f


FiltersDep = Annotated[EventFilters, Depends(event_filters)]


def default_window(f: EventFilters) -> None:
    """/events' window when none is given: now through DEFAULT_DAYS ahead."""
    f.start = f.start or datetime.now(UTC)
    f.end = f.end or f.start + timedelta(days=DEFAULT_DAYS)


def counted_events(
    start: Annotated[str | None, Query(description="Count events in this window, as for /events. Default: now.")] = None,
    end: Annotated[str | None, Query(description="Default: 90 days after start.")] = None,
) -> Select:
    """IDs of the events /events would list for this window with no other filters, so the counts
    beside each filter match what choosing it shows."""
    f = EventFilters(start=parse_when(start, "start"), end=parse_when(end, "end", end=True), underway_is_ongoing=True)
    default_window(f)
    validate(f)
    return build_query(f).with_only_columns(Event.id).order_by(None)


CountedDep = Annotated[Select, Depends(counted_events)]


def upcoming_counts(session: Session, column, counted: Select) -> dict[str, int]:
    """Count of `counted` events per value of `column`."""
    stmt = (
        select(column, func.count())
        .select_from(Event)
        .where(Event.id.in_(counted))
        .group_by(column)
    )
    if column is EventCategory.category:
        stmt = stmt.join(EventCategory, EventCategory.event_id == Event.id)
    return dict(session.execute(stmt).all())


def calendar_name(f: EventFilters) -> str:
    n = default_normalizer()
    parts = [n.categorizer.categories[c] for c in f.category]
    parts += [n.locations.areas[a] for a in f.area]
    parts += [n.locations.buildings[b].name for b in f.location]
    parts += [default_orgs()[o].name for o in f.org]
    if f.free_food:
        parts.append("Free food")
    if f.q:
        parts.append(f"“{f.q}”")
    return "Yale Events" + (f": {', '.join(parts)}" if parts else "")


def register_routes(app: FastAPI) -> None:
    @app.get("/", include_in_schema=False)
    def home(request: Request, background: BackgroundTasks):
        """A small browser UI over the API."""
        count_hit(request, background, "page")
        # Revalidate on every visit so a deploy reaches open-and-reloaded pages, not a heuristically cached copy.
        html = index_html()
        if request.app.state.asker is not None:  # show the page's Ask button
            html = html.replace("<main>", "<main data-ask>", 1)
        return HTMLResponse(html, headers={"Cache-Control": "no-cache"})

    @app.post("/track", include_in_schema=False, status_code=204)
    def track(request: Request, background: BackgroundTasks, kind: str, event: str):
        """The page's beacon for things only it sees: opening an event's details, following its link, adding it to Google Calendar."""
        if kind not in TRACKED or not EVENT_ID.fullmatch(event):
            raise HTTPException(400, "unknown hit")
        count_hit(request, background, kind, event)

    @app.post("/ask", response_model=AskOut, tags=["events"])
    def ask(body: AskIn, session: SessionDep, request: Request, background: BackgroundTasks):
        """Suggestions for a plain-English request ("music tomorrow", "AI or CS career events in the next
        two weeks"): Claude reads the request as /events filters, then picks the best matches among
        the events in that window, each with a short reason."""
        q = " ".join(body.q.split())
        if not q:
            raise HTTPException(422, "ask something")
        if len(q) > MAX_QUESTION:
            raise HTTPException(422, f"keep it under {MAX_QUESTION} characters")
        asker: Asker | None = request.app.state.asker
        if asker is None:
            raise HTTPException(503, "suggestions aren't set up on this server")
        if cached := request.app.state.ask_cache.get(q):
            count_hit(request, background, "ask")
            return cached
        visitor = visitor_hash(client_ip(request), request.headers.get("user-agent", ""), datetime.now(NEW_HAVEN).date())
        if why := request.app.state.ask_limiter.allow(visitor):
            raise HTTPException(429, "too many questions; try again in an hour" if why == "visitor"
                                else "suggestions are paused for today; try the filters instead")
        try:
            answer = asker.ask(session, q)
        except anthropic.APIError:
            log.exception("ask failed")
            raise HTTPException(502, "couldn't get suggestions right now; try again shortly") from None
        count_hit(request, background, "ask")
        f = answer.filters
        dupes = duplicates_of(session, [s.event.id for s in answer.suggestions])
        locations = default_normalizer().locations
        out = AskOut(
            q=q,
            filters=AskFiltersOut(
                start=f.start.astimezone(NEW_HAVEN).date(),
                end=(f.end - timedelta(microseconds=1)).astimezone(NEW_HAVEN).date(),
                category=f.category, org=f.org, area=f.area, free_food=bool(f.free_food),
            ),
            events=[
                SuggestionOut(**EventOut.from_event(s.event, locations, dupes.get(s.event.id, [])).model_dump(),
                              reason=s.reason)
                for s in answer.suggestions
            ],
            considered=answer.candidates,
        )  # fmt: skip
        request.app.state.ask_cache.put(q, out)
        return out

    @app.get("/events", response_model=EventPage, tags=["events"])
    def list_events(
        session: SessionDep,
        f: FiltersDep,
        limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = 50,
        cursor: str | None = None,
        sort: Annotated[
            Literal["start", "added"], Query(description="start: soonest first. added: most recently added first.")
        ] = "start",
    ):
        """Events overlapping [start, end), soonest first. Defaults to the next 90 days, without
        cancelled events or daily occurrences of ongoing exhibitions."""
        default_window(f)
        validate(f)
        stmt = sort_by(build_query(f), sort)
        if cursor:
            stmt = apply_cursor(stmt, cursor, sort)
        rows = list(session.scalars(stmt.limit(limit + 1)))
        dupes = duplicates_of(session, [e.id for e in rows[:limit]])
        locations = default_normalizer().locations
        return EventPage(
            events=[EventOut.from_event(e, locations, dupes.get(e.id, [])) for e in rows[:limit]],
            next_cursor=encode_cursor(rows[limit - 1], sort) if len(rows) > limit else None,
        )

    @app.get("/days", response_model=list[DayOut], tags=["events"])
    def days(session: SessionDep, f: FiltersDep):
        """How many events /events lists starting on each day of the window (New Haven dates), with
        the same filters. Days with none are included, so a date picker can show them as empty."""
        default_window(f)
        validate(f)
        starts = session.execute(build_query(f).with_only_columns(Event.start).order_by(None)).scalars()
        counts = Counter(s.astimezone(NEW_HAVEN).date() for s in starts)
        first, last = f.start.astimezone(NEW_HAVEN).date(), (f.end - timedelta(microseconds=1)).astimezone(NEW_HAVEN).date()
        return [DayOut(date=first + timedelta(days=i), events=counts[first + timedelta(days=i)])
                for i in range((last - first).days + 1)]

    # Registered before /events/{event_id}, which would otherwise capture "abc.ics".
    @app.get("/events.ics", tags=["ical"], response_class=Response)
    def events_ics(session: SessionDep, f: FiltersDep, request: Request, background: BackgroundTasks):
        """Subscribable calendar with the same filters as /events. Defaults to one week back through
        everything scraped ahead, and includes cancelled events (marked CANCELLED) so subscribed
        calendars update them."""
        if f.start is None:
            today = datetime.now(NEW_HAVEN).date()
            f.start = datetime.combine(today - timedelta(days=ICS_PAST_DAYS), time(), NEW_HAVEN)
        f.include_cancelled = True
        f.underway_is_ongoing = False  # subscribed calendars keep a multi-day event until it ends
        validate(f)
        events = session.scalars(build_query(f).limit(ICS_MAX_EVENTS))
        count_hit(request, background, "feed", query=feed_query(list(request.query_params.multi_items())))
        return Response(to_ics(events, calendar_name(f)), media_type=ICS_MEDIA_TYPE)

    @app.get("/events/{event_id}.ics", tags=["ical"], response_class=Response)
    def event_ics(session: SessionDep, event_id: str, request: Request, background: BackgroundTasks):
        e = get_event_or_404(session, event_id)
        count_hit(request, background, "ics", e.id)
        return Response(
            to_ics([e], e.title),
            media_type=ICS_MEDIA_TYPE,
            headers={"Content-Disposition": f'attachment; filename="{event_id}.ics"'},
        )

    @app.get("/events/{event_id}", response_model=EventOut, tags=["events"])
    def get_event(session: SessionDep, event_id: str):
        e = get_event_or_404(session, event_id)
        if e.duplicate_of:  # a merged listing: show the canonical event
            e = get_event_or_404(session, e.duplicate_of)
        dupes = duplicates_of(session, [e.id]).get(e.id, [])
        return EventOut.from_event(e, default_normalizer().locations, dupes)

    @app.get("/categories", response_model=list[CategoryOut], tags=["reference"])
    def categories(session: SessionDep, counted: CountedDep):
        counts = upcoming_counts(session, EventCategory.category, counted)
        return [
            CategoryOut(id=c, name=name, upcoming=counts.get(c, 0))
            for c, name in default_normalizer().categorizer.categories.items()
        ]

    @app.get("/areas", response_model=list[AreaOut], tags=["reference"])
    def areas(session: SessionDep, counted: CountedDep):
        counts = upcoming_counts(session, Event.area, counted)
        return [
            AreaOut(id=a, name=name, upcoming=counts.get(a, 0))
            for a, name in default_normalizer().locations.areas.items()
        ]

    @app.get("/locations", response_model=list[BuildingOut], tags=["reference"])
    def locations(session: SessionDep, counted: CountedDep, area: str | None = None):
        counts = upcoming_counts(session, Event.location_id, counted)
        return [
            BuildingOut(id=b.id, name=b.name, area=b.area, lat=b.lat, lon=b.lon, upcoming=counts.get(b.id, 0))
            for b in default_normalizer().locations.buildings.values()
            if area is None or b.area == area
        ]

    @app.get("/orgs", response_model=list[OrgOut], tags=["reference"])
    def orgs(session: SessionDep, counted: CountedDep):
        """Residential colleges, schools, departments, and other organizations, each alphabetical (see `sort_key`)."""
        rows = session.execute(
            select(Event.source_id, Event.groups, Event.location_id).where(Event.id.in_(counted))
        ).all()
        return [
            OrgOut(id=o.id, name=o.name, kind=o.kind, upcoming=sum(o.matches(*r) for r in rows))
            for o in sorted(default_orgs().values(), key=sort_key)
        ]

    @app.get("/health", tags=["reference"])
    def health(session: SessionDep, response: Response):
        """`yev sources check` over HTTP: 503 if any source is failing, overdue, or suddenly empty.
        A scheduled GitHub Actions job polls it (.github/workflows/health.yml) so failures email the owner."""
        problems = check_sources(session, load_sources(), datetime.now(UTC))
        errors = [p for p in problems if p.level == "error"]
        response.status_code = 503 if errors else 200
        return {"ok": not errors, "problems": [asdict(p) for p in problems]}

    @app.get("/sources", response_model=list[SourceOut], tags=["reference"])
    def sources(session: SessionDep, counted: CountedDep):
        counts = upcoming_counts(session, Event.source_id, counted)
        out = []
        for s in session.scalars(select(Source).order_by(Source.id)):
            last = session.scalars(
                select(ScrapeRun).where(ScrapeRun.source_id == s.id).order_by(ScrapeRun.id.desc()).limit(1)
            ).first()
            out.append(
                SourceOut(
                    id=s.id,
                    name=s.name,
                    type=s.type,
                    url=s.url,
                    enabled=s.enabled,
                    last_run_at=last.started_at if last else None,
                    last_run_status=last.status if last else None,
                    last_run_error=last.error if last else None,
                    upcoming=counts.get(s.id, 0),
                )
            )
        return out


def duplicates_of(session: Session, ids: list[str]) -> dict[str, list[Event]]:
    out: dict[str, list[Event]] = {}
    if ids:
        for d in session.scalars(select(Event).where(Event.duplicate_of.in_(ids)).order_by(Event.source_id)):
            out.setdefault(d.duplicate_of, []).append(d)
    return out


def get_event_or_404(session: Session, event_id: str) -> Event:
    if (e := session.get(Event, event_id)) is None:
        raise HTTPException(404, "event not found")
    return e

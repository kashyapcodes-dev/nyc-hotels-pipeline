"""Review web UI (spec 07): a small local FastAPI + Jinja app over `pipeline/review/`.

Lists open review items (official-website ones first), shows the competing claims of one item side by side, and posts the
reviewer's action. It never writes a domain column, never runs an agent and never renders
fetched HTML: excerpts and values are escaped text (Jinja autoescape).

Rules: loopback only, `REVIEWER_ID` required (`review.check_serve`, run by `hotels review
serve` before it binds); no auth in the MVP. Request security (`LoopbackOnly` middleware and
the `csrf_guard` dependency on every POST) lives in `review_ui/security.py`.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Awaitable
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlencode, urlsplit

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup
from sqlalchemy import Connection

from nychotels.domain.audit import ReasonTag
from nychotels.domain.ids import canonical_json
from nychotels.domain.models import EntityType, HotelStatus
from nychotels.harness.llm_cli import cli_backend_selected, make_llm
from nychotels.harness.tracing import trace_url
from nychotels.pipeline import review
from nychotels.pipeline.review import Resolution, ReviewDeps, ReviewError, check_serve
from nychotels.review_ui import charts, dashboard, inventory, overview_charts
from nychotels.review_ui import help as help_text
from nychotels.review_ui.security import CSRF_COOKIE, Csrf, LoopbackOnly, csrf_guard
from nychotels.settings import load_env_file, load_settings
from nychotels.store.inventory_repo import (
    read_hotel,
    read_hotels,
    read_policies,
    read_unassigned_cost,
)

TEMPLATES = Path(__file__).parent / "templates"
FormStr = Annotated[str, Form()]


def age(since: datetime) -> str:
    """'3d', '5h', '12m'."""
    seconds = max(0, int((datetime.now(UTC) - since).total_seconds()))
    for unit, size in (("d", 86_400), ("h", 3_600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit}"
    return "now"


# --------------------------------------------------------------------------- #
# App
# --------------------------------------------------------------------------- #
def utc(at: datetime) -> str:
    """'2026-01-31 14:05' in UTC."""
    return f"{at.astimezone(UTC):%Y-%m-%d %H:%M}"


def hotels_url(chosen: inventory.Filter) -> str:
    """The hotel list showing exactly the hotels `chosen` selects."""
    query = urlencode({k: v for k, v in asdict(chosen).items() if v})
    return f"/hotels?{query}" if query else "/hotels"


def is_web_url(url: str) -> bool:
    """Whether a stored source URL is safe to link: http or https only."""
    try:
        return urlsplit(url).scheme in ("http", "https")
    except ValueError:  # e.g. a broken IPv6 host
        return False


def create_app(
    deps: ReviewDeps,
    *,
    csrf: Csrf | None = None,
    eval_results: Path = dashboard.EVAL_LATEST,
    strict_tips: bool = False,
) -> FastAPI:
    app = FastAPI(title="NYC Hotels review", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(LoopbackOnly)
    guard = csrf or Csrf()
    app.state.csrf = guard
    env = Environment(
        loader=FileSystemLoader(TEMPLATES),
        autoescape=select_autoescape(default=True, default_for_string=True),
    )
    env.filters["json"] = canonical_json
    env.filters["age"] = age
    env.filters["utc"] = utc
    env.filters["hotels_url"] = hotels_url
    env.tests["web_url"] = is_web_url
    env.globals["tip"] = lambda key, name="": help_text.tip(key, name, strict=strict_tips)
    env.globals["best_state_help"] = help_text.BEST_STATE_HELP
    env.globals["reason_tags"] = [t.value for t in ReasonTag]
    base_url = deps.settings.runtime.langfuse_public_base_url
    env.globals["trace_link"] = lambda trace_id: trace_url(trace_id, base_url) if trace_id else None

    def page(request: Request, template: str, status: int = 200, **ctx: Any) -> HTMLResponse:
        cookie = request.cookies.get(CSRF_COOKIE)
        token = cookie if cookie is not None and guard.valid(cookie) else guard.new()
        html = env.get_template(template).render(csrf_token=token, reviewer=deps.reviewer_id, **ctx)
        response = HTMLResponse(html, status_code=status)
        response.set_cookie(CSRF_COOKIE, token, httponly=True, samesite="strict")
        return response

    def item_page(
        request: Request,
        item_id: uuid.UUID,
        *,
        result: Resolution | None = None,
        error: str | None = None,
        viewed: bool = False,
    ) -> HTMLResponse:
        with deps.engine.connect() as conn:
            try:
                v = review.view(conn, item_id)
            except LookupError:
                raise HTTPException(status_code=404, detail="no such review item") from None
        if viewed:
            review.record_view(deps, v.item)
        return page(
            request, "item.html", status=400 if error else 200, v=v, result=result, error=error
        )

    def snapshot() -> Connection:
        """A connection for the dashboard pages: one read-only snapshot, so the numbers
        on a page agree and a write fails in the database."""
        return deps.engine.connect().execution_options(
            isolation_level="REPEATABLE READ", postgresql_readonly=True
        )

    async def noted(item_id: uuid.UUID, note: str, action: Awaitable[Resolution]) -> Resolution:
        """The action's result, plus any fact the reviewer stated in the note."""
        return await review.apply_note(deps, item_id, note, await action)

    async def act(
        request: Request, item_id: uuid.UUID, action: Awaitable[Resolution]
    ) -> HTMLResponse:
        try:
            result = await action
        except ReviewError as e:
            return item_page(request, item_id, error=str(e))
        return item_page(request, item_id, result=result)

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request) -> Response:
        with deps.engine.connect() as conn:
            official, items = review.split_official(review.open_items(conn))
        return page(request, "list.html", official=official, items=items)

    @app.get("/dashboard", response_class=HTMLResponse)
    def overview_page(request: Request, batch: str = "") -> Response:
        """Spec 3: what the database holds, for all hotels or one seed batch."""
        with snapshot() as conn:
            o = inventory.overview(
                read_hotels(conn),
                read_policies(conn),
                batch,
                unassigned_cost=read_unassigned_cost(conn),
            )
        return page(
            request,
            "dashboard.html",
            o=o,
            states=list(inventory.State),
            no_batch=inventory.NO_BATCH,
            figs=overview_charts.figures(o, hotels_url),
        )

    @app.get("/dashboard/batches", response_class=HTMLResponse)
    def batches_page(request: Request) -> Response:
        """Spec 23: aggregate batch numbers, local only (read-only, no hotel-level detail)."""
        with deps.engine.connect() as conn:
            d = dashboard.build(conn, eval_results)
        figs = {
            "funnel": charts.render_stacked(d.funnel_chart()),
            "claims": charts.render_line(d.claims_chart()),
            "first_pass": charts.render_bar(d.first_pass_chart()),
            "verification": charts.render_stacked(d.verification_chart()),
            "cost": charts.render_bar(d.cost_chart()),
            "latency": charts.render_bar(d.latency_chart()),
        }
        return page(request, "batches.html", d=d, figs={k: Markup(v) for k, v in figs.items()})

    @app.get("/hotels", response_class=HTMLResponse)
    def hotels_page(
        request: Request,
        batch: str = "",
        status: str = "",
        attr: str = "",
        state: str = "",
        q: str = "",
        cohort: str = "",
    ) -> Response:
        """Spec 3: every hotel the filter selects, unpaged so the rows match the clicked
        number."""
        with snapshot() as conn:
            facts = read_hotels(conn)
            policies = read_policies(conn)
        chosen = inventory.Filter(batch, status, attr, state, q, cohort)
        return page(
            request,
            "hotels.html",
            f=chosen,
            rows=[
                (h, inventory.accepted_count(h), sum(h.open_reviews.values()))
                for h in inventory.matching(facts, chosen)
            ],
            attributes=[p.attribute for p in policies if p.entity_type is EntityType.HOTEL],
            batches=sorted({h.batch for h in facts if h.batch}),
            no_batch=inventory.NO_BATCH,
            statuses=[s.value for s in HotelStatus],
            states=[s.value for s in inventory.State],
        )

    @app.get("/hotels/{hotel_id}", response_class=HTMLResponse)
    def hotel_page(request: Request, hotel_id: str) -> Response:
        """Spec 3: one hotel with all its evidence."""
        try:
            wanted = uuid.UUID(hotel_id)
        except ValueError:
            raise HTTPException(status_code=404, detail="no such hotel") from None
        with snapshot() as conn:
            hotel = read_hotel(conn, wanted)
            policies = read_policies(conn)
        if hotel is None:
            raise HTTPException(status_code=404, detail="no such hotel")
        return page(
            request,
            "hotel.html",
            h=hotel,
            fields=inventory.hotel_fields(hotel, policies),
            groups=inventory.claim_groups(hotel),
        )

    @app.get("/items/{item_id}", response_class=HTMLResponse)
    def item(request: Request, item_id: uuid.UUID) -> Response:
        return item_page(request, item_id, viewed=True)

    guarded = [Depends(csrf_guard)]  # every state-changing route: POST + CSRF token

    @app.post("/items/{item_id}/approve", response_class=HTMLResponse, dependencies=guarded)
    async def approve(
        request: Request,
        item_id: uuid.UUID,
        claim_id: Annotated[uuid.UUID, Form()],
        reason: FormStr = "",
        note: FormStr = "",
    ) -> Response:
        return await act(
            request,
            item_id,
            noted(item_id, note, review.approve(deps, item_id, claim_id, reason, note)),
        )

    @app.post("/items/{item_id}/correct", response_class=HTMLResponse, dependencies=guarded)
    async def correct(
        request: Request,
        item_id: uuid.UUID,
        value: FormStr = "",
        reason: FormStr = "",
        note: FormStr = "",
    ) -> Response:
        return await act(
            request,
            item_id,
            noted(item_id, note, review.correct(deps, item_id, value, reason, note)),
        )

    @app.post("/items/{item_id}/research", response_class=HTMLResponse, dependencies=guarded)
    async def research(
        request: Request,
        item_id: uuid.UUID,
        reason: FormStr = "",
        note: FormStr = "",
        url1: FormStr = "",
        url2: FormStr = "",
        url3: FormStr = "",
        field_only: FormStr = "",
    ) -> Response:
        urls = [url1, url2, url3]
        return await act(
            request,
            item_id,
            noted(
                item_id,
                note,
                review.research_again(
                    deps, item_id, note, urls, reason=reason, field_only=field_only == "on"
                ),
            ),
        )

    @app.post("/items/{item_id}/reject", response_class=HTMLResponse, dependencies=guarded)
    async def reject(
        request: Request, item_id: uuid.UUID, reason: FormStr = "", note: FormStr = ""
    ) -> Response:
        return await act(request, item_id, review.reject_hotel(deps, item_id, reason, note))

    @app.post("/items/{item_id}/retry", response_class=HTMLResponse, dependencies=guarded)
    async def retry(request: Request, item_id: uuid.UUID) -> Response:
        return await act(request, item_id, review.retry_task(deps, item_id))

    @app.post(
        "/items/{item_id}/hints/{hint_id}/deactivate",
        response_class=HTMLResponse,
        dependencies=guarded,
    )
    async def deactivate(request: Request, item_id: uuid.UUID, hint_id: int) -> Response:
        return await act(request, item_id, review.deactivate_hint(deps, hint_id, item_id))

    return app


def from_settings() -> FastAPI:
    """The app `hotels review serve` runs (a uvicorn factory: the CLI does not import this
    layer). The CLI checks the bind host; `LoopbackOnly` checks every request, so a
    server started by hand on a wider host still serves loopback only."""
    load_env_file()  # no-op for vars the CLI already loaded
    settings = load_settings()
    reviewer = settings.runtime.reviewer_id
    check_serve(review.DEFAULT_HOST, reviewer)
    return create_app(
        ReviewDeps.from_settings(
            settings,
            str(reviewer),
            # reads notes for stated facts; without a key notes stay plain text
            make_llm(settings)
            if os.environ.get("ANTHROPIC_API_KEY") or cli_backend_selected()
            else None,
        )
    )

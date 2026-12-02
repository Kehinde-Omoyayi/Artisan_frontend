"""One middleware: name the slow pages, and count what the API cost them."""
import logging
import time

from django.conf import settings
from django.http import HttpResponse
from django.shortcuts import redirect
from django.urls import reverse

logger = logging.getLogger("frontend.timing")

#: Where a request keeps its tally. The API client adds to it; this writes it out.
TIMING_ATTR = "_artisan_api_timing"


def api_tally(request):
    """The per-request ``{"calls": n, "seconds": x, "slowest": (ms, path)}``."""
    tally = getattr(request, TIMING_ATTR, None)
    if tally is None:
        tally = {"calls": 0, "seconds": 0.0, "slowest": (0.0, "")}
        try:
            setattr(request, TIMING_ATTR, tally)
        except AttributeError:  # pragma: no cover - exotic request objects
            pass
    return tally


class PageTimingMiddleware:
    """Logs every page slower than ``SLOW_PAGE_LOG_MS`` with its API share.

    Guessing at "the frontend is slow" is how a 700 ms page gets blamed on the
    database. This says which page, how long, how many API calls it made and how
    much of the time those calls took -- the rest is template render.
    """

    def __init__(self, get_response):
        self.get_response = get_response
        self.threshold_ms = int(getattr(settings, "SLOW_PAGE_LOG_MS", 500) or 500)

    def __call__(self, request):
        started = time.perf_counter()
        response = self.get_response(request)
        elapsed_ms = (time.perf_counter() - started) * 1000
        if elapsed_ms >= self.threshold_ms:
            tally = getattr(request, TIMING_ATTR, None) or {"calls": 0, "seconds": 0.0, "slowest": (0.0, "")}
            api_ms = tally["seconds"] * 1000
            slowest_ms, slowest_path = tally["slowest"]
            logger.warning(
                "slow page %s %s %.0f ms (api %d calls %.0f ms, slowest %s %.0f ms; "
                "render %.0f ms)",
                request.method,
                request.get_full_path()[:120],
                elapsed_ms,
                tally["calls"],
                api_ms,
                slowest_path[:60] or "-",
                slowest_ms,
                max(0.0, elapsed_ms - api_ms),
            )
        response["Server-Timing"] = (
            f"api;dur={tally_seconds(request) * 1000:.0f}"
        )
        return response


def tally_seconds(request):
    tally = getattr(request, TIMING_ATTR, None)
    return tally["seconds"] if tally else 0.0


class StaticCacheMiddleware:
    """Let the browser keep a static file that is already versioned by its URL.

    ``{% asset %}`` appends ``?v=<mtime>``, so the address changes whenever the
    file changes. Those URLs can be cached for a year: the browser stops asking
    for the 24 stylesheets and scripts on every page view, and a changed file is
    a changed URL. Unversioned files (fonts, the phone-number library) keep the
    revalidate-every-time header.
    """

    IMMUTABLE = "public, max-age=31536000, immutable"

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if (
            getattr(response, "status_code", None) == 200
            and request.path.startswith("/static/")
            and "v=" in (request.META.get("QUERY_STRING") or "")
        ):
            response["Cache-Control"] = self.IMMUTABLE
        return response


class MandatoryReviewGateMiddleware:
    """Redirect customers to any outstanding mandatory artisan review."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        session = getattr(request, "session", None)
        if session is None or not session.get("api_access"):
            return self.get_response(request)

        user_info = session.get("api_user") or {}
        role = str(
            session.get("api_role") or user_info.get("role") or ""
        ).strip().casefold()
        if role != "customer":
            return self.get_response(request)

        path = request.path
        review_path = reverse("review-create")
        logout_path = reverse("logout")
        if (
            path == review_path
            or path == logout_path
            or path == "/service-worker.js"
            or path.startswith("/static/")
            or path.startswith("/media/")
        ):
            return self.get_response(request)

        # Import lazily because frontend.api imports api_tally from this module.
        from frontend.api import APIClient, APIError

        try:
            _status, payload, _headers = APIClient(request).get(
                "/booking/",
                params={"review_pending": "1", "page_size": 1},
            )
        except APIError as exc:
            if not session.get("api_access"):
                return redirect("login")
            logger.warning(
                "mandatory_review_probe_failed status=%s path=%s",
                exc.status_code,
                request.path,
            )
            return HttpResponse(
                "The marketplace could not verify your required review. "
                "Please try again, or sign out.",
                status=503,
                content_type="text/plain; charset=utf-8",
            )
        except Exception:
            logger.exception("mandatory_review_probe_unavailable path=%s", request.path)
            return HttpResponse(
                "The marketplace could not verify your required review. "
                "Please try again, or sign out.",
                status=503,
                content_type="text/plain; charset=utf-8",
            )

        rows = (
            payload.get("results", [])
            if isinstance(payload, dict)
            else payload if isinstance(payload, list) else []
        )
        pending = next(
            (row for row in rows if isinstance(row, dict) and row.get("id")),
            None,
        )
        if pending:
            return redirect(f"{review_path}?booking={pending['id']}")
        return self.get_response(request)

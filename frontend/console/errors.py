from django.shortcuts import render


ERROR_TITLES = {
    400: "Bad request",
    401: "Sign in required",
    403: "Access denied",
    404: "Page not found",
    405: "Method not allowed",
    500: "Something went wrong",
    502: "Bad gateway",
    503: "Service unavailable",
    504: "Gateway timeout",
}


def error_page(request, message=None, status=500):
    title = ERROR_TITLES.get(status, "Request failed")
    if message is None:
        message = {
            400: "The request could not be understood.",
            403: "You don't have permission to view this page.",
            404: "We couldn't find the page you were looking for.",
            405: "This page doesn't support that request method.",
            500: "An unexpected error stopped this page from loading.",
            502: "A service needed by this page returned an invalid response.",
            503: "The service is temporarily unavailable. Please try again shortly.",
            504: "A service needed by this page took too long to respond.",
        }.get(status, "The request could not be completed.")

    return render(
        request,
        "errors/error.html",
        {"status": status, "title": title, "message": message},
        status=status,
    )


def page_not_found(request, exception=None):
    return error_page(request, status=404)


def server_error(request, exception=None):
    return error_page(request, status=500)


class PlainTextErrorPageMiddleware:
    """Turn plain-text HTML error responses into readable standalone pages."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if (
            response.status_code < 400
            or getattr(response, "streaming", False)
            or response.get("Content-Type", "").split(";", 1)[0]
            not in {"text/html", "text/plain"}
        ):
            return response

        body = response.content.lstrip()
        normalized_body = body.lower()

        # Django's DEBUG traceback is already HTML, but it isn't a user-facing
        # error page. Don't nest and escape that whole document inside ours.
        if b'<meta name="robots" content="none,noarchive">' in normalized_body:
            return error_page(request, status=response.status_code)

        if normalized_body.startswith((b"<!doctype", b"<html", b"<!--")):
            return response

        message = response.content.decode(
            response.charset or "utf-8", errors="replace"
        )
        page = error_page(request, message=message, status=response.status_code)
        for header, value in response.items():
            if header.lower() not in {
                "content-type",
                "content-length",
                "content-encoding",
            }:
                page[header] = value
        page.cookies.update(response.cookies)
        return page

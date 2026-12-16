"""FastMCP instance and bearer-authenticated /mcp HTTP endpoint."""
import contextlib
import contextvars
import hmac
import importlib
import os
import re

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from app import settings

mcp = FastMCP(
    "questlight-resume-intake",
    instructions="Resume intake for Questlight recruiters: screen a resume, create the candidate profile in "
                 "Questlight and match it to jobs; plus intake counts and recent uploads.",
    stateless_http=True,  # Perfox calls are plain request/response, no session to keep
    json_response=True,
    # The SDK only accepts Host: localhost by default, which would reject every call through a tunnel or a real domain.
    # The bearer token below is the protection instead.
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


# Perfox forwards who is talking as headers on every tool call (X-Sa-End-User-Phone is the recruiter's number on WhatsApp,
# X-Sa-End-User-Email the sender's address on email). The tools read them here to remember where to send the outcome of a
# fill-in form. They are never logged or stored beyond the file's 30 minutes.
end_user_phone: contextvars.ContextVar = contextvars.ContextVar("end_user_phone", default="")
end_user_email: contextvars.ContextVar = contextvars.ContextVar("end_user_email", default="")
# Who is writing on email: "recruiter" (an address on one of the company's domains), "applicant" (any other address), or "" (not an
# email, or no usable address: nothing changes then). The tools read it to decide how much an email reply may say.
sender_role: contextvars.ContextVar = contextvars.ContextVar("sender_role", default="")
_ADDRESS = re.compile(r"^[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+$")
_HOST = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$")


def role_of(address: str) -> str:
    """"recruiter" when the address is on one of settings.RECRUITER_EMAIL_DOMAINS (the domain itself or a subdomain of it, never a
    lookalike such as skill-mine.com.evil.test), "applicant" for any other address, "" when there is no address."""
    address = str(address or "").strip().lower()
    domain = address.rpartition("@")[2].rstrip(".") if "@" in address else ""
    if not domain:
        return ""
    if address.count("@") != 1 or not _HOST.match(domain):  # more than one @, or anything but a host name after it: never a recruiter
        return "applicant"
    return "recruiter" if any(domain == d or domain.endswith("." + d) for d in settings.RECRUITER_EMAIL_DOMAINS) else "applicant"


def _sender_email(headers: Headers) -> str:
    """The address the email came from, only on the email channel: web chat can carry an address too, and there the
    page shows the form's outcome itself."""
    if "email" not in headers.get("x-sa-channel", "").lower():
        return ""
    address = headers.get("x-sa-end-user-email", "").strip()
    return address if len(address) <= 254 and _ADDRESS.match(address) else ""


class _Endpoint:
    """The /mcp route: checks the bearer token, then hands the request to the MCP SDK."""

    async def __call__(self, scope, receive, send):
        headers = Headers(scope=scope)
        expected = os.getenv("MCP_TOKEN", "").strip()
        scheme, _, given = headers.get("authorization", "").partition(" ")
        if not expected:
            return await JSONResponse({"error": "MCP_TOKEN is not set on the server"}, 503)(scope, receive, send)
        if scheme.lower() != "bearer" or not hmac.compare_digest(given.strip().encode(), expected.encode()):
            return await JSONResponse({"error": "missing or wrong bearer token"}, 401)(scope, receive, send)
        # The SDK answers 406 unless Accept names application/json; not every client sends it (e.g. "*/*").
        if "application/json" not in headers.get("accept", ""):
            scope = dict(scope, headers=[(k, v) for k, v in scope["headers"] if k != b"accept"]
                         + [(b"accept", b"application/json, text/event-stream")])
        sender = _sender_email(headers)
        role = role_of(sender)
        seen = sorted(k for k in headers.keys() if k.lower().startswith("x-sa-"))
        if seen:  # names only, never values (except the channel and the role, which say nothing about a person)
            channel = "".join(c for c in headers.get("x-sa-channel", "")[:20] if c.isalnum() or c in "_-")
            print(f"[mcp] end-user headers from Perfox: {', '.join(seen)}" + (f" (channel {channel})" if channel else "")
                  + (f" (sender: {role})" if role else ""))
        phone = "".join(headers.get("x-sa-end-user-phone", "").split())
        marker = end_user_phone.set(phone if phone.lstrip("+").isdigit() else "")
        marker_email = end_user_email.set(sender)
        marker_role = sender_role.set(role)
        try:
            await mcp.session_manager.handle_request(scope, receive, send)
        finally:
            sender_role.reset(marker_role)
            end_user_email.reset(marker_email)
            end_user_phone.reset(marker)


def attach(app) -> None:
    """Adds POST /mcp to the FastAPI app."""
    importlib.import_module("app.agent.tools")  # importing the module is what registers the tools
    from app.agent import tool_guide
    missing_help = tool_guide.uncovered_tools()
    if missing_help:
        print(f"[mcp] WARNING: no /tools help entry for: {', '.join(missing_help)}")
    mcp.streamable_http_app()  # creates mcp.session_manager; its own Starlette app isn't used
    app.add_route("/mcp", _Endpoint(), methods=["GET", "POST", "DELETE"], include_in_schema=False)


@contextlib.asynccontextmanager
async def lifespan(_app):
    """The SDK's session manager has to be running while the app serves requests."""
    async with mcp.session_manager.run():
        yield

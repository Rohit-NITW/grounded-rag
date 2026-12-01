import asyncio
import json
import logging
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .accounts import Accounts, Credentials, SESSION_SECONDS

from .google_signin import GoogleCredential, GoogleVerifier
from .config import Settings
from .ingestion import DocumentError
from .models import Answer, Query
from .providers import Provider, ProviderError
from .service import RAGService

logger = logging.getLogger("grounded")


class BodyLimitMiddleware:
    """Cap actual bytes before multipart parsing, including chunked request bodies."""

    def __init__(self, app, limit: int):
        self.app, self.limit = app, limit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in {"POST", "PUT", "PATCH"}:
            return await self.app(scope, receive, send)
        limit = self.limit if scope["path"] == "/api/documents" else 32_768
        content = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body = message.get("body", b"")
            if len(content) + len(body) > limit:
                response = JSONResponse({"detail": "Request exceeds the upload size limit"}, status_code=413)
                return await response(scope, receive, send)
            content.extend(body)
            if not message.get("more_body", False):
                break
        delivered = False

        async def replay():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": bytes(content), "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    accounts = Accounts(settings.data_dir)
    provider = Provider(settings)
    secure = bool(settings.public_origin)
    cookie = "__Host-grounded" if secure else "grounded_local"
    google = GoogleVerifier(settings.google_client_id) if settings.google_client_id else None
    challenge_cookie = cookie + "_google"
    slots = asyncio.Semaphore(8)

    @asynccontextmanager
    async def lifespan(app):
        yield
        provider.close()
        if google:
            google.session.close()

    app = FastAPI(title="Grounded RAG API", version="1.0.0", lifespan=lifespan,
                  docs_url=None if secure else "/docs", redoc_url=None if secure else "/redoc",
                  description="Account-scoped document research assistant.")
    app.state.provider = provider
    app.add_middleware(BodyLimitMiddleware, limit=settings.max_upload_bytes + 65_536)

    @app.middleware("http")
    async def request_metadata(request: Request, call_next):
        request.state.request_id = uuid.uuid4().hex
        start = time.perf_counter()
        path = request.url.path
        write = request.method not in {"GET", "HEAD", "OPTIONS"}

        async def dispatch():
            if secure and path != "/health" and request.url.scheme != "https":
                raise HTTPException(403, "HTTPS is required")
            if write and path.startswith("/api/"):
                origin = request.headers.get("origin")
                expected = settings.public_origin or str(request.base_url).rstrip("/")
                if request.headers.get("X-Grounded-Request") != "1" or (origin and origin != expected):
                    raise HTTPException(403, "Use the same-origin Grounded client")
            public_api = {"/api/auth/register", "/api/auth/login", "/api/auth/session", "/api/auth/logout",
                          "/api/auth/google/challenge", "/api/auth/google"}
            if path.startswith("/api/") and path not in public_api:
                user = await run_in_threadpool(accounts.user, request.cookies.get(cookie, ""))
                if not user:
                    raise HTTPException(401, "Sign in to access your workspace")
                if request.headers.get("X-Grounded-Account", user["id"]) != user["id"]:
                    raise HTTPException(401, "Account changed. Reload your workspace.")
                request.state.user = user
                if write:
                    await run_in_threadpool(accounts.limit, "work:" + user["id"], 60, 60)
            return await call_next(request)

        try:
            if write:
                if slots.locked():
                    raise HTTPException(429, "Server is busy. Try again shortly.", headers={"Retry-After": "2"})
                async with slots:
                    response = await dispatch()
            else:
                response = await dispatch()
        except HTTPException as error:
            response = JSONResponse({"detail": error.detail}, status_code=error.status_code, headers=error.headers)
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        if secure:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        if path == "/" or path.startswith("/static/"):
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
            )
            if google and path == "/":
                csp = response.headers["Content-Security-Policy"]
                for directive, source in (("script-src", "https://accounts.google.com/gsi/client"),
                                          ("style-src", "https://accounts.google.com/gsi/style"),
                                          ("connect-src", "https://accounts.google.com/gsi/")):
                    csp = csp.replace(f"{directive} 'self'", f"{directive} 'self' {source}")
                response.headers["Content-Security-Policy"] = csp + "; frame-src https://accounts.google.com/gsi/"
                response.headers["Cross-Origin-Opener-Policy"] = "same-origin-allow-popups"
                response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        logger.info(json.dumps({"request_id": request.state.request_id,
                               "method": request.method, "status": response.status_code,
                               "duration_ms": round((time.perf_counter() - start) * 1000, 2)}))
        return response

    hosts = [urlsplit(settings.public_origin).hostname] if secure else ["localhost", "127.0.0.1"]
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts, www_redirect=False)

    def workspace(request: Request) -> RAGService:
        # Only a server-issued, authenticated account id selects the database.
        directory = settings.data_dir / "users" / request.state.user["id"]
        return RAGService(settings.model_copy(update={"data_dir": directory}), provider=provider)

    def sign_in(credentials: Credentials, request: Request, response: Response, register: bool):
        client_ip = request.client.host if request.client else "unknown"
        action = "register" if register else "login"
        accounts.limit(f"{action}:global", 120 if register else 600, 3600 if register else 60)
        accounts.limit(f"{action}:ip:{client_ip}", 10 if register else 60, 3600 if register else 60)
        if not register:
            accounts.limit("login:name:" + credentials.username.lower(), 12, 300)
        token, user = accounts.authenticate(credentials, register=register, previous=request.cookies.get(cookie, ""))
        return session_response(response, token, user)

    def session_response(response, token, user):
        response.set_cookie(cookie, token, max_age=SESSION_SECONDS, httponly=True,
                            secure=secure, samesite="strict", path="/")
        return {"user": user}

    def google_limit(request):
        if not google:
            raise HTTPException(404, "Google sign-in is not configured")
        address = request.client.host if request.client else "unknown"
        accounts.limit("google:ip:" + address, 60, 60)
        accounts.limit("google:global", 600, 60)

    @app.post("/api/auth/google/challenge")
    def google_challenge(request: Request, response: Response):
        google_limit(request)
        browser, nonce = accounts.google_challenge()
        response.set_cookie(challenge_cookie, browser, max_age=600, httponly=True,
                            secure=secure, samesite="strict", path="/")
        return {"nonce": nonce}

    @app.post("/api/auth/google")
    def google_login(credentials: GoogleCredential, request: Request, response: Response):
        google_limit(request)
        browser = request.cookies.get(challenge_cookie, "")
        if len(browser) != 43:
            raise HTTPException(401, "Reload the page to start Google sign-in.")
        subject, email, nonce = google.verify(credentials.credential)
        token, user = accounts.google_login(subject, email, nonce, browser, request.cookies.get(cookie, ""))
        response.delete_cookie(challenge_cookie, path="/", httponly=True, secure=secure, samesite="strict")
        return session_response(response, token, user)

    @app.post("/api/auth/register", status_code=201)
    def register(credentials: Credentials, request: Request, response: Response):
        return sign_in(credentials, request, response, True)

    @app.post("/api/auth/login")
    def login(credentials: Credentials, request: Request, response: Response):
        return sign_in(credentials, request, response, False)

    @app.get("/api/auth/session")
    def session(request: Request):
        return {"user": accounts.user(request.cookies.get(cookie, "")), "google_client_id": settings.google_client_id}

    @app.post("/api/auth/logout", status_code=204)
    def logout(request: Request):
        accounts.revoke(request.cookies.get(cookie, ""))
        response = Response(status_code=204)
        response.delete_cookie(cookie, path="/", secure=secure, httponly=True, samesite="strict")
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        if request.url.path.startswith("/api/auth/"):
            return JSONResponse({"detail": "Use a valid username and a 12–128 character password."}, status_code=422)
        return await request_validation_exception_handler(request, exc)

    @app.exception_handler(DocumentError)
    async def document_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(ProviderError)
    async def provider_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=502)

    @app.get("/health")
    def health():
        return {"status": "ok", "version": "1.0.0"}

    @app.get("/api/config")
    def config():
        return {"provider": settings.provider,
                "model": "extractive-preview" if settings.provider == "demo" else settings.chat_model,
                "embedding_model": "hash-v1-768" if settings.provider == "demo" else settings.embed_model,
                "index_id": settings.index_id, "top_k": settings.top_k,
                "max_upload_mb": settings.max_upload_bytes // (1024 * 1024)}

    @app.get("/api/documents")
    def documents(service: RAGService = Depends(workspace)):
        return {"documents": service.store.documents()}

    @app.post("/api/documents", status_code=201)
    async def upload(file: UploadFile, service: RAGService = Depends(workspace)):
        try:
            content = await file.read(settings.max_upload_bytes + 1)
            if len(content) > settings.max_upload_bytes:
                raise HTTPException(413, "File exceeds the upload size limit")
            return await run_in_threadpool(service.ingest, file.filename or "document.txt", content)
        finally:
            await file.close()

    @app.delete("/api/documents/{document_id}")
    def delete_document(document_id: str, service: RAGService = Depends(workspace)):
        if not service.store.delete(document_id):
            raise HTTPException(404, "Document not found")
        return {"deleted": True}

    @app.post("/api/search")
    def search(query: Query, service: RAGService = Depends(workspace)):
        return {"sources": service.search(query)}

    @app.post("/api/ask", response_model=Answer)
    def ask(query: Query, request: Request, service: RAGService = Depends(workspace)):
        result = service.ask(query)
        result.request_id = request.state.request_id
        return result

    web = Path(__file__).parent / "web"
    app.mount("/static", StaticFiles(directory=web), name="static")

    @app.get("/", include_in_schema=False)
    def home():
        return FileResponse(web / "index.html")

    return app

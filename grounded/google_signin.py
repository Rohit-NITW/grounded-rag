from cachecontrol import CacheControl
from fastapi import HTTPException
from google.auth.exceptions import GoogleAuthError, TransportError
from google.auth.transport.requests import Request
from google.oauth2 import id_token
from pydantic import Field
import requests

from .models import StrictModel


class GoogleCredential(StrictModel):
    credential: str = Field(min_length=1, max_length=16000)


class GoogleVerifier:
    def __init__(self, client_id):
        self.client_id = client_id
        self.session = CacheControl(requests.Session())
        self.request = Request(session=self.session)

    def verify(self, token):
        try:
            claims = id_token.verify_oauth2_token(token, self.request, self.client_id)
        except TransportError:
            raise HTTPException(503, "Google sign-in is temporarily unavailable.") from None
        except (ValueError, GoogleAuthError):
            raise HTTPException(401, "Google could not verify this sign-in.") from None
        fields = ("sub", "email", "nonce")
        if (claims.get("email_verified") is not True
                or any(not isinstance(claims.get(k), str) or not claims[k] for k in fields)
                or claims.get("azp", self.client_id) != self.client_id):
            raise HTTPException(401, "A verified Google account is required.")
        return tuple(claims[k] for k in fields)

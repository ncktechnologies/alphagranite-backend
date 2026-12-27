import json
import re
from typing import Callable
from urllib.parse import parse_qs

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp
from src.app.utils.logger import get_logger

# Get logger instance
logger = get_logger(__name__)


HIDDEN = "***"
_SECRET_NAME = re.compile(r"passw|pwd|secret|token|otp|api_?key|authorization|signature|credential", re.IGNORECASE)


def hide_secrets(value):
    """A copy of the value with passwords, tokens, codes and signatures replaced by ***."""
    if isinstance(value, dict):
        return {key: HIDDEN if _SECRET_NAME.search(str(key)) else hide_secrets(item) for key, item in value.items()}
    if isinstance(value, list):
        return [hide_secrets(item) for item in value]
    return value


def body_for_log(body: bytes, content_type: str) -> str:
    try:
        if content_type.endswith("json"):
            return json.dumps(hide_secrets(json.loads(body)), indent=2) if body else "<empty>"
        return str(hide_secrets(parse_qs(body.decode("utf-8"), keep_blank_values=True)))
    except ValueError:
        # Never the text itself: a body that can't be read can't be checked for secrets.
        return f"<unreadable, {len(body)} bytes>"


class RequestLoggerMiddleware(BaseHTTPMiddleware):
    """Middleware to log all incoming requests with their data"""
    
    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        # Log request details
        logger.info(f"\n{'='*80}")
        logger.info(f"📥 INCOMING REQUEST")
        logger.info(f"{'='*80}")
        logger.info(f"Method: {request.method}")
        logger.info(f"URL: {request.url.replace(query="")}")
        logger.info(f"Path: {request.url.path}")
        
        # Log query parameters
        if request.query_params:
            logger.info(f"Query Params: {hide_secrets(dict(request.query_params))}")
        
        # Log headers (excluding sensitive ones)
        headers_to_log = {
            k: v for k, v in request.headers.items() 
            if k.lower() not in ['authorization', 'cookie', 'x-api-key']
        }
        logger.info(f"Headers: {headers_to_log}")
        
        # Only JSON and form bodies are read; uploads would fill the memory and the log.
        if request.method in ["POST", "PUT", "PATCH", "DELETE"]:
            content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
            if content_type.endswith("json") or content_type == "application/x-www-form-urlencoded":
                logger.info(f"Request Body: {body_for_log(await request.body(), content_type)}")
            elif content_type:
                logger.info(f"Request Body: <{content_type}, {request.headers.get('content-length', 'unknown')} bytes>")
        
        logger.info(f"{'='*80}\n")
        
        # Process the request
        response = await call_next(request)
        
        # Optionally log response status
        logger.info(f"📤 RESPONSE: {request.method} {request.url.path} - Status: {response.status_code}")
        
        return response

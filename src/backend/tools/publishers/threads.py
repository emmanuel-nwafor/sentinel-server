from datetime import datetime, timezone
import logging
from typing import Optional, Dict, Any, List
from urllib.parse import urlencode
import httpx
from backend.core.config import settings
from backend.models.social_account import SocialAccountModel, SocialPlatform
from backend.schemas.social import PlatformPublishResult
from backend.tools.publishers.base import (
    BaseSocialPublisher,
    OAuthTokenBundle,
    SocialPublishError,
)

logger = logging.getLogger(__name__)


class ThreadsPublisher(BaseSocialPublisher):
    """
    Meta Threads API Publisher (OAuth 2.0 & Threads Graph API v1.0).
    Publishes threaded text, image, and video updates to Meta Threads.
    """

    OAUTH_AUTH_URL = "https://threads.net/oauth/authorize"
    OAUTH_TOKEN_URL = "https://graph.threads.net/oauth/access_token"
    GRAPH_BASE_URL = "https://graph.threads.net/v1.0"

    DEFAULT_SCOPES = [
        "threads_basic",
        "threads_content_publish",
        "threads_read_replies",
        "threads_manage_replies",
    ]

    @property
    def platform(self) -> SocialPlatform:
        return SocialPlatform.THREADS

    def is_oauth_configured(self) -> bool:
        return bool(settings.THREADS_APP_ID and settings.THREADS_APP_SECRET)

    def build_authorization_url(self, state: str, redirect_uri: Optional[str] = None) -> str:
        app_id = settings.THREADS_APP_ID or settings.META_APP_ID or "dispatch_threads_app"
        target_redirect = redirect_uri or settings.THREADS_REDIRECT_URI
        params = {
            "client_id": app_id,
            "redirect_uri": target_redirect,
            "scope": ",".join(self.DEFAULT_SCOPES),
            "response_type": "code",
            "state": state,
        }
        return f"{self.OAUTH_AUTH_URL}?{urlencode(params)}"

    async def exchange_code_for_tokens(
        self, code: str, redirect_uri: Optional[str] = None
    ) -> OAuthTokenBundle:
        if not self.is_oauth_configured():
            raise SocialPublishError("Threads App credentials are not configured in backend settings.")

        target_redirect = redirect_uri or settings.THREADS_REDIRECT_URI

        async with httpx.AsyncClient(timeout=30.0) as client:
            token_resp = await client.post(
                self.OAUTH_TOKEN_URL,
                data={
                    "client_id": settings.THREADS_APP_ID,
                    "client_secret": settings.THREADS_APP_SECRET,
                    "grant_type": "authorization_code",
                    "redirect_uri": target_redirect,
                    "code": code,
                },
            )

            if token_resp.status_code != 200:
                logger.error("Threads token exchange error: %s %s", token_resp.status_code, token_resp.text)
                raise SocialPublishError(f"Threads token exchange rejected ({token_resp.status_code}): {token_resp.text}")

            payload = token_resp.json()
            short_lived_token = payload.get("access_token")
            threads_user_id = str(payload.get("user_id") or "threads_user")

            # Exchange for long-lived access token (valid 60 days)
            long_lived_token = short_lived_token
            expires_in = 5184000  # 60 days in seconds
            try:
                long_lived_resp = await client.get(
                    "https://graph.threads.net/access_token",
                    params={
                        "grant_type": "th_exchange_token",
                        "client_secret": settings.THREADS_APP_SECRET,
                        "access_token": short_lived_token,
                    },
                )
                if long_lived_resp.status_code == 200:
                    long_data = long_lived_resp.json()
                    long_lived_token = long_data.get("access_token", short_lived_token)
                    expires_in = long_data.get("expires_in", 5184000)
            except Exception as e:
                logger.warning("Could not exchange Threads short-lived token: %s", e)

            # Fetch Threads profile identity
            account_name = f"Threads Creator ({threads_user_id[:6]})"
            account_handle = f"@{threads_user_id[:8]}"
            avatar_url = None

            try:
                me_resp = await client.get(
                    f"{self.GRAPH_BASE_URL}/me",
                    params={
                        "fields": "id,username,name,threads_profile_picture_url,threads_biography",
                        "access_token": long_lived_token,
                    },
                )
                if me_resp.status_code == 200:
                    me_data = me_resp.json()
                    if me_data.get("name"):
                        account_name = me_data["name"]
                    if me_data.get("username"):
                        account_handle = f"@{me_data['username'].lstrip('@')}"
                    if me_data.get("threads_profile_picture_url"):
                        avatar_url = me_data["threads_profile_picture_url"]
            except Exception as e:
                logger.warning("Could not fetch Threads user profile: %s", e)

            return OAuthTokenBundle(
                access_token=long_lived_token,
                expires_in=expires_in,
                platform_account_id=threads_user_id,
                account_name=account_name,
                account_handle=account_handle,
                profile_picture_url=avatar_url,
                scopes=self.DEFAULT_SCOPES,
            )

    def validate_content(self, text: str, media: Optional[Dict[str, Any]] = None) -> None:
        if not text or not text.strip():
            raise SocialPublishError("Threads post content cannot be empty.")
        if len(text) > 500:
            raise SocialPublishError(f"Threads post exceeds 500 character limit (length: {len(text)}).")

    async def publish(
        self,
        account: SocialAccountModel,
        access_token: str,
        text: str,
        media: Optional[Dict[str, Any]] = None,
    ) -> PlatformPublishResult:
        self.validate_content(text, media)

        if account.is_sandbox:
            sandbox_id = f"th_sandbox_{int(datetime.now(timezone.utc).timestamp())}"
            return PlatformPublishResult(
                platform=self.platform,
                success=True,
                remote_post_id=sandbox_id,
                post_url=f"https://www.threads.net/@{account.account_handle or 'user'}/post/{sandbox_id}",
                published_at=datetime.now(timezone.utc),
                is_sandbox=True,
            )

        user_id = account.platform_account_id

        # Step 1: Create Container
        async with httpx.AsyncClient(timeout=40.0) as client:
            media_type = (media or {}).get("type")
            media_url = (media or {}).get("url")

            container_params: Dict[str, Any] = {
                "access_token": access_token,
                "text": text.strip()[:500],
            }

            if media_type == "video" and media_url:
                container_params["media_type"] = "VIDEO"
                container_params["video_url"] = media_url
            elif media_type == "image" and media_url:
                container_params["media_type"] = "IMAGE"
                container_params["image_url"] = media_url
            else:
                container_params["media_type"] = "TEXT"

            create_resp = await client.post(
                f"{self.GRAPH_BASE_URL}/{user_id}/threads",
                params=container_params,
            )

            if create_resp.status_code not in (200, 201):
                raise SocialPublishError(f"Threads container creation failed: {create_resp.text}")

            creation_id = create_resp.json().get("id")
            if not creation_id:
                raise SocialPublishError("Failed to obtain Threads media container ID.")

            # Step 2: Publish Container
            publish_resp = await client.post(
                f"{self.GRAPH_BASE_URL}/{user_id}/threads_publish",
                params={
                    "creation_id": creation_id,
                    "access_token": access_token,
                },
            )

            if publish_resp.status_code not in (200, 201):
                raise SocialPublishError(f"Threads container publish failed: {publish_resp.text}")

            post_id = publish_resp.json().get("id") or creation_id
            clean_handle = (account.account_handle or account.account_name or "user").lstrip("@")
            post_url = f"https://www.threads.net/@{clean_handle}/post/{post_id}"

            return PlatformPublishResult(
                platform=self.platform,
                success=True,
                remote_post_id=str(post_id),
                post_url=post_url,
                published_at=datetime.now(timezone.utc),
                is_sandbox=False,
            )

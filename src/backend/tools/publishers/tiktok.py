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


class TikTokPublisher(BaseSocialPublisher):
    """
    TikTok OAuth 2.0 & Content Posting API v2 Publisher.
    Publishes short-form video broadcasts and syncs TikTok creator accounts inside Dispatch.
    """

    OAUTH_AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
    OAUTH_TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"
    USERINFO_API_URL = "https://open.tiktokapis.com/v2/user/info/"
    VIDEO_INIT_URL = "https://open.tiktokapis.com/v2/post/publish/video/init/"

    DEFAULT_SCOPES = [
        "user.info.basic",
        "video.upload",
        "video.publish",
    ]

    @property
    def is_sandbox(self) -> bool:
        return bool(
            getattr(settings, "TIKTOK_IS_SANDBOX", False)
            or (settings.TIKTOK_CLIENT_KEY and settings.TIKTOK_CLIENT_KEY.startswith("sb"))
        )

    @property
    def auth_url(self) -> str:
        # Standard TikTok v2 authorize works for sandbox client keys as well
        return "https://www.tiktok.com/v2/auth/authorize/"

    @property
    def token_url(self) -> str:
        return (
            "https://open-sandbox.tiktokapis.com/v2/oauth/token/"
            if self.is_sandbox
            else "https://open.tiktokapis.com/v2/oauth/token/"
        )

    @property
    def userinfo_url(self) -> str:
        return (
            "https://open-sandbox.tiktokapis.com/v2/user/info/"
            if self.is_sandbox
            else "https://open.tiktokapis.com/v2/user/info/"
        )

    @property
    def video_init_url(self) -> str:
        return (
            "https://open-sandbox.tiktokapis.com/v2/post/publish/video/init/"
            if self.is_sandbox
            else "https://open.tiktokapis.com/v2/post/publish/video/init/"
        )

    @property
    def platform(self) -> SocialPlatform:
        return SocialPlatform.TIKTOK

    def is_oauth_configured(self) -> bool:
        return bool(settings.TIKTOK_CLIENT_KEY and settings.TIKTOK_CLIENT_SECRET)

    def build_authorization_url(self, state: str, redirect_uri: Optional[str] = None) -> str:
        client_key = settings.TIKTOK_CLIENT_KEY or "sbawp4jk7lu6oooi0h"
        target_redirect = redirect_uri or settings.TIKTOK_REDIRECT_URI
        params = {
            "client_key": client_key,
            "response_type": "code",
            "scope": ",".join(self.DEFAULT_SCOPES),
            "redirect_uri": target_redirect,
            "state": state,
        }
        return f"{self.auth_url}?{urlencode(params)}"

    async def exchange_code_for_tokens(
        self, code: str, redirect_uri: Optional[str] = None
    ) -> OAuthTokenBundle:
        if not self.is_oauth_configured():
            raise SocialPublishError("TikTok client keys are not configured.")

        target_redirect = redirect_uri or settings.TIKTOK_REDIRECT_URI

        async with httpx.AsyncClient(timeout=30.0) as client:
            token_resp = await client.post(
                self.token_url,
                data={
                    "client_key": settings.TIKTOK_CLIENT_KEY,
                    "client_secret": settings.TIKTOK_CLIENT_SECRET,
                    "code": code,
                    "grant_type": "authorization_code",
                    "redirect_uri": target_redirect,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )

            # Fallback to standard URL if sandbox URL 404s/fails
            if token_resp.status_code != 200 and self.is_sandbox:
                token_resp = await client.post(
                    "https://open.tiktokapis.com/v2/oauth/token/",
                    data={
                        "client_key": settings.TIKTOK_CLIENT_KEY,
                        "client_secret": settings.TIKTOK_CLIENT_SECRET,
                        "code": code,
                        "grant_type": "authorization_code",
                        "redirect_uri": target_redirect,
                    },
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )

            if token_resp.status_code != 200:
                logger.error("TikTok token exchange failed: %s %s", token_resp.status_code, token_resp.text)
                raise SocialPublishError(f"TikTok token exchange rejected ({token_resp.status_code}): {token_resp.text}")

            payload = token_resp.json()
            data = payload.get("data") if isinstance(payload.get("data"), dict) else payload

            access_token = data.get("access_token")
            if not access_token:
                err_msg = payload.get("error_description") or payload.get("message") or "Missing access_token in response"
                raise SocialPublishError(f"Failed to obtain TikTok access token: {err_msg}")

            refresh_token = data.get("refresh_token")
            expires_in = data.get("expires_in", 86400)
            open_id = data.get("open_id") or "tiktok_creator"
            scopes = str(data.get("scope", "")).split(",")

            # Fetch creator profile info
            account_name = f"TikTok Creator ({open_id[:6]})"
            account_handle = f"@{open_id[:8]}"
            avatar_url = None

            try:
                user_resp = await client.get(
                    f"{self.userinfo_url}?fields=open_id,union_id,avatar_url,display_name,username",
                    headers={"Authorization": f"Bearer {access_token}"},
                )
                if user_resp.status_code == 200:
                    u_json = user_resp.json()
                    u_data = u_json.get("data", {}).get("user", {})
                    if u_data.get("display_name"):
                        account_name = u_data["display_name"]
                    if u_data.get("username"):
                        account_handle = f"@{u_data['username'].lstrip('@')}"
                    elif u_data.get("display_name"):
                        account_handle = f"@{u_data['display_name'].lower().replace(' ', '')}"
                    if u_data.get("avatar_url"):
                        avatar_url = u_data["avatar_url"]
            except Exception as e:
                logger.warning("Could not fetch TikTok user details: %s", e)

            return OAuthTokenBundle(
                access_token=access_token,
                refresh_token=refresh_token,
                expires_in=expires_in,
                platform_account_id=str(open_id),
                account_name=account_name,
                account_handle=account_handle,
                profile_picture_url=avatar_url,
                scopes=[s.strip() for s in scopes if s.strip()],
            )

    async def refresh_access_token(self, refresh_token: str) -> OAuthTokenBundle:
        async with httpx.AsyncClient(timeout=25.0) as client:
            resp = await client.post(
                self.OAUTH_TOKEN_URL,
                data={
                    "client_key": settings.TIKTOK_CLIENT_KEY,
                    "client_secret": settings.TIKTOK_CLIENT_SECRET,
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            if resp.status_code != 200:
                raise SocialPublishError(f"TikTok token refresh failed: {resp.text}")

            payload = resp.json()
            data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
            return OAuthTokenBundle(
                access_token=data["access_token"],
                refresh_token=data.get("refresh_token", refresh_token),
                expires_in=data.get("expires_in", 86400),
                platform_account_id="tiktok_user",
                account_name="TikTok Account",
            )

    def validate_content(self, text: str, media: Optional[Dict[str, Any]] = None) -> None:
        if not text or not text.strip():
            raise SocialPublishError("TikTok caption cannot be empty.")
        if len(text) > 2200:
            raise SocialPublishError(f"TikTok caption exceeds 2,200 character limit (length: {len(text)}).")
        if not media or not media.get("url"):
            raise SocialPublishError("TikTok requires an attached video file (.mp4 or .mov).")
        if media.get("type") != "video":
            raise SocialPublishError("TikTok requires a video asset. Images are not supported for video broadcast.")

    async def publish(
        self,
        account: SocialAccountModel,
        access_token: str,
        text: str,
        media: Optional[Dict[str, Any]] = None,
    ) -> PlatformPublishResult:
        self.validate_content(text, media)

        video_url = (media or {}).get("url")
        if not video_url:
            raise SocialPublishError("Missing valid public video URL for TikTok publish.")

        if account.is_sandbox:
            sandbox_id = f"v_pub_sandbox_{int(datetime.now(timezone.utc).timestamp())}"
            return PlatformPublishResult(
                platform=self.platform,
                success=True,
                remote_post_id=sandbox_id,
                post_url=f"https://www.tiktok.com/@{account.account_handle or 'creator'}/video/{sandbox_id}",
                published_at=datetime.now(timezone.utc),
                is_sandbox=True,
            )

        # Content Posting API v2 Direct Post via PULL_FROM_URL
        post_payload = {
            "post_info": {
                "title": text.strip()[:2200],
                "privacy_level": "PUBLIC_TO_EVERYONE",
                "disable_duet": False,
                "disable_stitch": False,
                "disable_comment": False,
                "video_cover_timestamp_ms": 1000,
            },
            "source_info": {
                "source": "PULL_FROM_URL",
                "video_url": video_url,
            },
        }

        try:
            async with httpx.AsyncClient(timeout=45.0) as client:
                res = await client.post(
                    self.video_init_url,
                    json=post_payload,
                    headers={
                        "Authorization": f"Bearer {access_token}",
                        "Content-Type": "application/json; charset=UTF-8",
                    },
                )

                if res.status_code in (200, 201):
                    res_json = res.json()
                    data = res_json.get("data", {})
                    publish_id = data.get("publish_id") or f"tiktok_{int(datetime.now(timezone.utc).timestamp())}"
                    clean_handle = (account.account_handle or account.account_name or "creator").lstrip("@")
                    post_url = f"https://www.tiktok.com/@{clean_handle}"

                    return PlatformPublishResult(
                        platform=self.platform,
                        success=True,
                        remote_post_id=str(publish_id),
                        post_url=post_url,
                        published_at=datetime.now(timezone.utc),
                        is_sandbox=False,
                    )
                else:
                    error_text = res.text
                    logger.error("TikTok publish error (%s): %s", res.status_code, error_text)
                    raise SocialPublishError(f"TikTok publishing rejected ({res.status_code}): {error_text}")

        except SocialPublishError:
            raise
        except Exception as exc:
            logger.exception("Failed to publish video to TikTok: %s", exc)
            raise SocialPublishError(f"TikTok network/dispatch failure: {str(exc)}")

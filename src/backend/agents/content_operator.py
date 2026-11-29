import os
import json
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import List, Optional, Dict, Any
import httpx
from bs4 import BeautifulSoup
from google import genai
from google.genai import types
from backend.core.config import settings
from backend.core.security import token_cipher
from backend.models.post import PostModel
from backend.models.social_account import SocialPlatform
from backend.schemas.content import (
    ContentGenerationRequest,
    GeneratedContentPlan,
    LinkedInPostVariant,
    XPostVariant,
    InstagramPostVariant,
    CopilotChatRequest,
    CopilotChatResponse,
    PostStatus,
)

logger = logging.getLogger(__name__)


def clean_text_formatting(text: str) -> str:
    if not text:
        return ""
    # Unescape literal backslashes like \n or \r\n
    cleaned = text.replace("\\r\\n", "\n").replace("\\n", "\n")
    # Clean markdown headers: convert "### Header" to clean section titles (strip hashtags)
    cleaned = re.sub(r"^\s*#{1,6}\s*(.+?)$", r"\1", cleaned, flags=re.MULTILINE)
    # Remove markdown horizontal dividers (---, ***, ___)
    cleaned = re.sub(r"^\s*[-*_]{3,}\s*$", r"", cleaned, flags=re.MULTILINE)
    # Replace markdown bullet asterisks e.g. "* **Title:**" or "* Bullet" with Unicode bullet "• "
    cleaned = re.sub(r"^\s*[*•-]\s+\*\*(.*?)\*\*:\s*", r"• \1: ", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"^\s*[*•-]\s+", r"• ", cleaned, flags=re.MULTILINE)
    # Strip remaining bold/italic asterisks that clutter native mobile text
    cleaned = re.sub(r"\*\*(.*?)\*\*", r"\1", cleaned)
    cleaned = re.sub(r"\*(.*?)\*", r"\1", cleaned)
    # Collapse 3+ consecutive newlines into 2
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def clean_hashtag_list(raw_tags: list) -> list:
    cleaned = []
    for tag in raw_tags or []:
        for part in re.split(r"[,;'\"]+", str(tag)):
            p_clean = part.strip().strip("'\"#")
            if p_clean and re.match(r"^[A-Za-z0-9_]+$", p_clean):
                cleaned.append(f"#{p_clean}")
    return list(dict.fromkeys(cleaned))


async def scrape_webpage_content(raw_url: str) -> Dict[str, Any]:
    """
    Real-time webpage scraper that extracts human-readable text,
    page title, meta descriptions, and architectural cues from any live website.
    Uses Firecrawl API as primary headless engine (full JS/SPA rendering),
    with async httpx + BeautifulSoup4 as automatic zero-dependency fallback.
    """
    url = raw_url.strip()
    if not url.startswith("http://") and not url.startswith("https://"):
        url = f"https://{url}"

    # 1. Firecrawl Headless Browser Engine (Primary)
    firecrawl_key = settings.FIRECRAWL_API_KEY or os.getenv("FIRECRAWL_API_KEY")
    if firecrawl_key:
        try:
            fc_headers = {
                "Authorization": f"Bearer {firecrawl_key}",
                "Content-Type": "application/json",
            }
            fc_payload = {
                "url": url,
                "formats": ["markdown", "screenshot"],
            }
            async with httpx.AsyncClient(timeout=20.0) as client:
                fc_resp = await client.post(
                    "https://api.firecrawl.dev/v1/scrape",
                    json=fc_payload,
                    headers=fc_headers,
                )
                if fc_resp.status_code == 200:
                    fc_data = fc_resp.json()
                    if fc_data.get("success") and fc_data.get("data"):
                        d = fc_data["data"]
                        md_text = d.get("markdown", "")[:8000]
                        metadata = d.get("metadata", {}) or {}
                        title = metadata.get("title") or metadata.get("og:title") or ""
                        desc = metadata.get("description") or metadata.get("og:description") or ""
                        preview_img = (
                            d.get("screenshot")
                            or metadata.get("og:image")
                            or metadata.get("image")
                            or f"https://s0.wp.com/mshots/v1/{url}?w=900"
                        )
                        return {
                            "status": "success",
                            "engine": "firecrawl",
                            "target_url": url,
                            "page_title": title,
                            "meta_description": desc,
                            "preview_image_url": preview_img,
                            "extracted_content": md_text,
                        }
        except Exception as fc_err:
            logger.warning("Firecrawl scrape attempt failed (%s), falling back to native scraper", fc_err)

    # 2. Native httpx + BeautifulSoup fallback
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 DispatchAgent/2.0"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=14.0) as client:
            resp = await client.get(url, headers=headers)
            soup = BeautifulSoup(resp.text, "html.parser")

            og_img_tag = soup.find("meta", attrs={"property": "og:image"}) or soup.find(
                "meta", attrs={"name": "twitter:image"}
            )
            og_img = og_img_tag["content"].strip() if og_img_tag and og_img_tag.get("content") else ""
            preview_img = og_img if og_img else f"https://s0.wp.com/mshots/v1/{url}?w=900"

            for tag in soup(["script", "style", "noscript", "svg", "iframe", "footer", "form"]):
                tag.decompose()

            title = soup.title.string.strip() if soup.title and soup.title.string else ""
            meta_desc = ""
            meta_tag = soup.find("meta", attrs={"name": "description"}) or soup.find(
                "meta", attrs={"property": "og:description"}
            )
            if meta_tag and meta_tag.get("content"):
                meta_desc = meta_tag["content"].strip()

            headings = [h.get_text(strip=True) for h in soup.find_all(["h1", "h2", "h3"])[:12]]
            body_text = " ".join(soup.stripped_strings)[:6000]

            return {
                "status": "success",
                "engine": "native_soup",
                "target_url": str(resp.url),
                "http_status": resp.status_code,
                "page_title": title,
                "meta_description": meta_desc,
                "preview_image_url": preview_img,
                "key_headings": headings,
                "extracted_content": body_text,
            }
    except Exception as exc:
        logger.warning("Scraping failed for %s: %s", url, exc)
        return {
            "status": "error",
            "target_url": url,
            "error_detail": str(exc),
        }


async def search_web_trends(query: str, limit: int = 5) -> Dict[str, Any]:
    """
    Live web discovery & trend intelligence engine.
    Uses Firecrawl /v1/search as primary engine (with markdown excerpts),
    and falls back to DuckDuckGo HTML search so live trend discovery always works.
    """
    clean_query = (query or "").strip()
    if not clean_query:
        return {"status": "error", "error_detail": "Empty search query"}

    bounded_limit = max(1, min(int(limit or 5), 8))

    # 1. Primary Engine: Firecrawl Search API
    firecrawl_key = settings.FIRECRAWL_API_KEY or os.getenv("FIRECRAWL_API_KEY")
    if firecrawl_key:
        try:
            fc_headers = {
                "Authorization": f"Bearer {firecrawl_key}",
                "Content-Type": "application/json",
            }
            fc_payload = {
                "query": clean_query,
                "limit": bounded_limit,
                "scrapeOptions": {"formats": ["markdown"]},
            }
            async with httpx.AsyncClient(timeout=22.0) as client:
                fc_resp = await client.post(
                    "https://api.firecrawl.dev/v1/search",
                    json=fc_payload,
                    headers=fc_headers,
                )
                if fc_resp.status_code == 200:
                    fc_data = fc_resp.json()
                    if fc_data.get("success") and fc_data.get("data"):
                        results = []
                        for item in fc_data["data"][:bounded_limit]:
                            results.append({
                                "title": item.get("title") or "",
                                "url": item.get("url") or "",
                                "description": item.get("description") or "",
                                "excerpt": (item.get("markdown") or "")[:1200],
                            })
                        return {
                            "status": "success",
                            "engine": "firecrawl_search",
                            "query": clean_query,
                            "total_results": len(results),
                            "results": results,
                        }
                else:
                    logger.warning("Firecrawl search returned %s: %s", fc_resp.status_code, fc_resp.text[:200])
        except Exception as fc_err:
            logger.warning("Firecrawl search failed (%s), falling back to web search", fc_err)

    # 2. Fallback Engine: DuckDuckGo HTML search
    try:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            ),
        }
        async with httpx.AsyncClient(follow_redirects=True, timeout=14.0) as client:
            resp = await client.post(
                "https://html.duckduckgo.com/html/",
                data={"q": clean_query},
                headers=headers,
            )
            soup = BeautifulSoup(resp.text, "html.parser")
            results = []
            for res in soup.select(".result")[:bounded_limit]:
                a_tag = res.select_one(".result__a")
                snip_tag = res.select_one(".result__snippet")
                if a_tag:
                    results.append({
                        "title": a_tag.get_text(strip=True),
                        "url": a_tag.get("href", ""),
                        "description": snip_tag.get_text(strip=True) if snip_tag else "",
                    })
            return {
                "status": "success",
                "engine": "duckduckgo_fallback",
                "query": clean_query,
                "total_results": len(results),
                "results": results,
            }
    except Exception as exc:
        logger.warning("Web trend search failed for '%s': %s", clean_query, exc)
        return {
            "status": "error",
            "query": clean_query,
            "error_detail": str(exc),
        }


class ContentOperatorAgent:
    """
    Dispatch Autonomous Content & Social Operator Agent:
    Capable of active tool calling, multi-turn reasoning, live webpage inspection,
    platform database analytics, and platform-native post dispatch.
    """

    def __init__(self):
        api_key = settings.GEMINI_API_KEY or os.getenv("GEMINI_API_KEY")
        self.client = genai.Client(api_key=api_key) if api_key else None

    async def execute(
        self,
        request: ContentGenerationRequest,
        brand_voice_prompt: str = None,
    ) -> GeneratedContentPlan:
        if not self.client:
            raise RuntimeError("Gemini AI client is not configured or API key is missing.")
        return await self._generate_with_llm(request, brand_voice_prompt)

    @staticmethod
    def _build_copilot_tools() -> List[types.Tool]:
        return [
            types.Tool(
                function_declarations=[
                    types.FunctionDeclaration(
                        name="search_web_trends",
                        description=(
                            "Search the live web for trending posts, viral discussions, news, and real-time insights "
                            "in any niche or topic using Firecrawl Search. ALWAYS call this tool when the user asks "
                            "about trending posts, what is happening right now, news, industry discussions, or research."
                        ),
                        parameters=types.Schema(
                            type="OBJECT",
                            properties={
                                "query": types.Schema(
                                    type="STRING",
                                    description="Targeted search query (e.g., 'trending AI agent posts LinkedIn 2026' or 'React Native performance')",
                                ),
                                "limit": types.Schema(
                                    type="INTEGER",
                                    description="Number of results to fetch (1 to 8, default 5).",
                                ),
                            },
                            required=["query"],
                        ),
                    ),
                    types.FunctionDeclaration(
                        name="browse_website",
                        description=(
                            "Deep-scrape and read the real live content of a specific website or public URL "
                            "(e.g. articles found via search_web_trends, personal portfolios, GitHub repos, docs). "
                            "ALWAYS call this whenever the user provides a URL/domain or when you want full context from a search result URL."
                        ),
                        parameters=types.Schema(
                            type="OBJECT",
                            properties={
                                "url": types.Schema(
                                    type="STRING",
                                    description="The target URL or domain name.",
                                ),
                            },
                            required=["url"],
                        ),
                    ),
                    types.FunctionDeclaration(
                        name="get_connected_accounts_info",
                        description=(
                            "Retrieve the user's connected social media accounts (LinkedIn, X, Instagram, YouTube), "
                            "handles, and active readiness status from Dispatch."
                        ),
                        parameters=types.Schema(type="OBJECT", properties={}),
                    ),
                    types.FunctionDeclaration(
                        name="get_user_brand_context",
                        description=(
                            "Retrieve the user's verified brand profile, headline, bio, niche, skills, and social handles."
                        ),
                        parameters=types.Schema(type="OBJECT", properties={}),
                    ),
                    types.FunctionDeclaration(
                        name="get_user_recent_posts",
                        description=(
                            "Retrieve the user's recently published, scheduled, or draft posts and engagement metrics "
                            "(post IDs, likes, comments, statuses) from Dispatch."
                        ),
                        parameters=types.Schema(type="OBJECT", properties={}),
                    ),
                    types.FunctionDeclaration(
                        name="get_post_comments",
                        description=(
                            "Fetch real audience comments on a specific post (or the user's latest published post if post_id is omitted), "
                            "including syncing live LinkedIn comments when connected."
                        ),
                        parameters=types.Schema(
                            type="OBJECT",
                            properties={
                                "post_id": types.Schema(
                                    type="STRING",
                                    description="Optional UUID of the post. Omit to inspect the most recent published post.",
                                ),
                            },
                        ),
                    ),
                    types.FunctionDeclaration(
                        name="reply_to_comment",
                        description=(
                            "Autonomously post a reply to an audience comment on a user's post (persists in Dispatch and "
                            "dispatches live to LinkedIn if published there). Invoke when the user asks you to reply to a comment."
                        ),
                        parameters=types.Schema(
                            type="OBJECT",
                            properties={
                                "post_id": types.Schema(
                                    type="STRING",
                                    description="UUID of the post containing the comment.",
                                ),
                                "comment_id": types.Schema(
                                    type="STRING",
                                    description="ID of the comment to reply to.",
                                ),
                                "reply_text": types.Schema(
                                    type="STRING",
                                    description="The reply message written in the user's brand voice.",
                                ),
                            },
                            required=["post_id", "comment_id", "reply_text"],
                        ),
                    ),
                    types.FunctionDeclaration(
                        name="draft_post_plan",
                        description=(
                            "Synthesize multi-platform post variants (LinkedIn, X, Instagram) into an interactive preview card. "
                            "Invoke ONLY when the user wants to draft/write/compose posts for review without immediately publishing."
                        ),
                        parameters=types.Schema(
                            type="OBJECT",
                            properties={
                                "topic_or_draft": types.Schema(
                                    type="STRING",
                                    description="The core topic, researched insight, or draft to turn into social posts.",
                                ),
                                "angle": types.Schema(
                                    type="STRING",
                                    description="Optional strategic angle or tone.",
                                ),
                            },
                            required=["topic_or_draft"],
                        ),
                    ),
                    types.FunctionDeclaration(
                        name="publish_post_to_social",
                        description=(
                            "Autonomously publish a post LIVE to one or more connected social platforms "
                            "('linkedin', 'x', 'instagram', 'youtube'). Invoke ONLY when the user explicitly commands "
                            "you to post, publish, auto-post, or dispatch."
                        ),
                        parameters=types.Schema(
                            type="OBJECT",
                            properties={
                                "platforms": types.Schema(
                                    type="ARRAY",
                                    items=types.Schema(type="STRING"),
                                    description="List of target platforms: e.g. ['linkedin'], ['linkedin', 'x'], ['youtube'], ['instagram'].",
                                ),
                                "content": types.Schema(
                                    type="STRING",
                                    description="The complete, polished post copy (for YouTube, used as video title/description).",
                                ),
                                "hashtags": types.Schema(
                                    type="ARRAY",
                                    items=types.Schema(type="STRING"),
                                    description="Optional list of relevant hashtags.",
                                ),
                            },
                            required=["platforms", "content"],
                        ),
                    ),
                    types.FunctionDeclaration(
                        name="schedule_post",
                        description=(
                            "Schedule a post for future autonomous publication at a specific ISO-8601 date/time."
                        ),
                        parameters=types.Schema(
                            type="OBJECT",
                            properties={
                                "platforms": types.Schema(
                                    type="ARRAY",
                                    items=types.Schema(type="STRING"),
                                    description="Target platforms: e.g. ['linkedin', 'x'].",
                                ),
                                "content": types.Schema(
                                    type="STRING",
                                    description="The complete post copy to schedule.",
                                ),
                                "publish_at_iso": types.Schema(
                                    type="STRING",
                                    description="ISO-8601 UTC or offset timestamp, e.g. '2026-11-30T09:00:00Z'.",
                                ),
                                "hashtags": types.Schema(
                                    type="ARRAY",
                                    items=types.Schema(type="STRING"),
                                    description="Optional hashtags.",
                                ),
                            },
                            required=["platforms", "content", "publish_at_iso"],
                        ),
                    ),
                ]
            )
        ]

    @staticmethod
    def _build_media_payload(media_url: Optional[str]) -> Optional[Dict[str, Any]]:
        if not media_url:
            return None
        is_video = any(
            ext in media_url.lower()
            for ext in (".mp4", ".mov", ".m4v", ".webm", "stream.mux.com")
        )
        return {
            "type": "video" if is_video else "image",
            "url": media_url,
            "provider": "mux" if "mux.com" in media_url else "dispatch_storage",
        }

    @staticmethod
    def _normalize_platforms(raw_platforms: Any) -> List[SocialPlatform]:
        if isinstance(raw_platforms, str):
            raw_platforms = [raw_platforms]
        valid: List[SocialPlatform] = []
        for p in raw_platforms or []:
            key = str(p).strip().lower()
            if key in ("twitter", "x"):
                key = "x"
            try:
                plat = SocialPlatform(key)
                if plat not in valid:
                    valid.append(plat)
            except ValueError:
                continue
        return valid

    async def _exec_publish_post(
        self,
        *,
        uow: Any,
        user_id: Optional[uuid.UUID],
        publishing_service: Any,
        request: CopilotChatRequest,
        fn_args: Dict[str, Any],
    ) -> Dict[str, Any]:
        if not uow or not user_id or not publishing_service:
            return {"status": "error", "error": "Publishing service or user session unavailable."}

        raw_plats = fn_args.get("platforms") or ([fn_args["platform"]] if fn_args.get("platform") else ["linkedin"])
        target_platforms = self._normalize_platforms(raw_plats)
        if not target_platforms:
            return {"status": "error", "error": "No valid platforms specified (use linkedin, x, instagram, or youtube)."}

        content = clean_text_formatting(fn_args.get("content") or "")
        hashtags = clean_hashtag_list(fn_args.get("hashtags") or [])
        if not content:
            return {"status": "error", "error": "Post content cannot be empty."}

        media_payload = self._build_media_payload(request.media_url)
        plat_values = {p.value for p in target_platforms}

        new_post = PostModel(
            user_id=user_id,
            workspace=request.workspace.value if request.workspace else "content",
            original_prompt=content,
            status=PostStatus.DRAFT.value,
            linkedin_variant={"formatted_text": content, "hashtags": hashtags} if "linkedin" in plat_values else None,
            x_variant={"formatted_text": content[:280], "hashtags": hashtags[:2]} if "x" in plat_values else None,
            instagram_variant={"formatted_text": content, "hashtags": hashtags} if "instagram" in plat_values else None,
            media=media_payload,
            metadata_info={"created_via": "autonomous_copilot"},
        )

        final_status, results = await publishing_service.publish_post(
            uow=uow,
            user_id=user_id,
            post=new_post,
            target_platforms=target_platforms,
        )

        new_post.status = final_status.value
        new_post.publish_results = results
        if final_status in (PostStatus.PUBLISHED, PostStatus.PARTIALLY_PUBLISHED):
            new_post.published_at = datetime.now(timezone.utc)

        await uow.posts.create(new_post)
        await uow.commit()

        succeeded = [k for k, v in results.items() if v.get("success")]
        first_url = next((v.get("remote_url") or v.get("post_url") for v in results.values() if v.get("success")), None)

        return {
            "status": final_status.value,
            "post_id": str(new_post.id),
            "succeeded_platforms": succeeded,
            "first_url": first_url,
            "results": results,
        }

    async def _exec_schedule_post(
        self,
        *,
        uow: Any,
        user_id: Optional[uuid.UUID],
        request: CopilotChatRequest,
        fn_args: Dict[str, Any],
    ) -> Dict[str, Any]:
        if not uow or not user_id:
            return {"status": "error", "error": "Database session unavailable."}

        target_platforms = self._normalize_platforms(fn_args.get("platforms") or ["linkedin"])
        content = clean_text_formatting(fn_args.get("content") or "")
        hashtags = clean_hashtag_list(fn_args.get("hashtags") or [])
        publish_at_iso = (fn_args.get("publish_at_iso") or "").strip()

        if not content or not publish_at_iso:
            return {"status": "error", "error": "Both content and publish_at_iso are required."}

        try:
            scheduled_dt = datetime.fromisoformat(publish_at_iso.replace("Z", "+00:00"))
            if scheduled_dt.tzinfo is None:
                scheduled_dt = scheduled_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return {"status": "error", "error": f"Invalid ISO timestamp: {publish_at_iso}"}

        plat_values = {p.value for p in target_platforms}
        new_post = PostModel(
            user_id=user_id,
            workspace=request.workspace.value if request.workspace else "content",
            original_prompt=content,
            status=PostStatus.SCHEDULED.value,
            scheduled_at=scheduled_dt,
            linkedin_variant={"formatted_text": content, "hashtags": hashtags} if "linkedin" in plat_values else None,
            x_variant={"formatted_text": content[:280], "hashtags": hashtags[:2]} if "x" in plat_values else None,
            instagram_variant={"formatted_text": content, "hashtags": hashtags} if "instagram" in plat_values else None,
            media=self._build_media_payload(request.media_url),
            metadata_info={"created_via": "autonomous_copilot", "scheduled_platforms": list(plat_values)},
        )

        # Best-effort ARQ enqueue if Redis is available
        job_id = None
        if settings.REDIS_URL:
            try:
                from arq import create_pool
                from arq.connections import RedisSettings
                pool = await create_pool(RedisSettings.from_dsn(settings.REDIS_URL))
                job = await pool.enqueue_job(
                    "publish_scheduled_post_job",
                    str(new_post.id),
                    content if "linkedin" in plat_values else None,
                    content[:280] if "x" in plat_values else None,
                    request.media_url,
                    _defer_until=scheduled_dt,
                )
                job_id = job.job_id if job else None
                await pool.close()
            except Exception as arq_err:
                logger.warning("ARQ enqueue skipped/failed (%s); persisted in PostgreSQL.", arq_err)

        new_post.job_id = job_id
        await uow.posts.create(new_post)
        await uow.commit()

        return {
            "status": "scheduled",
            "post_id": str(new_post.id),
            "scheduled_at": scheduled_dt.isoformat(),
            "platforms": list(plat_values),
            "arq_job_id": job_id,
        }

    async def _exec_get_comments(
        self,
        *,
        uow: Any,
        user_id: Optional[uuid.UUID],
        fn_args: Dict[str, Any],
    ) -> Dict[str, Any]:
        if not uow or not user_id:
            return {"status": "error", "error": "Database session unavailable."}

        post = None
        raw_post_id = fn_args.get("post_id")
        if raw_post_id:
            try:
                post = await uow.posts.get_by_user_and_id(uuid.UUID(str(raw_post_id)), user_id)
            except ValueError:
                return {"status": "error", "error": "Invalid post_id UUID."}
        else:
            posts = await uow.posts.get_user_posts(user_id)
            post = next((p for p in (posts or []) if p.status in ("published", "partially_published")), None) or (posts[0] if posts else None)

        if not post:
            return {"status": "error", "error": "No posts found for this user."}

        meta = dict(post.metadata_info or {})
        comments_data = list(meta.get("audience_comments", []))

        # Sync live LinkedIn comments if applicable
        remote_post_id = meta.get("remote_post_id") or (post.publish_results or {}).get("linkedin", {}).get("remote_post_id")
        if remote_post_id:
            try:
                li_acc = await uow.social_accounts.get_by_user_and_platform(user_id, "linkedin")
                if li_acc and li_acc.encrypted_access_token:
                    access_token = token_cipher.decrypt(li_acc.encrypted_access_token)
                    from backend.tools.publishers.linkedin import LinkedInPublisher
                    live_comments = await LinkedInPublisher().fetch_comments(access_token, str(remote_post_id))
                    if live_comments:
                        existing_ids = {c.get("id") for c in comments_data}
                        for lc in live_comments:
                            if lc.get("id") not in existing_ids:
                                comments_data.append(lc)
                        meta["audience_comments"] = comments_data
                        meta["comments_count"] = len(comments_data)
                        post.metadata_info = meta
                        await uow.commit()
            except Exception as sync_err:
                logger.warning("Agent comment sync failed: %s", sync_err)

        return {
            "status": "success",
            "post_id": str(post.id),
            "total_comments": len(comments_data),
            "comments": comments_data[:20],
        }

    async def _exec_reply_comment(
        self,
        *,
        uow: Any,
        user_id: Optional[uuid.UUID],
        user_name: str,
        fn_args: Dict[str, Any],
    ) -> Dict[str, Any]:
        if not uow or not user_id:
            return {"status": "error", "error": "Database session unavailable."}

        raw_post_id = fn_args.get("post_id")
        comment_id = (fn_args.get("comment_id") or "").strip()
        reply_text = clean_text_formatting(fn_args.get("reply_text") or "")

        if not raw_post_id or not comment_id or not reply_text:
            return {"status": "error", "error": "post_id, comment_id, and reply_text are required."}

        try:
            post = await uow.posts.get_by_user_and_id(uuid.UUID(str(raw_post_id)), user_id)
        except ValueError:
            return {"status": "error", "error": "Invalid post_id UUID."}

        if not post:
            return {"status": "error", "error": "Post not found."}

        meta = dict(post.metadata_info or {})
        comments_list = list(meta.get("audience_comments", []))
        target_comment = next((c for c in comments_list if c.get("id") == comment_id), None)
        if not target_comment:
            return {"status": "error", "error": f"Comment {comment_id} not found on post."}

        new_reply = {
            "id": f"r_{uuid.uuid4().hex[:8]}",
            "author_name": user_name or "Creator",
            "author_handle": "you",
            "text": reply_text,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "likes": 0,
            "is_liked": False,
        }
        target_comment.setdefault("replies", []).append(new_reply)
        meta["audience_comments"] = comments_list
        meta["comments_count"] = meta.get("comments_count", 0) + 1
        post.metadata_info = meta
        await uow.commit()

        # Dispatch live to LinkedIn if applicable
        live_dispatched = False
        remote_post_id = meta.get("remote_post_id") or (post.publish_results or {}).get("linkedin", {}).get("remote_post_id")
        if remote_post_id:
            try:
                li_acc = await uow.social_accounts.get_by_user_and_platform(user_id, "linkedin")
                if li_acc and li_acc.encrypted_access_token:
                    access_token = token_cipher.decrypt(li_acc.encrypted_access_token)
                    from backend.tools.publishers.linkedin import LinkedInPublisher
                    parent_urn = comment_id if "urn:li:" in comment_id else None
                    await LinkedInPublisher().create_comment(
                        access_token=access_token,
                        post_urn=str(remote_post_id),
                        text=reply_text,
                        parent_comment_urn=parent_urn,
                    )
                    live_dispatched = True
            except Exception as li_err:
                logger.warning("Agent live LinkedIn reply failed: %s", li_err)

        return {
            "status": "success",
            "reply_id": new_reply["id"],
            "live_dispatched": live_dispatched,
            "reply_text": reply_text,
        }

    async def chat(
        self,
        request: CopilotChatRequest,
        brand_voice_prompt: str = None,
        connected_profiles_info: list = None,
        user_context: dict = None,
        recent_posts_info: list = None,
        uow: Any = None,
        user_id: Optional[uuid.UUID] = None,
        publishing_service: Any = None,
    ) -> CopilotChatResponse:
        user_msg = request.message.strip()

        # Build live connected profiles summary
        profiles_desc = []
        for p in (connected_profiles_info or []):
            plat = p.get("platform", "").capitalize()
            name = p.get("account_name", "Creator")
            handle = p.get("account_handle", "—")
            active = "Active & Ready" if p.get("is_active") else "Inactive"
            profiles_desc.append(f"• {plat}: {name} ({handle}) — [{active}]")
        profiles_str = (
            "\n".join(profiles_desc) if profiles_desc else "No connected accounts found."
        )

        user_name = (user_context or {}).get("name") or "Creator"
        user_niche = (user_context or {}).get("niche") or "Fullstack Engineering & AI Automation"
        tools = self._build_copilot_tools()

        headline = (user_context or {}).get("headline") or ""
        about_summary = (user_context or {}).get("about") or ""
        skills_str = ", ".join((user_context or {}).get("skills") or [])
        company = (user_context or {}).get("current_company") or ""
        edu = (user_context or {}).get("education") or ""
        li_info = (
            f"{(user_context or {}).get('linkedin_name')} ({(user_context or {}).get('linkedin_handle')})"
            if (user_context or {}).get("linkedin_handle")
            else "Not connected"
        )
        x_info = (
            f"{(user_context or {}).get('x_name')} ({(user_context or {}).get('x_handle')})"
            if (user_context or {}).get("x_handle")
            else "Not connected"
        )

        system_instruction = f"""
You are Dispatch's Autonomous Social Operations Agent for {user_name}.
You are NOT a passive chatbot. NEVER invent, guess, or fabricate trending topics, analytics, URLs, or profile details.

CREATOR IDENTITY & BRAND CONTEXT:
• Name: {user_name}
• Headline: {headline if headline else "Software Engineer & Builder"}
• Roles/Projects: {company if company else "Building high-performance web & mobile systems"}
• Education: {edu if edu else "Engineering & Technology"}
• Verified Niche: {user_niche}
• Core Skills: {skills_str if skills_str else "Software Engineering, AI Systems"}
• Verified LinkedIn: {li_info}
• Verified 𝕏: {x_info}

CONNECTED DISTRIBUTION CHANNELS:
{profiles_str}

STRICT OPERATIONAL RULES:
1. Live Discovery & Research First:
   - If the user asks about trending posts, news, viral topics, competitors, or what is happening online, you MUST call `search_web_trends` first (and `browse_website` on promising URLs for deep context).
   - NEVER draft or publish a social post when the user only asked for research, trends, information, analytics, or comments.
   - If the user provides a URL or domain, ALWAYS call `browse_website` before answering.
2. Workspace & Engagement Tools:
   - Call `get_connected_accounts_info` when checking channel availability before publishing.
   - Call `get_user_recent_posts` when asked about past posts or performance.
   - Call `get_post_comments` when asked about comments or audience feedback; call `reply_to_comment` when asked to reply to a comment.
3. Drafting vs. Autonomous Publishing / Scheduling:
   - Call `draft_post_plan` ONLY when the user wants to draft/compose posts for review.
   - Call `publish_post_to_social` ONLY when the user explicitly commands you to post, publish, auto-post, or dispatch live to LinkedIn, 𝕏, Instagram, or YouTube.
   - Call `schedule_post` ONLY when the user asks to schedule a post for a future date/time.
   - You can chain multiple tools in sequence (e.g. search_web_trends -> browse_website -> publish_post_to_social) in one request.
4. Strict Formatting:
   - NEVER output raw markdown heading hashes (#, ##, ###) or horizontal dividers (---, ***).
   - NEVER clutter text with bold asterisks (**). Use clean capitalized section headers on their own line.
   - Format bulleted points using clean Unicode bullets (•).
"""

        if not self.client:
            return CopilotChatResponse(
                type="advice",
                reply="⚠️ Gemini AI client is not configured. Please check your GEMINI_API_KEY in backend/.env.",
                plan=None,
                suggested_actions=["Check API keys", "Retry"],
            )

        contents: List[types.Content] = []
        for turn in (request.conversation_history or [])[-6:]:
            role = "user" if turn.role == "user" else "model"
            if turn.text and turn.text.strip():
                contents.append(
                    types.Content(
                        role=role,
                        parts=[types.Part.from_text(text=clean_text_formatting(turn.text))],
                    )
                )

        current_parts: List[types.Part] = []
        if request.media_url:
            try:
                async with httpx.AsyncClient(timeout=10.0) as img_client:
                    img_resp = await img_client.get(request.media_url)
                    if img_resp.status_code == 200:
                        ctype = img_resp.headers.get("content-type") or "image/jpeg"
                        if ctype.startswith("image/"):
                            current_parts.append(
                                types.Part.from_bytes(data=img_resp.content, mime_type=ctype)
                            )
            except Exception as img_err:
                logger.warning("Multimodal image fetch failed: %s", img_err)

        current_parts.append(types.Part.from_text(text=user_msg))
        if brand_voice_prompt:
            current_parts.append(
                types.Part.from_text(text=f"[Custom Brand Voice Persona]:\n{brand_voice_prompt}")
            )

        contents.append(types.Content(role="user", parts=current_parts))

        models_to_try = [
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
            "gemini-3.8-flash",
        ]

        last_error = None
        for model_name in models_to_try:
            last_browsed_site: Dict[str, Any] = {}
            generated_plan: Optional[GeneratedContentPlan] = None
            actions_taken: List[str] = []
            auto_dispatched = False
            published_platform: Optional[str] = None
            published_url: Optional[str] = None

            try:
                # Multi-step ReAct Tool Execution Loop (up to 8 autonomous steps)
                for _ in range(8):
                    response = self.client.models.generate_content(
                        model=model_name,
                        contents=contents,
                        config=types.GenerateContentConfig(
                            system_instruction=system_instruction,
                            tools=tools,
                            temperature=0.4,
                        ),
                    )

                    candidate = response.candidates[0] if response.candidates else None
                    if not candidate or not candidate.content:
                        break

                    parts = candidate.content.parts or []
                    contents.append(candidate.content)

                    function_calls = [p.function_call for p in parts if p.function_call]
                    if not function_calls:
                        text_parts = [p.text for p in parts if p.text]
                        reply_text = clean_text_formatting(" ".join(text_parts))

                        if auto_dispatched:
                            actions = ["View published post", "Check engagement", "Draft follow-up"]
                        elif generated_plan:
                            actions = ["⚡ Make Punchier (<280)", "🎯 Stronger Hook", "🚀 Publish to LinkedIn"]
                        elif last_browsed_site or any("search" in a for a in actions_taken):
                            actions = [
                                "Draft a post from these findings",
                                "Turn key takeaways into an 𝕏 thread",
                                "Publish summary to LinkedIn",
                            ]
                        else:
                            actions = [
                                "Find trending posts in my niche",
                                "Draft a high-impact post",
                                "Check my connected accounts",
                            ]

                        return CopilotChatResponse(
                            type="plan" if (generated_plan and not auto_dispatched) else "advice",
                            reply=reply_text,
                            plan=generated_plan if not auto_dispatched else None,
                            suggested_actions=actions,
                            auto_dispatched=auto_dispatched,
                            published_platform=published_platform,
                            published_url=published_url,
                            preview_image_url=last_browsed_site.get("preview_image_url"),
                            preview_url=last_browsed_site.get("preview_url"),
                            preview_title=last_browsed_site.get("preview_title"),
                            actions_taken=actions_taken,
                        )

                    # Execute all tool calls in this turn and return responses together
                    fn_response_parts: List[types.Part] = []
                    for fn in function_calls:
                        fn_name = fn.name
                        fn_args = fn.args or {}
                        logger.info("Dispatch Agent executing tool: %s with args: %s", fn_name, fn_args)
                        actions_taken.append(fn_name)

                        if fn_name == "search_web_trends":
                            tool_result = await search_web_trends(
                                query=fn_args.get("query") or user_msg,
                                limit=fn_args.get("limit") or 5,
                            )
                        elif fn_name == "browse_website":
                            url_to_browse = fn_args.get("url") or user_msg
                            tool_result = await scrape_webpage_content(url_to_browse)
                            if tool_result.get("preview_image_url"):
                                last_browsed_site = {
                                    "preview_image_url": tool_result.get("preview_image_url"),
                                    "preview_url": tool_result.get("target_url") or url_to_browse,
                                    "preview_title": tool_result.get("page_title"),
                                }
                        elif fn_name == "get_connected_accounts_info":
                            tool_result = {
                                "connected_accounts": profiles_desc,
                                "raw_profiles": connected_profiles_info or [],
                            }
                        elif fn_name == "get_user_recent_posts":
                            tool_result = {
                                "recent_posts": recent_posts_info or [],
                                "total_retrieved": len(recent_posts_info or []),
                            }
                        elif fn_name == "get_user_brand_context":
                            tool_result = {
                                "name": user_name,
                                "headline": headline,
                                "company": company,
                                "education": edu,
                                "skills": skills_str,
                                "about": about_summary,
                                "niche": user_niche,
                            }
                        elif fn_name == "get_post_comments":
                            tool_result = await self._exec_get_comments(
                                uow=uow, user_id=user_id, fn_args=fn_args
                            )
                        elif fn_name == "reply_to_comment":
                            tool_result = await self._exec_reply_comment(
                                uow=uow, user_id=user_id, user_name=user_name, fn_args=fn_args
                            )
                        elif fn_name == "draft_post_plan":
                            topic = fn_args.get("topic_or_draft") or user_msg
                            gen_req = ContentGenerationRequest(
                                prompt=f"{topic} (Niche: {user_niche})",
                                workspace=request.workspace,
                            )
                            generated_plan = await self.execute(gen_req, brand_voice_prompt=brand_voice_prompt)
                            tool_result = {
                                "status": "drafted",
                                "intent_summary": generated_plan.intent_summary,
                                "linkedin_preview": generated_plan.linkedin.formatted_text,
                                "x_preview": generated_plan.x.formatted_text,
                                "instagram_preview": generated_plan.instagram.formatted_text,
                            }
                        elif fn_name == "publish_post_to_social":
                            tool_result = await self._exec_publish_post(
                                uow=uow,
                                user_id=user_id,
                                publishing_service=publishing_service,
                                request=request,
                                fn_args=fn_args,
                            )
                            succeeded = tool_result.get("succeeded_platforms") or []
                            if succeeded:
                                auto_dispatched = True
                                published_platform = ", ".join(succeeded)
                                published_url = tool_result.get("first_url")
                        elif fn_name == "schedule_post":
                            tool_result = await self._exec_schedule_post(
                                uow=uow,
                                user_id=user_id,
                                request=request,
                                fn_args=fn_args,
                            )
                        else:
                            tool_result = {"status": "error", "error": f"Unknown tool: {fn_name}"}

                        fn_response_parts.append(
                            types.Part.from_function_response(
                                name=fn_name,
                                response={"result": tool_result},
                            )
                        )

                    contents.append(types.Content(role="user", parts=fn_response_parts))

            except Exception as exc:
                last_error = exc
                logger.warning("Gemini model %s encountered error (%s); trying fallback...", model_name, exc)
                continue

        error_detail = str(last_error) if last_error else "AI models temporarily unavailable"
        logger.error("All Gemini models failed: %s", error_detail)
        return CopilotChatResponse(
            type="advice",
            reply=f"⚠️ Something went wrong while connecting to the AI engine ({error_detail}). Please try again in a few moments.",
            plan=None,
            suggested_actions=["Retry request", "Check system status"],
        )

    async def _generate_with_llm(
        self,
        request: ContentGenerationRequest,
        brand_voice_prompt: str = None,
    ) -> GeneratedContentPlan:
        system_instruction = """
        You are the Dispatch Content Operator Agent for modern AI-driven businesses.
        Your mission is to take user prompts and elevate them into high-performing,
        platform-native social posts.

        Platform Guidelines:
        1. LinkedIn:
           - Professional, storytelling, or educational tone.
           - Hook first line that stops scrolling.
           - Formatted with whitespace and bullet points.
           - Clear call to action to spark meaningful comments.
           - 3 to 5 targeted industry hashtags.

        2. X (Twitter):
           - Punchy, high-signal, zero fluff.
           - Strict limit: must easily fit within 280 characters.
           - 1 to 2 hashtags maximum.

        3. Instagram:
           - Visual-first storytelling caption with conversational hook.
           - Clear call to action inviting saves, shares, or comments.
           - 5 to 8 relevant discoverability hashtags.
           - Practical media guidance describing what image or short video pairs best.

        4. Media Prompt:
           - Synthesize a photorealistic, modern visual prompt suitable for generating an image banner.
        """

        prompt_parts = [
            f"User Intent: {request.prompt}",
            f"Workspace: {request.workspace.value}",
        ]
        if brand_voice_prompt:
            prompt_parts.append(f"\n[Custom Brand Voice Persona Instructions]:\n{brand_voice_prompt}")

        prompt = "\n".join(prompt_parts)

        models_to_try = [
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
            "gemini-3.8-flash",
        ]
        last_error = None
        last_browsed_site: Dict[str, Any] = {}
        for model_name in models_to_try:
            try:
                response = self.client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=system_instruction,
                        response_mime_type="application/json",
                        response_schema=GeneratedContentPlan,
                        temperature=0.7,
                    ),
                )
                data = json.loads(response.text)
                if "linkedin" in data and isinstance(data["linkedin"], dict):
                    li = data["linkedin"]
                    li["headline"] = clean_text_formatting(li.get("headline", ""))
                    li["body"] = clean_text_formatting(li.get("body", ""))
                    li["call_to_action"] = clean_text_formatting(li.get("call_to_action", ""))
                    li["hashtags"] = clean_hashtag_list(li.get("hashtags", []))

                if "x" in data and isinstance(data["x"], dict):
                    x_var = data["x"]
                    x_var["text"] = clean_text_formatting(x_var.get("text", ""))
                    x_var["hashtags"] = clean_hashtag_list(x_var.get("hashtags", []))

                if "instagram" in data and isinstance(data["instagram"], dict):
                    ig = data["instagram"]
                    ig["caption"] = clean_text_formatting(ig.get("caption", ""))
                    ig["call_to_action"] = clean_text_formatting(ig.get("call_to_action", ""))
                    ig["media_guidance"] = clean_text_formatting(ig.get("media_guidance", ""))
                    ig["hashtags"] = clean_hashtag_list(ig.get("hashtags", []))

                return GeneratedContentPlan(**data)
            except Exception as exc:
                last_error = exc
                logger.warning("Gemini model %s failed (%s); trying fallback...", model_name, exc)
                continue

        raise last_error or RuntimeError("All Gemini models failed.")

from enum import Enum
from typing import List, Optional, Literal
from pydantic import BaseModel, Field


class WorkspaceType(str, Enum):
    CONTENT = "content"
    HR = "hr"
    OPERATIONS = "operations"
    SALES = "sales"
    SUPPORT = "support"


class PostStatus(str, Enum):
    DRAFT = "draft"
    SCHEDULED = "scheduled"
    PUBLISHING = "publishing"
    PUBLISHED = "published"
    PARTIALLY_PUBLISHED = "partially_published"
    FAILED = "failed"


class MediaAsset(BaseModel):
    type: Literal["image", "video"]
    url: str
    provider: str = "server"
    public_id: Optional[str] = None
    thumbnail_url: Optional[str] = None


class LinkedInPostVariant(BaseModel):
    headline: str = Field(description="Captivating opening hook for professional readers")
    body: str = Field(description="Insightful, structured post body with takeaways")
    call_to_action: str = Field(description="Engaging question or prompt to drive comments")
    hashtags: List[str] = Field(default_factory=list, description="Targeted professional hashtags")

    @property
    def formatted_text(self) -> str:
        tag_str = " ".join(self.hashtags) if self.hashtags else ""
        return f"{self.headline}\n\n{self.body}\n\n{self.call_to_action}\n\n{tag_str}".strip()


class XPostVariant(BaseModel):
    text: str = Field(description="Concise, punchy copy within 280 characters")
    hashtags: List[str] = Field(default_factory=list, description="1-2 high-engagement tags")

    @property
    def formatted_text(self) -> str:
        tag_str = " ".join(self.hashtags) if self.hashtags else ""
        if tag_str:
            return f"{self.text}\n\n{tag_str}"
        return self.text


class InstagramPostVariant(BaseModel):
    caption: str = Field(description="Engaging visual-first caption optimized for Instagram feeds and reels")
    call_to_action: str = Field(description="Prompt encouraging saves, shares, or comments")
    hashtags: List[str] = Field(default_factory=list, description="5-8 discoverability hashtags")
    media_guidance: str = Field(description="Brief visual composition tip for the accompanying image or reel")

    @property
    def formatted_text(self) -> str:
        tag_str = " ".join(self.hashtags) if self.hashtags else ""
        parts = [self.caption, self.call_to_action]
        if tag_str:
            parts.append(tag_str)
        return "\n\n".join(p for p in parts if p).strip()


class GeneratedContentPlan(BaseModel):
    intent_summary: str = Field(description="Brief analysis of what the user wants to communicate")
    linkedin: LinkedInPostVariant
    x: XPostVariant
    instagram: InstagramPostVariant
    suggested_media_prompt: Optional[str] = Field(
        None, description="Visual prompt for generating an image if user requests AI media"
    )
    rationale: str = Field(description="Why this angle was chosen for maximum engagement")


class ContentGenerationRequest(BaseModel):
    prompt: str = Field(..., min_length=3, description="Natural language prompt describing post goal")
    workspace: WorkspaceType = Field(default=WorkspaceType.CONTENT)
    media: Optional[MediaAsset] = None
    generate_image_prompt: bool = Field(default=False)
    brand_voice_id: Optional[str] = Field(None, description="Optional UUID of a custom Brand Voice Persona (Pro feature)")


class ContentGenerationResponse(BaseModel):
    post_id: str
    plan: GeneratedContentPlan
    media: Optional[MediaAsset] = None
    status: PostStatus


class VoicePostGenerationResponse(BaseModel):
    post_id: str
    transcription: str = Field(description="Clean transcribed speech from the recorded voice memo")
    plan: GeneratedContentPlan
    media: Optional[MediaAsset] = None
    status: PostStatus


class ChatHistoryMessage(BaseModel):
    role: str = Field(description="Message role: 'user' or 'model'")
    text: str = Field(description="Message text content")


class CopilotChatRequest(BaseModel):
    message: str = Field(..., min_length=1, description="User query or command for Dispatch Copilot")
    workspace: WorkspaceType = Field(default=WorkspaceType.CONTENT)
    connected_platforms: List[str] = Field(default_factory=list)
    brand_voice_id: Optional[str] = None
    media_url: Optional[str] = Field(None, description="Optional public URL of image/media to analyze")
    auto_publish: bool = Field(
        default=False,
        description="Whether the user has enabled autonomous publishing without confirmation in Settings",
    )
    conversation_history: List[ChatHistoryMessage] = Field(
        default_factory=list, description="Recent conversation turns for contextual multi-turn reasoning"
    )


class CopilotChatResponse(BaseModel):
    type: Literal["advice", "plan"] = Field(description="Response type: strategic advice or actionable distribution plan")
    reply: str = Field(description="Autonomous executive response or synthesis commentary")
    plan: Optional[GeneratedContentPlan] = Field(None, description="Distribution plan if drafting was requested")
    suggested_actions: List[str] = Field(default_factory=list, description="Interactive quick-action pills")
    auto_dispatched: bool = Field(default=False, description="Whether the post was autonomously published live")
    published_url: Optional[str] = Field(None, description="Direct remote URL of the published post")
    published_platform: Optional[str] = Field(None, description="Platform that was autonomously published to")
    preview_image_url: Optional[str] = Field(None, description="Visual screenshot or banner of scraped website for live validation")
    preview_url: Optional[str] = Field(None, description="Direct target URL of scraped website")
    preview_title: Optional[str] = Field(None, description="Page title of scraped website")
    found_image_url: Optional[str] = Field(None, description="Public image URL found autonomously by the agent for the post")
    actions_taken: List[str] = Field(
        default_factory=list,
        description="Ordered trace of autonomous tool actions executed during this turn",
    )


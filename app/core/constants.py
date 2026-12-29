"""Static domain constants: categories, presets, default prompts and seed models."""

from dataclasses import dataclass
from typing import Final

from app.domain.temporary_preview import ALLOWED_PREVIEW_MIME_TYPES

ADOBE_STOCK_CATEGORIES: Final[dict[str, int]] = {
    "Animals": 1,
    "Buildings and Architecture": 2,
    "Business": 3,
    "Drinks": 4,
    "The Environment": 5,
    "States of Mind": 6,
    "Food": 7,
    "Graphic Resources": 8,
    "Hobbies and Leisure": 9,
    "Industry": 10,
    "Landscape": 11,
    "Lifestyle": 12,
    "People": 13,
    "Plants and Flowers": 14,
    "Culture and Religion": 15,
    "Science": 16,
    "Social Issues": 17,
    "Sports": 18,
    "Technology": 19,
    "Transport": 20,
    "Travel": 21,
}

# Adobe category -> closest Shutterstock category name.
SHUTTERSTOCK_CATEGORY_MAP: Final[dict[str, str]] = {
    "Animals": "Animals/Wildlife",
    "Buildings and Architecture": "Buildings/Landmarks",
    "Business": "Business/Finance",
    "Drinks": "Food and drink",
    "The Environment": "Nature",
    "States of Mind": "People",
    "Food": "Food and drink",
    "Graphic Resources": "Backgrounds/Textures",
    "Hobbies and Leisure": "Sports/Recreation",
    "Industry": "Industrial",
    "Landscape": "Nature",
    "Lifestyle": "People",
    "People": "People",
    "Plants and Flowers": "Nature",
    "Culture and Religion": "Religion",
    "Science": "Science",
    "Social Issues": "People",
    "Sports": "Sports/Recreation",
    "Technology": "Technology",
    "Transport": "Transportation",
    "Travel": "Parks/Outdoor",
}

ALLOWED_MIME_TYPES: Final[frozenset[str]] = ALLOWED_PREVIEW_MIME_TYPES

TIER_ORDER: Final[dict[str, int]] = {"lite": 1, "flash": 2, "pro": 3}
DEFAULT_GEMINI_PROXY_URL: Final[str] = "https://old-dawn-d91c.ekoyuliawan26.workers.dev"
REGISTRATION_CLOSED_MESSAGE: Final[str] = "Registration is not open yet. Please try again later."
TURNSTILE_VERIFY_URL: Final[str] = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
MAX_REGENERATE: Final[int] = 3

GOOGLE_AUTHORIZE_URL: Final[str] = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL: Final[str] = "https://oauth2.googleapis.com/token"
GOOGLE_ISSUERS: Final[tuple[str, str]] = ("https://accounts.google.com", "accounts.google.com")
# What `/login?error=<code>` may say: never text from the address or from Google.
GOOGLE_LOGIN_ERRORS: Final[dict[str, str]] = {
    "canceled": "Sign-in with Google was canceled.",
    "expired": "That sign-in took too long or was opened twice. Try again.",
    "google": "Google could not sign you in. Try again in a moment.",
    "unverified": "Google has not verified this email address. Use your email and password instead.",
    "password_needed": "An account with this email already exists. Sign in with its password.",
    "admin": "Admin accounts sign in with a password.",
    "disabled": "This account is disabled.",
    "too_many": "Too many attempts. Wait a while and try again.",
    "off": "Sign-in with Google is not available right now.",
}
GOOGLE_LINKED_NOTICE: Final[str] = (
    'Your account now uses Google. To use a password again, choose "Forgot password?" on the sign-in page.'
)
# Added when the takeover found Models on in the account's own Connections.
GOOGLE_LINKED_MODELS_OFF_NOTICE: Final[str] = (
    GOOGLE_LINKED_NOTICE
    + " The models in your own AI connections are now off. In API Connections, turn on only the ones you added"
    " yourself."
)
# Shown on the privacy policy and terms of service. Change the date whenever either text changes.
LEGAL_OPERATOR_NAME: Final[str] = "AIdoforyou.com"
LEGAL_CONTACT_EMAIL: Final[str] = "admin@aidoforyou.com"
LEGAL_LAST_UPDATED: Final[str] = "29 December 2026"


@dataclass(frozen=True)
class ProviderPreset:
    slug: str
    name: str
    protocol: str
    base_url: str
    note: str = ""
    default_rpm: int = 10
    is_ai_gateway: bool = False


PROVIDER_PRESETS: Final[dict[str, ProviderPreset]] = {
    "gemini": ProviderPreset(
        "gemini",
        "Google Gemini",
        "gemini_native",
        "https://generativelanguage.googleapis.com",
        "Free tier is rate limited; set a low RPM.",
        5,
    ),
    "9router": ProviderPreset(
        "9router", "9Router", "openai_compatible", "http://localhost:20128/v1",
        "Self-hosted gateway; use the key from its dashboard.", 30, is_ai_gateway=True,
    ),
    "openrouter": ProviderPreset(
        "openrouter", "OpenRouter", "openai_compatible", "https://openrouter.ai/api/v1", "", 20, is_ai_gateway=True
    ),
    "litellm": ProviderPreset(
        "litellm", "LiteLLM", "openai_compatible", "http://localhost:4000/v1",
        "Unified OpenAI-compatible proxy for 100+ LLMs.", 30, is_ai_gateway=True,
    ),
    "openai": ProviderPreset("openai", "OpenAI", "openai_compatible", "https://api.openai.com/v1", "", 30),
    "deepseek": ProviderPreset("deepseek", "DeepSeek", "openai_compatible", "https://api.deepseek.com/v1", "", 30),
    "glm": ProviderPreset("glm", "GLM (Zhipu)", "openai_compatible", "https://open.bigmodel.cn/api/paas/v4", "", 20),
    "anthropic": ProviderPreset("anthropic", "Anthropic", "anthropic_native", "https://api.anthropic.com", "", 20),
    "groq": ProviderPreset("groq", "Groq", "openai_compatible", "https://api.groq.com/openai/v1", "", 20),
    "custom": ProviderPreset(
        "custom", "Custom OpenAI-compatible", "openai_compatible", "", "Any /v1 compatible API.", 10
    ),
}

UI_LABELS: Final[dict[str, dict[str, str]]] = {
    "status": {
        "pending": "Pending",
        "processing": "Processing",
        "completed": "Completed",
        "partial_failure": "Partial Failure",
        "failed": "Failed",
        "canceled": "Canceled",
    },
    "plan": {
        "trial": "Trial",
        "byok_free": "BYOK Free",
        "pro": "Pro",
        "agency": "Agency",
        "admin": "Admin",
    },
    "protocol": {
        "gemini_native": "Google Gemini API",
        "openai_compatible": "OpenAI-Compatible",
        "anthropic_native": "Anthropic Claude API",
    },
    "ledger_reason": {
        "trial_grant": "Trial Grant",
        "generation_reserve": "Batch Reserved",
        "generation_refund": "Auto Refund",
        "reserve": "Reserved",
        "refund": "Refund",
        "admin_adjustment": "Admin Adjustment",
        "purchase": "Plan Credits",
        "plan_allowance": "Plan Allowance",
    },
    "tier": {
        "lite": "Lite",
        "flash": "Flash",
        "pro": "Pro",
    },
    "thinking": {
        "high": "High",
        "low": "Low",
        "none": "Off",
    },
    "input_mode": {
        "media": "Media",
        "text": "Text Concept",
    },
    "content_type": {
        "photos": "Photos",
        "illustrations": "Illustrations",
        "vectors": "Vectors",
        "videos": "Videos",
    },
    "key_source": {
        "platform": "Platform",
        "byok": "BYOK",
    },
}


def format_ui_label(value: str | None, group: str) -> str:
    """Format an internal enum/code string into a clean human-readable UI label."""
    if not value:
        return ""
    raw = str(value).strip()
    mapped = UI_LABELS.get(group, {}).get(raw.lower())
    if mapped is not None:
        return mapped
    return raw.replace("_", " ").title()

def normalize_base_prompt(text: str) -> str:
    """Normalize line endings and surrounding whitespace for built-in prompt comparisons."""
    return text.replace("\r\n", "\n").strip()


# Generic on purpose: this repository is public. The prompts the service really uses live in the database and in
# the private prompts file (`default_prompts`). Never paste their text into code, tests, docs, issues or PRs.
BUILTIN_BASE_PROMPT: Final[str] = """You write Adobe Stock metadata for the attached asset or text concept.

Describe only what is visible or stated. First fill in pre_generation_audit, then output content_type, category,
title and keywords as valid JSON.

- CONTENT TYPE: 'Photos', 'Illustrations', 'Vectors' or 'Videos'.
- CATEGORY: the one category that fits best.
- TITLE: 45 to 150 characters, a plain English phrase.
- KEYWORDS: up to 49, most relevant first, separated by commas.
- Do not use brand names, trademarks or names of real people."""

BUILTIN_PROMPT_MODULES: Final[list[dict[str, str]]] = [
    {
        "slug": "people",
        "title": "People",
        "trigger_condition": "People are visible or described.",
        "content": "Describe their activity respectfully. Do not guess personal attributes.",
    },
    {
        "slug": "places",
        "title": "Places",
        "trigger_condition": "A location is the main subject.",
        "content": "Name the location only when it is certain.",
    },
    {
        "slug": "illustration",
        "title": "Illustrations",
        "trigger_condition": "The asset is not a photograph.",
        "content": "Mention the medium in the title and keywords.",
    },
]

# (provider_slug, model_id, label, tier, priority, supports_video, is_default)
DEFAULT_SEED_MODELS: Final[list[tuple[str, str, str, str, int, bool, bool]]] = [
    ("gemini", "gemini-3.5-flash-lite", "Gemini Lite", "lite", 1, True, False),
    ("gemini", "gemini-3.1-flash-lite", "Gemini 3.1 Lite", "lite", 2, True, False),
    ("gemini", "gemini-4-hydrogen", "Gemini 4 Hydrogen", "flash", 1, True, True),
    ("gemini", "gemini-3.8-flash", "Gemini 3.8 Flash", "flash", 2, True, False),
    ("deepseek", "deepseek-v4.1-flash-1017", "DeepSeek V4.1 Flash", "flash", 3, False, False),
    ("glm", "glm-5.3-flash", "GLM 5.3 Flash", "flash", 4, False, False),
    ("anthropic", "claude-sonnet-5-5", "Claude Sonnet 5.5", "pro", 1, False, False),
    ("gemini", "gemini-4-argon", "Gemini 4 Argon", "pro", 2, True, False),
]

"""Google GenerateContent options for the WeChat final reply."""

STANDARD_LEVELS = ("low", "medium", "high")
FLASH_LEVELS = ("minimal", *STANDARD_LEVELS)
DEEP_LEVELS = (*STANDARD_LEVELS, "xhigh")

THINKING_LEVELS = {
    "gemini-4-carbon": STANDARD_LEVELS,
    "gemini-4-argon": STANDARD_LEVELS,
    "gemini-4-neon": DEEP_LEVELS,
    "gemini-4-hydrogen": DEEP_LEVELS,
    "gemini-3.8-flash": STANDARD_LEVELS,
    "gemini-3.6-flash": FLASH_LEVELS,
    "gemini-3.5-flash-lite": FLASH_LEVELS,
    "gemini-3.1-pro-preview": STANDARD_LEVELS,
    "gemini-3.1-flash-lite": FLASH_LEVELS,
    "gemini-3-flash-preview": FLASH_LEVELS,
    "gemini-3-pro-preview": ("low", "high"),
}

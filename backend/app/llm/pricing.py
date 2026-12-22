"""USD per million tokens (input, output). Checked December 2026; verify before relying on them.

A model that is not listed has no known price and is reported as `None`, never as $0. Set
LLM_PRICE_INPUT_PER_MTOK and LLM_PRICE_OUTPUT_PER_MTOK to price one. Gemini 3.8 Flash is left out on
purpose: its published price was introductory and due to change at the end of 2026.
"""

from app.config import get_settings

PRICES: dict[str, tuple[float, float]] = {
    "claude-fable-5-2": (8.00, 40.00),
    "claude-opus-5-6": (4.00, 20.00),
    "claude-opus-5-5": (4.00, 20.00),
    "claude-opus-4-8": (5.00, 25.00),
    "claude-sonnet-5-6": (2.00, 10.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-sonnet-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),  # prompts up to 100K tokens
    "gpt-4o-mini": (0.15, 0.60),
}


def price_for(model: str) -> tuple[float, float] | None:
    settings = get_settings()
    if settings.llm_price_input_per_mtok is not None and settings.llm_price_output_per_mtok is not None:
        return settings.llm_price_input_per_mtok, settings.llm_price_output_per_mtok
    return PRICES.get(model)


def cost_usd(model: str, input_tokens: int, output_tokens: int) -> float | None:
    price = price_for(model)
    if price is None:
        return None
    return (input_tokens * price[0] + output_tokens * price[1]) / 1_000_000

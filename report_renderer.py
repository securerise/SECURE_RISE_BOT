"""Secure Rise Telegram trading report renderer (exchange-style share card).

Layout: brand lockup, market, status line, large hero figure, label/value rows,
website footer, and the brand emblem at the right.
Pure Pillow rendering; no network calls.
"""
from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import Any, Optional, Sequence

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from report_content import (
    BRAND_COLORS,
    account_label,
    completion_reason_text,
    fmt_dt,
    fmt_int,
    fmt_pct,
    fmt_return_pct,
    fmt_usd,
    fmt_usd_or_disabled,
    market_text,
    martingale_text,
)

ASSETS_DIR = Path(__file__).resolve().parent / "assets"
LOGO_PATH = ASSETS_DIR / "securerise.png"
FONT_PATH = ASSETS_DIR / "fonts" / "Geist-Regular.ttf"

BG = BRAND_COLORS["background"]
GREEN = BRAND_COLORS["green"]
WHITE = BRAND_COLORS["white"]
MUTED = BRAND_COLORS["muted"]
RED = BRAND_COLORS["loss"]
STRIPE = BRAND_COLORS["stripe"]
STARTED = BRAND_COLORS["started"]

WIDTH, HEIGHT = 1080, 1040
LEFT = 50
RIGHT = WIDTH - LEFT
VALUE_X = 300
DASH = "—"

_FONT_CACHE: dict[int, ImageFont.ImageFont] = {}


def _font(size: int) -> ImageFont.ImageFont:
    if size not in _FONT_CACHE:
        try:
            _FONT_CACHE[size] = ImageFont.truetype(str(FONT_PATH), size)
        except Exception:
            try:
                _FONT_CACHE[size] = ImageFont.load_default(size)
            except Exception:
                _FONT_CACHE[size] = ImageFont.load_default()
    return _FONT_CACHE[size]


def _resample():
    return getattr(Image, "Resampling", Image).LANCZOS


def _text_w(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont) -> int:
    try:
        return int(draw.textlength(str(text), font=font))
    except Exception:
        box = draw.textbbox((0, 0), str(text), font=font)
        return box[2] - box[0]


def _fit_font(
    draw: ImageDraw.ImageDraw, text: str, size: int, max_width: int,
    min_size: int = 16,
) -> tuple[ImageFont.ImageFont, int]:
    current = size
    while current > min_size and _text_w(draw, text, _font(current)) > max_width:
        current -= 2
    current = max(current, min_size)
    return _font(current), current


def _ellipsize(
    draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_width: int,
) -> str:
    text = str(text or DASH)
    if _text_w(draw, text, font) <= max_width:
        return text
    while text and _text_w(draw, text + "…", font) > max_width:
        text = text[:-1]
    return text.rstrip() + "…"


def _draw_text(
    draw: ImageDraw.ImageDraw, xy: tuple[int, int], text: str,
    font: ImageFont.ImageFont, fill: str, weight: int = 0,
) -> None:
    draw.text(
        xy, str(text), font=font, fill=fill,
        stroke_width=weight, stroke_fill=fill,
    )


def _load_logo(size: int) -> Optional[Image.Image]:
    try:
        logo = Image.open(LOGO_PATH).convert("RGBA")
    except Exception:
        return None
    logo.thumbnail((size, size), _resample())
    return logo


def _cfg(payload: dict) -> dict:
    value = payload.get("config")
    return value if isinstance(value, dict) else {}


def _session(payload: dict) -> dict:
    value = payload.get("session")
    return value if isinstance(value, dict) else {}


def _results(payload: dict) -> dict:
    value = payload.get("results")
    return value if isinstance(value, dict) else {}


_MARKET_NAMES = {
    "R_10": "Volatility 10 Index",
    "R_25": "Volatility 25 Index",
    "R_50": "Volatility 50 Index",
    "R_75": "Volatility 75 Index",
    "R_100": "Volatility 100 Index",
    "1HZ10V": "Volatility 10 (1s) Index",
    "1HZ25V": "Volatility 25 (1s) Index",
    "1HZ50V": "Volatility 50 (1s) Index",
    "1HZ75V": "Volatility 75 (1s) Index",
    "1HZ100V": "Volatility 100 (1s) Index",
}


def _markets_display(payload: dict) -> str:
    raw = str(market_text(payload) or "Volatility Indices")
    # Keep compatibility if report_content still returns internal symbols.
    for code, name in _MARKET_NAMES.items():
        raw = raw.replace(code, name)
    return raw


def _website_display(payload: dict) -> str:
    site = str(payload.get("website") or "securerise.vercel.app").strip()
    return site.replace("https://", "").replace("http://", "").rstrip("/")


def _net_color(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return WHITE
    return GREEN if number > 0 else RED if number < 0 else WHITE


def _draw_backdrop(image: Image.Image) -> None:
    """Soft vertical light stripes behind the emblem, fading at every edge."""
    w, h = 620, 500
    layer = Image.new("RGB", (w, h), BG)
    draw = ImageDraw.Draw(layer)
    for x in range(10, w, 24):
        draw.rectangle((x, 0, x + 5, h), fill=STRIPE)
    layer = layer.filter(ImageFilter.GaussianBlur(2))
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).ellipse((90, 70, w + 40, h - 60), fill=255)
    mask = mask.filter(ImageFilter.GaussianBlur(70))
    image.paste(layer, (WIDTH - w, 230), mask)


def _draw_emblem(image: Image.Image) -> None:
    """Secure Rise logo with a soft glow, right of the hero figure."""
    logo = _load_logo(270)
    if not logo:
        return
    x, y = 850 - logo.width // 2, 475 - logo.height // 2
    glow = Image.new("L", image.size, 0)
    ImageDraw.Draw(glow).ellipse(
        (x - 20, y - 20, x + logo.width + 20, y + logo.height + 20), fill=80
    )
    glow = glow.filter(ImageFilter.GaussianBlur(45))
    image.paste(Image.new("RGB", image.size, "#BFD4E8"), (0, 0), glow)
    image.paste(logo, (x, y), logo)


def _draw_weighted(
    image: Image.Image, xy: tuple[int, int], text: str, size: int,
    fill: str, weight: float,
) -> None:
    """Text with a fractional-pixel weight: drawn at 4x, then scaled down."""
    scale = 4
    font = _font(size * scale)
    stroke = round(weight * scale)
    probe = ImageDraw.Draw(image)
    box = probe.textbbox((0, 0), text, font=font, stroke_width=stroke)
    w = -(-box[2] // scale) + 2
    h = -(-box[3] // scale) + 2
    mask = Image.new("L", (w * scale, h * scale), 0)
    ImageDraw.Draw(mask).text(
        (0, 0), text, font=font, fill=255, stroke_width=stroke, stroke_fill=255
    )
    image.paste(fill, (xy[0], xy[1], xy[0] + w, xy[1] + h),
                mask.resize((w, h), _resample()))


def _draw_lockup(image: Image.Image) -> None:
    draw = ImageDraw.Draw(image)
    x = LEFT
    logo = _load_logo(70)
    if logo:
        image.paste(logo, (x, 92 - logo.height // 2), logo)
        x += logo.width + 18
    _draw_weighted(image, (x, 75), "SECURE RISE", 34, WHITE, 1.25)


def _render_card(
    payload: dict,
    status: str,
    status_color: str,
    hero: str,
    hero_color: str,
    hero_caption: str,
    rows: Sequence[tuple[str, str, str]],
) -> bytes:
    image = Image.new("RGB", (WIDTH, HEIGHT), BG)
    _draw_backdrop(image)
    _draw_emblem(image)
    _draw_lockup(image)
    draw = ImageDraw.Draw(image)

    market = _markets_display(payload)
    font, size = _fit_font(draw, market, 34, RIGHT - LEFT, min_size=24)
    _draw_weighted(image, (LEFT, 218), _ellipsize(draw, market, font, RIGHT - LEFT), size, WHITE, 0.5)

    # Status | account, e.g. "Session Completed | DEMO"
    font = _font(38)
    _draw_text(draw, (LEFT, 282), status, font, status_color)
    x = LEFT + _text_w(draw, status, font) + 18
    draw.line((x, 284, x, 322), fill="#343841", width=2)
    account = account_label(str(payload.get("accountMode") or "demo"))
    _draw_text(draw, (x + 18, 282), account, font, MUTED)

    # Hero stays left of the emblem.
    font, _ = _fit_font(draw, hero, 108, 560, min_size=54)
    draw.text((LEFT, 420), hero, font=font, fill=hero_color, anchor="lm",
              stroke_width=3, stroke_fill=hero_color)
    _draw_text(draw, (LEFT, 494), hero_caption, _font(28), MUTED)

    y = 640
    for label, value, color in rows:
        _draw_text(draw, (LEFT, y), label, _font(26), MUTED)
        font, size = _fit_font(draw, value, 26, RIGHT - VALUE_X, min_size=18)
        _draw_weighted(image, (VALUE_X, y), _ellipsize(draw, value, font, RIGHT - VALUE_X), size, color, 0.25)
        y += 50

    # Owner identity line (name • email) when the payload carries it.
    user_info = payload.get("user") if isinstance(payload.get("user"), dict) else {}
    owner = " • ".join(
        part for part in (
            str(user_info.get("name") or "").strip(),
            str(user_info.get("email") or "").strip(),
        ) if part
    )
    if owner:
        font, _ = _fit_font(draw, owner, 20, RIGHT - LEFT, min_size=15)
        _draw_text(
            draw,
            ((LEFT + RIGHT - _text_w(draw, owner, font)) // 2, 948),
            owner, font, MUTED,
        )

    website = _website_display(payload)
    font, _ = _fit_font(draw, website, 26, RIGHT - LEFT, min_size=20)
    _draw_text(draw, ((LEFT + RIGHT - _text_w(draw, website, font)) // 2, 975), website, font, WHITE)

    output = BytesIO()
    image.save(output, format="PNG", optimize=True)
    return output.getvalue()


def generate_launch_image(payload: dict) -> bytes:
    """Render the 'session started' card."""
    cfg = _cfg(payload)
    session = _session(payload)
    take_profit = fmt_usd_or_disabled(cfg.get("takeProfit"))
    stop_loss = fmt_usd_or_disabled(cfg.get("stopLoss"))
    rows = [
        ("Initial Stake", fmt_usd(cfg.get("stakeAmount")), WHITE),
        ("Take Profit", take_profit, WHITE),
        ("Stop Loss", stop_loss, WHITE),
        ("Martingale", martingale_text(cfg), WHITE),
        ("Date", fmt_dt(session.get("startedAt")), WHITE),
    ]
    return _render_card(
        payload, "Session Started", STARTED,
        fmt_usd(session.get("startingBalance")), GREEN, "Starting Balance", rows,
    )


def generate_completion_image(payload: dict) -> bytes:
    """Render the 'session completed' card."""
    session = _session(payload)
    results = _results(payload)
    net = results.get("netProfitLoss")
    color = _net_color(net)
    net_text = fmt_usd(net, signed=True)

    # Hero shows the ending balance; the return % moves into the rows.
    hero = fmt_usd(session.get("endingBalance"))
    caption = "End Balance"

    # Percentage return on amount staked; fall back to starting balance.
    ret = fmt_return_pct(net, results.get("totalStaked"))
    if ret == DASH:
        ret = fmt_return_pct(net, session.get("startingBalance"))

    trades = fmt_int(results.get("totalTrades"))
    rows = [
        ("Net P/L", net_text, color),
        ("Start Balance", fmt_usd(session.get("startingBalance")), WHITE),
        ("Staked Return", ret, color),
        ("Win Rate", f"{fmt_pct(results.get('winRate'))}  •  {trades} Trades", WHITE),
        ("Date", f"{fmt_dt(session.get('completedAt'))}  •  {completion_reason_text(payload)}", WHITE),
    ]
    return _render_card(payload, "Session Completed", color if color == RED else GREEN, hero, color, caption, rows)
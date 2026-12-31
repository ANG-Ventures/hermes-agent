"""Gateway runtime-metadata footer (provider/model · context · reasoning · cwd), off by default to
keep replies minimal. Config: ``display.runtime_footer: {enabled: bool, fields: [provider_model,
context_full, reasoning, cwd]}`` (order shown; drop any to hide), per-platform override
``display.platforms.<p>.runtime_footer``, toggled by ``/footer on|off``. Fields: ``model`` (vendor
prefix dropped, ``claude-opus-4-8``), ``provider_model`` (``provider/model``), ``context_pct``
(last-call occupancy, ``5%``), ``context_full`` (``used/window (pct)``, humanized: ``50.2k/1M (5%)``),
``reasoning`` (``r:<level>``), ``messages`` (raw transcript count vs hygiene hard-limit,
``326/600msgs``; count only when no limit is known), ``latency`` (turn wall-clock, opt-in — NOT in
the default set so an unset ``fields`` renders exactly as before), ``served_model`` (opt-in,
``alias → served``: the deployment a routing proxy reported via ``x-litellm-model-id`` /
``x-litellm-model-api-base``, or Hermes' own fallback route; skipped when the served model is the
requested one; a Claude Duet turn that another model answered shows it without the field too, on the
model: ``claude-duet/fable-t → claude-opus-5-6``), ``cwd`` (home-relative). ``gateway/run.py`` appends the footer to the final response
only (never to tool-progress or streaming partials); when streaming already delivered the text, it
goes out as a trailing message via ``send_trailing_footer()``.

Photo replies (#74547): where the footer would be a message of its own (the trailing send after a
streamed reply, or a reply whose only text is the footer) it rides the last photo's caption instead,
on adapters that declare ``media_caption_limit`` (the caption length one ``send_multiple_images``
photo renders; Telegram: 1024) and only when it fits; otherwise it is sent as before.
``FooteredReply`` carries the footer next to the reply text to the adapter's send path."""

from __future__ import annotations

import dataclasses
import os
from pathlib import Path
from typing import Any, Iterable, NamedTuple, Optional
from urllib.parse import quote

from agent.duet_receipt import is_duet_provider

_DEFAULT_FIELDS: tuple[str, ...] = ("provider_model", "context_full", "reasoning", "cwd")
_SEP = " \u00b7 "


class ContextReading(NamedTuple):
    """Current-context figure read from a live compressor.

    ``tokens`` is None when the compressor has no figure. ``post_compaction``
    is True when a compaction committed and no real usage has arrived since
    (``last_prompt_tokens == -1``): any stored figure predates that compaction,
    so callers must NOT fall back to it. ``estimated`` marks a rough figure.
    """

    tokens: Optional[int]
    estimated: bool
    post_compaction: bool


def live_context_tokens(compressor: Any) -> ContextReading:
    """Resolve the current-context figure a display surface should show.

    * ``last_prompt_tokens > 0`` -> the provider-measured last call.
    * ``last_prompt_tokens < 0`` (compaction committed, awaiting real usage) ->
      the post-compaction rough estimate the compaction recorded, flagged
      estimated; ``None`` when there is none. Never the pre-compaction figure.
    * ``0`` / missing / non-int -> no figure (caller may use a stored one).
    """
    if compressor is None:
        return ContextReading(None, False, False)
    value = getattr(compressor, "last_prompt_tokens", None)
    if not isinstance(value, int) or isinstance(value, bool):
        return ContextReading(None, False, False)
    if value > 0:
        return ContextReading(value, False, False)
    if value < 0:
        rough = getattr(compressor, "last_compression_rough_tokens", None)
        if isinstance(rough, int) and not isinstance(rough, bool) and rough > 0:
            return ContextReading(rough, True, True)
        return ContextReading(None, False, True)
    return ContextReading(None, False, False)


def _home_relative_cwd(cwd: str) -> str:
    """Return *cwd* with ``$HOME`` collapsed to ``~``.  Empty string if unset."""
    if not cwd:
        return ""
    try:
        home = os.path.expanduser("~")
        p = os.path.abspath(cwd)
        if home and (p == home or p.startswith(home + os.sep)):
            return "~" + p[len(home):]
        return p
    except Exception:
        return cwd


def _model_short(model: Optional[str]) -> str:
    """Drop ``vendor/`` prefix (``openai/gpt-5.4`` → ``gpt-5.4``)."""
    return model.rsplit("/", 1)[-1] if model else ""


def _split_provider_model(
    provider: Optional[str], model: Optional[str]
) -> tuple[str, str]:
    """Resolve a clean ``(provider, model)`` pair.

    Thin alias over the shared ``agent.provider_model_util.split_provider_model``
    so the footer, the compaction banner and ``/compress`` render the SAME
    provider/model string — the two copies had already drifted once (the footer
    let a ``vendor/model`` aggregator id swallow the served provider:
    ``openrouter`` + ``moonshotai/kimi-k3`` rendered as ``moonshotai/kimi-k3``).
    The served provider is authoritative; a ``/`` in the model id is part of
    the model id unless it merely repeats the provider (de-duped). See the
    shared helper for the full case table.
    """
    from agent.provider_model_util import split_provider_model

    return split_provider_model(provider, model)


def _humanize_tok(n: Any) -> str:
    """Token count -> compact string (``50k``, ``1.5k``, ``1M``, ``1.0M``).

    Byte-identical to the blackbox-inspect plugin's ``_humanize_tok`` so the
    footer and ``/context`` agree on formatting.
    """
    try:
        n = int(n or 0)
    except (TypeError, ValueError):
        n = 0
    if abs(n) >= 1_000_000:
        return f"{n // 1_000_000}M" if n % 1_000_000 == 0 else f"{n / 1_000_000:.1f}M"
    if abs(n) >= 1000:
        return f"{n // 1000}k" if n % 1000 == 0 else f"{n / 1000:.1f}k"
    return str(n)


def _env_cwd() -> str:
    try:
        from terminal_backends.terminal_scope import terminal_env
    except ImportError:
        return os.environ.get("TERMINAL_CWD", "")
    return terminal_env("TERMINAL_CWD", "")


def resolve_footer_config(user_config: dict[str, Any] | None, platform_key: str | None = None) -> dict[str, Any]:
    """Resolve effective footer config: defaults (enabled=False) <
    ``display.runtime_footer`` < ``display.platforms.<platform_key>.runtime_footer``."""
    resolved = {"enabled": False, "fields": list(_DEFAULT_FIELDS)}
    cfg = (user_config or {}).get("display") or {}
    plat_cfg = (cfg.get("platforms") or {}).get(platform_key) if platform_key else None
    sections = [cfg.get("runtime_footer"), plat_cfg.get("runtime_footer") if isinstance(plat_cfg, dict) else None]
    for section in sections:
        if not isinstance(section, dict):
            continue
        if "enabled" in section:
            resolved["enabled"] = bool(section.get("enabled"))
        if isinstance(section.get("fields"), list) and section["fields"]:
            resolved["fields"] = [str(f) for f in section["fields"]]
    return resolved


def _format_latency(seconds: float) -> str:
    """Humanize a turn duration: ``<1s``, ``22s``, ``1m05s``."""
    if seconds < 1:
        return "<1s"
    total = round(seconds)
    if total < 60:
        return f"{total}s"
    m, sec = divmod(total, 60)
    return f"{m}m{sec:02d}s"


def format_runtime_footer(*, model: Optional[str], context_tokens: int,
                          context_length: Optional[int], cwd: Optional[str] = None,
                          provider: Optional[str] = None, reasoning: Optional[str] = None,
                          message_count: Optional[int] = None, message_limit: Optional[int] = None,
                          turn_seconds: Optional[float] = None,
                          requested_model: Optional[str] = None, served_model: Optional[str] = None,
                          fields: Iterable[str] = _DEFAULT_FIELDS,
                          context_estimated: bool = False) -> str:
    """Render the footer line, or "" if no fields have data. Fields whose data is missing (and
    unknown field names) are skipped silently — a partial footer beats ``?%`` or empty slots."""
    # A rough (post-compaction, pre-usage) figure is marked ``~``.
    _est = "~" if context_estimated else ""

    def _pct() -> Optional[int]:
        if context_length and context_length > 0 and context_tokens >= 0:
            return max(0, min(100, round((context_tokens / context_length) * 100)))
        return None

    def context_pct() -> str:
        pct = _pct()
        return f"{_est}{pct}%" if pct is not None else ""

    def context_full() -> str:
        # Both used and window humanized (50.2k/1M); pct from raw values.
        pct = _pct()
        if pct is not None:
            return f"{_est}{_humanize_tok(context_tokens)}/{_humanize_tok(context_length)} ({pct}%)"
        if context_tokens and context_tokens > 0:
            return f"{_est}{_humanize_tok(context_tokens)}"
        return ""

    def provider_model() -> str:
        prov, mdl = _split_provider_model(provider, model)
        return f"{prov}/{mdl}" if prov and mdl else mdl

    def messages() -> str:
        # Raw transcript message count vs the hygiene hard-limit (the running
        # ``sessions.message_count``, NOT the small compacted active context).
        # 0 is a valid count (fresh session), so test ``is not None``.
        if message_count is None or message_count < 0:
            return ""
        return f"{message_count}/{message_limit}msgs" if message_limit and message_limit > 0 else f"{message_count}msgs"

        return ""

    def served() -> str:
        requested = requested_model or model
        alias = _model_short(requested)
        if served_model and served_model not in (alias, requested):
            return f"{alias} → {served_model}"
        return ""

    renderers = {
        "model": lambda: _model_short(model),
        "provider_model": provider_model,
        "served_model": served,
        "context_pct": context_pct,
        "context_full": context_full,
        # Model reasoning-effort level (none/minimal/low/medium/high/xhigh/max).
        "reasoning": lambda: f"r:{reasoning.strip()}" if reasoning and reasoning.strip() else "",
        "messages": messages,
        # Skipped when the caller did not measure (None) or the value is negative.
        "latency": lambda: _format_latency(turn_seconds) if turn_seconds is not None and turn_seconds >= 0 else "",
        "cwd": lambda: _home_relative_cwd(cwd or _env_cwd()),
    }
    fields = list(fields)
    if (is_duet_provider(provider) and "served_model" not in fields
            and served_model and served_model not in (model, _model_short(model))):
        named = next((f for f in fields if f in ("provider_model", "model")), None)
        if named is None:
            fields.insert(0, "served_model")
        else:
            asked = renderers[named]()
            renderers[named] = lambda: f"{asked} → {served_model}"
    return _SEP.join(v for field in fields if (render := renderers.get(field)) and (v := render()))


def _reasoning_from_config(
    user_config: dict[str, Any] | None, model: str | None = None
) -> str:
    """Resolve the effective reasoning-effort label from the user config.

    Routes through the shared ``resolve_reasoning_config`` chokepoint so a
    per-model ``agent.reasoning_overrides`` entry is honored (not just the
    global ``agent.reasoning_effort``) — the same resolution every other
    surface uses. ``model`` should be the session's effective model; when
    absent the resolver derives it from ``model.default``. Empty string when
    unset/unrecognized. This is only the FALLBACK path — the gateway already
    passes the live session-truthful value in via ``reasoning=``.
    """
    try:
        from hermes_constants import resolve_reasoning_config
    except Exception:
        # Import failure only — fall back to the raw global read so a packaging
        # problem can never break the footer (it silently loses per-model
        # awareness, which is the pre-existing behavior).
        try:
            agent_cfg = (user_config or {}).get("agent") or {}
            if isinstance(agent_cfg, dict):
                return str(agent_cfg.get("reasoning_effort", "") or "").strip()
        except Exception:
            pass
        return ""
    try:
        cfg = resolve_reasoning_config(user_config, model or "")
        if isinstance(cfg, dict):
            from hermes_constants import reasoning_label

            return reasoning_label(cfg)
    except Exception:
        # Resolution failure (malformed config) — the resolver already
        # tolerates bad shapes, so this is belt-and-suspenders; footer is
        # decoration, never worth raising over.
        pass
    return ""


def build_footer_line(*, user_config: dict[str, Any] | None, platform_key: str | None,
                      model: Optional[str], context_tokens: int, context_length: Optional[int],
                      cwd: Optional[str] = None, provider: Optional[str] = None,
                      reasoning: Optional[str] = None, message_count: Optional[int] = None,
                      message_limit: Optional[int] = None, turn_seconds: Optional[float] = None,
                      requested_model: Optional[str] = None, served_model: Optional[str] = None,
                      context_estimated: bool = False) -> str:
    """Entry point for gateway/run.py: footer text, or "" when disabled / no data. Callers append it
    to the final response themselves, preserving a single blank line of separation.
    ``turn_seconds`` is the caller-measured (``time.monotonic()``) run duration; ``None`` skips the
    ``latency`` field."""
    cfg = resolve_footer_config(user_config, platform_key)
    if not cfg.get("enabled"):
        return ""
    # Reasoning effort comes from config (agent.reasoning_effort); the gateway
    # passes the live session-truthful value in when it has one.
    if reasoning is None:
        reasoning = _reasoning_from_config(user_config, model)
    return format_runtime_footer(model=model, context_tokens=context_tokens,
                                 context_length=context_length, cwd=cwd, provider=provider,
                                 reasoning=reasoning, message_count=message_count,
                                 message_limit=message_limit, turn_seconds=turn_seconds,
                                 requested_model=requested_model, served_model=served_model,
                                 fields=cfg.get("fields") or _DEFAULT_FIELDS,
                                 context_estimated=context_estimated)


class FooteredReply(str):
    """A final reply built as ``text + "\n\n" + runtime_footer``. Plain text everywhere; any
    rewrite yields a plain ``str`` again, so the footer then simply stays in the text."""
    runtime_footer: str
    _text_len: int

    def __new__(cls, text: str, footer: str):
        instance = super().__new__(cls, f"{text}\n\n{footer}")
        instance.runtime_footer = footer
        instance._text_len = len(text)
        return instance

    def __getnewargs_ex__(self) -> tuple[tuple[str, str], dict[str, Any]]:
        # copy/pickle rebuild via __new__ (``SessionEvents.publish`` deep-copies the reply). Split at
        # the stored length: ``runtime_footer`` is a plain attribute that may no longer match the text.
        return (self[:self._text_len], self[self._text_len + 2:]), {}


class _FooterCaption(str):
    """A photo caption that carries the runtime footer (``caption_with_footer``)."""
    runtime_footer: str


def caption_with_footer(adapter: Any, images: list, footer: str) -> tuple[list, bool]:
    """``(images, True)`` with ``footer`` on the last ``(url, alt)`` photo's caption when the
    adapter declares ``media_caption_limit`` and the caption fits it (UTF-16 units). Never on an
    animation: a GIF goes out on its own path, whose failure the batch result does not list."""
    limit = int(getattr(adapter, "media_caption_limit", 0) or 0)
    target = next((i for i in range(len(images) - 1, -1, -1)
                   if not adapter._is_animation_url(images[i][0])), None) if footer and limit > 0 else None
    if target is None:
        return images, False
    url, alt = images[target]
    caption = _FooterCaption(f"{alt}\n\n{footer}" if alt else footer)
    if len(caption.encode("utf-16-le")) // 2 > limit:
        return images, False
    caption.runtime_footer = footer
    return [*images[:target], (url, caption), *images[target + 1:]], True


def caption_landed(result: Any, images: list) -> bool:
    """The photo whose caption carries the footer was delivered, or is queued for a re-upload that
    carries it (``raw_response["deferred"]``: flood control; a separate footer would repeat it), or
    went out as its URL with the caption in text (``raw_response["linked"]``).
    ``success`` means at least one photo landed, so that photo listed in ``raw_response["failed"]``
    (``(path_or_url, error)``) took the footer with it. False when no caption carries it."""
    url = next((u for u, alt in images if getattr(alt, "runtime_footer", "")), None)
    raw = getattr(result, "raw_response", None)
    raw = raw if isinstance(raw, dict) else {}
    if url is None or url in (raw.get("deferred") or ()) or url in (raw.get("linked") or ()):
        return url is not None
    if not getattr(result, "success", False):
        return False
    from urllib.parse import unquote
    lost = {str(item[0]) for item in raw.get("failed") or () if item}
    return url not in lost and unquote(url.removeprefix("file://")) not in lost


async def send_footer_unless_captioned(adapter: Any, chat_id: str, images: list, result: Any,
                                       metadata: Any, record_delivery: Any) -> None:
    """Non-streamed send path: the footer a photo caption carried, sent as its own message (as
    before #74547) when that photo did not land."""
    footer = next((alt.runtime_footer for _u, alt in images if getattr(alt, "runtime_footer", "")), "")
    if footer and not caption_landed(result, images):
        record_delivery(await adapter._send_with_retry(chat_id=chat_id, content=footer, metadata=metadata))


def footer_onto_photo_caption(adapter: Any, extracted: Any, image_exts: Iterable[str]) -> Any:
    """The adapter send path's ``_ExtractedResponse``, with a footer-only text moved onto the last
    photo's caption (MEDIA photos join the photo batch): otherwise the footer is its own message."""
    footer = getattr(extracted.pre_extract, "runtime_footer", "")
    if not footer or extracted.force_document_attachments or extracted.text_content.strip() != footer.strip():
        return extracted
    photos = [p for p, voice in extracted.media_files if not voice and Path(p).suffix.lower() in image_exts]
    images, attached = caption_with_footer(
        adapter, [*extracted.images, *((f"file://{quote(p)}", "") for p in photos)], footer)
    if not attached:
        return extracted
    return dataclasses.replace(extracted, text_content="", images=images,
                               media_files=[m for m in extracted.media_files if m[0] not in photos])

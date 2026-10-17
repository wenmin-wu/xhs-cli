"""CLI entry point for xhs-cli.

Usage:
    xhs login / logout / status / whoami
    xhs search / read / feed / topics
    xhs user / user-posts / followers / following
    xhs like / unlike / comment / delete
    xhs favorite / unfavorite / favorites
    xhs post
"""

from __future__ import annotations

import json
import logging
import sys
from contextlib import contextmanager
from typing import TYPE_CHECKING, Iterator

import click
from click.core import ParameterSource
from rich.console import Console
from rich.table import Table

from . import __version__
from .auth import (
    REQUIRED_COOKIES,
    clear_cookies,
    cookie_str_to_dict,
    get_cookie_string,
    get_saved_cookie_string,
    load_xsec_token,
    qrcode_login,
    save_token_cache,
)
from .exceptions import DataFetchError, LoginError

if TYPE_CHECKING:
    from .client import XhsClient

console = Console()
# agent-cli-standards: machine output (JSON) -> stdout; human/error text -> stderr.
# Errors MUST NOT pollute stdout (agents pipe stdout into json parsers).
err_console = Console(stderr=True)
logger = logging.getLogger(__name__)


def _setup_logging(verbose: bool):
    level = logging.DEBUG if verbose else logging.WARNING
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def _guard_mutations():
    """Refuse mutating actions unless explicitly enabled.

    Auto-publishing/auto-interacting is what triggered the platform's
    risk-control warning, so mutations are off by default. Set
    XHS_ALLOW_MUTATIONS=1 to enable.
    """
    import os

    if os.environ.get("XHS_ALLOW_MUTATIONS", "").strip().lower() not in ("1", "true", "yes"):
        console.print(
            "[red]❌ Mutations are disabled by default to avoid platform "
            "risk-control. Set XHS_ALLOW_MUTATIONS=1 to enable.[/red]"
        )
        sys.exit(1)


def _iter_dict_items(items) -> Iterator[dict]:
    """Yield only dict items from a possibly mixed list."""
    if not isinstance(items, list):
        return
    for item in items:
        if isinstance(item, dict):
            yield item


def _cache_note_tokens(items):
    """Cache note_id -> xsec_token from search/feed/favorites style payloads."""
    token_map: dict[str, str] = {}
    for item in _iter_dict_items(items):
        note_id = str(item.get("id", "") or item.get("noteId", "") or item.get("note_id", ""))
        token = str(item.get("xsec_token", "") or item.get("xsecToken", ""))
        if note_id and token:
            token_map[note_id] = token
    if token_map:
        save_token_cache(token_map)


@contextmanager
def _get_client() -> Iterator[XhsClient]:
    """Create an authenticated browser-based XhsClient."""
    from .client import XhsClient

    cookie = get_cookie_string()
    if not cookie:
        console.print("[red]Not logged in. Run `xhs login` first.[/red]")
        sys.exit(1)

    cookie_dict = cookie_str_to_dict(cookie)
    client = XhsClient(cookie_dict)
    with client:
        yield client


@click.group()
@click.version_option(version=__version__, prog_name="xhs-cli")
@click.option("-v", "--verbose", is_flag=True, help="Enable debug logging")
def cli(verbose: bool):
    """xhs — Xiaohongshu CLI tool 🍰"""
    _setup_logging(verbose)


# ===== Login =====

@cli.command()
@click.option("--qrcode", is_flag=True, help="Force QR code login")
@click.option("--cookie", "cookie_str", default=None, help="Manually provide cookie string")
@click.pass_context
def login(ctx: click.Context, qrcode: bool, cookie_str: str | None):
    """Login to Xiaohongshu."""
    cookie_provided = (
        ctx.get_parameter_source("cookie_str") == ParameterSource.COMMANDLINE
    )
    if cookie_provided:
        parsed = cookie_str_to_dict(cookie_str or "")
        if not REQUIRED_COOKIES.issubset(parsed.keys()):
            console.print(
                "[red]❌ Invalid cookie string. Must contain at least "
                "'a1=...' and 'web_session=...'.[/red]"
            )
            sys.exit(1)
        from .auth import save_cookies
        save_cookies("; ".join(f"{k}={v}" for k, v in parsed.items()))
        console.print("[green]✅ Cookie saved![/green]")
        return

    if not qrcode:
        cookie = get_cookie_string()
        if cookie:
            # Validate by actually loading the page and checking user data
            cookie_dict = cookie_str_to_dict(cookie)
            verify_result = _verify_cookies(cookie_dict)
            if verify_result is True:
                console.print("[green]✅ Logged in (from browser cookies)[/green]")
                return
            elif verify_result is False:
                console.print("[yellow]⚠️  Found cookies but session is invalid/expired.[/yellow]")
                # Clear stale cookies so they don't get reused
                clear_cookies()
            else:
                console.print(
                    "[yellow]⚠️  Unable to verify cookies due to a transient error. "
                    "Keeping existing local session.[/yellow]"
                )
                return

    # QR code login — RedNote-MCP style: log in on the page, save cookies, done.
    # No separate post-login probe browser (that step was slow + flaky); the QR
    # confirmation already proves the login, and the saved cookies are reused by
    # the next command (search/read).
    console.print("[dim]Falling back to QR code login...[/dim]")
    try:
        qrcode_login()  # logs in via the on-page QR and saves cookies; raises on failure
        console.print(
            '[green]✅ Login successful! Cookie saved.[/green] '
            '[dim]Now run e.g. `xhs search "..."`.[/dim]'
        )
    except Exception as e:
        err_console.print(f"[red]❌ Login failed: {e}[/red]")
        sys.exit(1)


def _verify_cookies(cookie_dict: dict) -> bool | None:
    """Quick check: load homepage with cookies and see if we get a valid user.

    Returns:
        True: session is valid.
        False: session is clearly invalid/expired.
        None: verification could not be completed (e.g. transient failures).
    """
    from .client import XhsClient

    try:
        with XhsClient(cookie_dict) as client:
            info = client.get_self_info()
    except Exception as exc:
        logger.warning("Cookie verification failed due to transient error: %s", exc)
        return None

    if not isinstance(info, dict) or not info:
        return None

    # Check if we got a real nickname (not "Unknown")
    basic = info.get("basicInfo", info.get("basic_info", {}))
    user_page = info.get("userPageData", {})
    if user_page:
        basic = user_page.get("basicInfo", user_page.get("basic_info", basic))
    if not basic or not isinstance(basic, dict):
        basic = info if isinstance(info, dict) else {}

    nickname = basic.get("nickname", basic.get("nick_name", ""))
    user_id = basic.get("userId", basic.get("user_id", basic.get("id", "")))
    user_info = info.get("userInfo", {})
    is_guest = (
        isinstance(user_info, dict)
        and bool(user_info.get("guest", False))
    )
    if is_guest:
        return False
    if nickname and nickname != "Unknown":
        return True
    if user_id:
        return True
    return False


def _probe_session_usability(cookie_dict: dict) -> bool | None:
    """Probe whether the session is a confirmed login.

    Uses the lightweight '我' sidebar login check (no feed/search load), so a
    genuinely logged-in session isn't falsely flagged as "limited" just because
    a feed didn't render in time.
    """
    from .client import XhsClient

    try:
        with XhsClient(cookie_dict) as client:
            return bool(client.is_logged_in())
    except DataFetchError:
        return False
    except Exception as exc:
        logger.warning("Session usability probe failed due to transient error: %s", exc)
        return None


@cli.command()
def logout():
    """Logout and clear saved cookies."""
    removed = clear_cookies()
    if removed:
        console.print(f"[green]✅ Logged out. Removed: {', '.join(removed)}[/green]")
    else:
        console.print("[yellow]No saved cookies to clear.[/yellow]")


@cli.command()
def status():
    """Check login status (lightweight, no browser needed)."""
    cookie = get_saved_cookie_string()
    if not cookie:
        err_console.print("[red]❌ Not logged in. Run `xhs login` to create a saved session.[/red]")
        sys.exit(1)

    console.print("[green]✅ Logged in[/green] [dim](from saved cookies)[/dim]")
    console.print("[dim]Run `xhs whoami` to see your profile details.[/dim]")


@cli.command()
@click.option("--json", "as_json", is_flag=True, help="Output raw JSON")
def whoami(as_json: bool):
    """Show current user's profile info."""
    try:
        with _get_client() as client:
            info = client.get_self_info()

            # Extract user details from various data paths
            basic = info.get("basicInfo", info.get("basic_info", {}))
            user_page = info.get("userPageData", {})
            if user_page and isinstance(user_page, dict):
                bp = user_page.get("basicInfo", user_page.get("basic_info", {}))
                if bp and isinstance(bp, dict) and bp.get("nickname"):
                    basic = bp

            user_info_block = info.get("userInfo", {})
            if isinstance(user_info_block, dict) and not basic.get("nickname"):
                # Guest profile — userInfo has userId but no nickname
                # Try to fetch full profile using the user_id
                uid = user_info_block.get("userId", "")
                if uid:
                    try:
                        full = client.get_user_info(uid)
                        if isinstance(full, dict):
                            bp = full.get("userPageData", {}).get("basicInfo", {})
                            if isinstance(bp, dict) and bp.get("nickname"):
                                basic = bp
                                info = full
                    except Exception:
                        pass
                if not basic.get("nickname"):
                    basic = user_info_block

            if not basic or not isinstance(basic, dict):
                basic = info

            nickname = basic.get("nickname", basic.get("nick_name", ""))
            user_id = basic.get("userId", basic.get("user_id", basic.get("id", "")))

            if not nickname and not user_id:
                console.print(
                    "[red]❌ Session expired or invalid. "
                    "Run `xhs login` to re-authenticate.[/red]"
                )
                sys.exit(1)

            if as_json:
                payload = info if isinstance(info, dict) else {"data": info}
                if isinstance(payload, dict):
                    if user_id:
                        payload.setdefault("userId", str(user_id))
                    if nickname:
                        payload.setdefault("nickname", str(nickname))
                click.echo(json.dumps(payload, indent=2, ensure_ascii=False))
                return

            red_id = basic.get("redId", basic.get("red_id", ""))
            ip_location = basic.get("ipLocation", basic.get("ip_location", ""))
            desc = basic.get("desc", basic.get("description", ""))
            gender = basic.get("gender", "")

            # Interaction stats (fans, following, note count)
            interactions = (user_page.get("interactions", []) or
                            info.get("interactions", []))

            stats = {}
            if isinstance(interactions, list):
                for item in interactions:
                    if isinstance(item, dict):
                        name = item.get("name", item.get("type", ""))
                        count = item.get("count", item.get("value", ""))
                        if name and count is not None:
                            stats[name] = str(count)

            display_name = nickname or f"User {user_id}"
            table = Table(title=f"👤 {display_name}")
            table.add_column("Field", style="cyan")
            table.add_column("Value", style="green")
            if red_id:
                table.add_row("Red ID", red_id)
            if user_id:
                table.add_row("User ID", str(user_id))
            if desc:
                table.add_row("Bio", desc[:80])
            if ip_location:
                table.add_row("IP Location", ip_location)
            if gender:
                gender_label = {"0": "🚹", "1": "🚺", 0: "🚹", 1: "🚺"}.get(gender, str(gender))
                table.add_row("Gender", gender_label)

            # Show stats from interactions
            stat_labels = {
                "fans": "Followers", "粉丝": "Followers",
                "follows": "Following", "关注": "Following",
                "interaction": "Likes & Favs", "获赞与收藏": "Likes & Favs",
            }
            for key, label in stat_labels.items():
                if key in stats:
                    table.add_row(label, stats[key])

            console.print(table)

    except SystemExit:
        raise
    except Exception as e:
        err_console.print(f"[red]❌ Failed to get profile: {e}[/red]")
        sys.exit(1)


# ===== Search =====

@cli.command()
@click.argument("keyword")
@click.option("--sort", type=click.Choice(["general", "time", "popular"]),
              default="general",
              help="Sort: general (default), time (newest first), popular (most-liked)")
@click.option("--json", "as_json", is_flag=True, help="Output raw JSON")
def search(keyword: str, sort: str, as_json: bool):
    """Search notes by keyword."""
    try:
        with _get_client() as client:
            feeds = client.search_notes(keyword, sort=sort)

            # Cache note_id -> xsec_token mapping so subsequent commands
            # (note, like, favorite, comment) can auto-resolve tokens.
            _cache_note_tokens(feeds)

            if as_json:
                click.echo(json.dumps(feeds, indent=2, ensure_ascii=False))
                return

            if not feeds:
                console.print("[yellow]No results found.[/yellow]")
                return

            table = Table(title=f"Search: {keyword} ({len(feeds)} results, sort={sort})")
            table.add_column("#", style="dim", width=3)
            table.add_column("Title", style="cyan", max_width=40)
            table.add_column("Author", style="green", max_width=15)
            table.add_column("Likes", style="red", justify="right")
            table.add_column("Note ID", style="dim")

            display_index = 0
            for item in _iter_dict_items(feeds):
                card = item.get("note_card", item.get("noteCard", {}))
                if not isinstance(card, dict):
                    continue
                display_index += 1
                user = card.get("user", {})
                interact = card.get("interact_info", card.get("interactInfo", {}))
                note_id = item.get("id", "")
                table.add_row(
                    str(display_index),
                    card.get("display_title", card.get("displayTitle", ""))[:40],
                    (
                        user.get("nickname", user.get("nick_name", ""))[:15]
                        if isinstance(user, dict)
                        else ""
                    ),
                    (
                        str(interact.get("liked_count", interact.get("likedCount", "0")))
                        if isinstance(interact, dict)
                        else "0"
                    ),
                    note_id,
                )

            console.print(table)
            # xsec_token is cached automatically, no need to show it in the table
            console.print(
                "\n[dim]Use `xhs read <Note ID>` to view details "
                "(xsec_token auto-resolved)[/dim]"
            )

    except Exception as e:
        err_console.print(f"[red]❌ Search failed: {e}[/red]")
        sys.exit(1)


# ===== Read Note Detail =====


def _is_short_link(ref: str) -> bool:
    """xhslink short-share link, ANY TLD — xhslink.com AND xhslink.cn are both live
    in the wild (2026-07-24: .cn links rejected non-browser UAs and were mis-treated
    as full note URLs → garbage explore path → container timeout)."""
    import re
    return bool(re.search(r"https?://xhslink\.[a-z]+/", ref))

def _http_final_url(ref: str) -> str:
    """Follow an xhslink short link by plain HTTP redirect; return the final URL
    VERBATIM (every query param kept) or "" on failure."""
    try:
        import requests
        return requests.get(
            ref, allow_redirects=True, timeout=15,
            headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 "
                     "like Mac OS X) AppleWebKit/605.1.15"},
        ).url or ""
    except Exception as exc:  # noqa: BLE001
        logger.warning("share-link HTTP resolve failed: %s", exc)
        return ""


def _resolve_share_link(ref: str) -> tuple[str, str]:
    """Resolve a note URL / xhslink share link to (note_id, xsec_token).

    A bare/explore/discovery URL is parsed directly; an xhslink short link is
    followed (HTTP redirect) to the real xiaohongshu.com URL first.
    """
    import re
    import urllib.parse

    url = ref
    if _is_short_link(ref):
        url = _http_final_url(ref)
        if not url:
            return "", ""
    nid = ""
    m = re.search(r"/(?:discovery/item|explore|notes?)/([a-zA-Z0-9]+)", url)
    if m:
        nid = m.group(1)
    tok = ""
    m = re.search(r"[?&]xsec_token=([^&]+)", url)
    if m:
        tok = urllib.parse.unquote(m.group(1))
    return nid, tok


def _download_images(urls: list[str]) -> list[bytes]:
    """Fetch carousel image bytes (stdlib only), de-duping identical frames.
    The rednote CDN needs a browser UA + Referer."""
    import urllib.request
    import hashlib
    hdr = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.xiaohongshu.com/"}
    out: list[bytes] = []
    seen: set[str] = set()
    for u in urls:
        try:
            data = urllib.request.urlopen(
                urllib.request.Request(u, headers=hdr), timeout=30).read()
        except Exception:
            continue
        h = hashlib.md5(data).hexdigest()
        if h in seen:
            continue
        seen.add(h)
        out.append(data)
    return out


def _ocr_image_bytes(images: list[bytes]) -> str | None:
    """OCR image bytes → text. Tries in-process RapidOCR, then an external python
    (env XHS_OCR_PYTHON, then common conda/system pythons) so the CLI's own env
    stays light. Returns None if no OCR backend is available."""
    import os
    import tempfile
    # 1. In-process (only if this env happens to have rapidocr)
    try:
        from rapidocr_onnxruntime import RapidOCR  # type: ignore
        ocr = RapidOCR()
        parts = []
        for b in images:
            with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f:
                f.write(b)
                p = f.name
            try:
                res, _ = ocr(p)
                parts.append("\n".join(r[1] for r in res) if res else "")
            finally:
                os.unlink(p)
        return "\n\n".join(parts)
    except ImportError:
        pass
    # 2. Shell out to a python that has rapidocr
    import subprocess
    tmpdir = tempfile.mkdtemp(prefix="xhs_ocr_")
    paths = []
    for i, b in enumerate(images):
        p = os.path.join(tmpdir, f"img_{i:02d}.jpg")
        with open(p, "wb") as f:
            f.write(b)
        paths.append(p)
    script = (
        "import sys, json\n"
        "from rapidocr_onnxruntime import RapidOCR\n"
        "ocr = RapidOCR()\n"
        "out = []\n"
        "for p in sys.argv[1:]:\n"
        "    res, _ = ocr(p)\n"
        "    out.append('\\n'.join(r[1] for r in res) if res else '')\n"
        "print(json.dumps(out))\n"
    )
    for py in (os.environ.get("XHS_OCR_PYTHON"),
               os.path.expanduser("~/miniconda3/bin/python"),
               "/opt/homebrew/bin/python3", "python3"):
        if not py:
            continue
        try:
            r = subprocess.run([py, "-c", script, *paths],
                               capture_output=True, text=True, timeout=180)
            if r.returncode == 0 and r.stdout.strip():
                return "\n\n".join(json.loads(r.stdout.strip()))
        except Exception:
            continue
    return None


@cli.command()
@click.argument("note_id")
@click.option("--xsec-token", default="", help="xsec_token from search results")
@click.option("--comments", is_flag=True, help="Include comments")
@click.option("--json", "as_json", is_flag=True, help="Output raw JSON")
@click.option("--ocr/--no-ocr", default=True,
              help="Auto-OCR image notes (text baked into carousel images)")
@click.option("--video", "want_video", is_flag=True,
              help="Video notes: download the mp4 and extract its audio (.m4a)")
@click.option("--asr", is_flag=True,
              help="Video notes: also transcribe the audio (implies --video)")
@click.option("--media-dir", default=None,
              help="Where --video/--asr save files (default $XHS_MEDIA_DIR or ~/.xhs-cli/media)")
def read(note_id: str, xsec_token: str, comments: bool, as_json: bool, ocr: bool,
         want_video: bool, asr: bool, media_dir: str | None):
    """Get note detail by ID, full URL, or xhslink share link."""
    media_exit = 0
    import re as _re
    import urllib.parse as _up
    # An xhslink.com/o/... short link must be resolved IN THE BROWSER (mints a fresh,
    # valid token — an HTTP-redirect resolve yields a DEAD security-landing token).
    # A full note URL / bare id is handled directly.
    share_url = ""
    xsec_source = "pc_feed"
    if note_id.startswith("http"):
        if _is_short_link(note_id):
            share_url = note_id            # resolve in-browser below
        else:
            rid, rtok = _resolve_share_link(note_id)
            if rid:
                note_id = rid
                xsec_token = xsec_token or rtok
    # Auto-resolve xsec_token from cache if not provided (only when we already have an id)
    if not xsec_token and not share_url:
        xsec_token = load_xsec_token(note_id)
    if not xsec_token and not share_url:
        # 2026-10-07: a token-stripped /discovery/item/<id> walled 3/3 attempts while
        # the SAME note read fine with its full share URL at the same moment (session
        # logged in throughout). Say so BEFORE the slow browser retries, not after.
        err_console.print(
            f"[yellow]⚠️  no xsec_token for note {note_id} (none in the input, none cached). "
            "A bare id or a URL with its query stripped is usually walled even when logged "
            "in — pass the original share link (xhslink…) or the full URL verbatim.[/yellow]")
    try:
        with _get_client() as client:
            if share_url:
                # 2026-10-07: one in-browser resolve hit Page.goto timeout (25s) and the
                # whole read died; the identical command succeeded minutes later. Retry
                # once, then fall back to the HTTP-redirect URL (kept VERBATIM): for an
                # xhslink.cn link that URL carried a live app_share token that day. The
                # 07-16 "dead token" finding was on xhslink.com → keep browser first.
                try:
                    resolved = client.resolve_share_link(share_url)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("in-browser share-link resolve failed (%s) — retrying once", exc)
                    try:
                        resolved = client.resolve_share_link(share_url)
                    except Exception as exc2:  # noqa: BLE001
                        resolved = _http_final_url(share_url)
                        if not resolved:
                            raise
                        err_console.print(
                            f"[yellow]⚠️  in-browser resolve failed twice ({type(exc2).__name__}); "
                            "falling back to the HTTP-redirect URL (all params kept).[/yellow]")
                m = _re.search(r"/(?:explore|discovery/item|notes?)/([a-zA-Z0-9]+)", resolved)
                if m:
                    note_id = m.group(1)
                mt = _re.search(r"[?&]xsec_token=([^&]+)", resolved)
                if mt:
                    xsec_token = _up.unquote(mt.group(1))
                ms = _re.search(r"[?&]xsec_source=([^&]+)", resolved)
                if ms:
                    xsec_source = ms.group(1)
                if not m:
                    raise DataFetchError(
                        f"share link did not resolve to a note URL: {resolved[:120]}")
                if not mt:
                    # location.href landed token-less (xhslink.cn → xiaohongshu.com/
                    # discovery/item variant). The page HTML still embeds app_share-
                    # minted links — harvest a fresh token and rebuild the explore URL
                    # on the logged-in host instead of replaying the token-less path.
                    tok = client.harvest_xsec_token()
                    if tok:
                        xsec_token = tok
                        xsec_source = "app_share"
                        resolved = ""
            detail = client.get_note_detail(
                note_id, xsec_token, xsec_source=xsec_source,
                resolved_url=(resolved if share_url else ""))

            output = {"note": detail.get("note", detail)}

            if comments:
                output["comments"] = client.get_note_comments(note_id, xsec_token)

            if want_video or asr:
                media_exit = _read_media(output, note_id, asr, media_dir)

            if as_json:
                click.echo(json.dumps(output, indent=2, ensure_ascii=False))
                if media_exit:
                    sys.exit(media_exit)
                return

            note_data = output["note"]
            interact = note_data.get("interactInfo", note_data.get("interact_info", {}))
            user = note_data.get("user", {})
            console.print(f"\n[bold cyan]{note_data.get('title', 'Untitled')}[/bold cyan]")
            location = note_data.get("ipLocation", note_data.get("ip_location", ""))
            console.print(f"[dim]by {user.get('nickname', '')} · {location}[/dim]")
            console.print(f"\n{note_data.get('desc', '')}")

            # Image notes bake their text into the carousel images and carry an
            # (almost) empty desc — so a plain `read` looks blank. Detect that and
            # OCR the images so `read` yields the full text in one command.
            imgs = [im.get("urlDefault") or im.get("url_default") or im.get("url")
                    for im in (note_data.get("imageList") or [])]
            imgs = [u for u in imgs if u]
            # Any note WITH images carries text baked into them (research/scan cards) —
            # not just the empty-desc "pure image note". When --ocr is on we extract it.
            is_image_note = bool(imgs)
            if is_image_note and ocr:
                console.print(f"[dim]📷 {len(imgs)} images — extracting text via OCR…[/dim]")
                # Screenshot the rendered carousel (CDN 403s a download / blocks in-page
                # fetch); fall back to a direct download only if screenshots came back empty.
                data = []
                try:
                    data = client.capture_carousel_screenshots(len(imgs))
                except Exception:  # noqa: BLE001
                    data = []
                if not data:
                    data = _download_images(imgs)
                text = _ocr_image_bytes(data) if data else None
                if text and text.strip():
                    console.print(text)
                else:
                    console.print("[yellow]⚠️  OCR backend unavailable.[/yellow] Image URLs:")
                    for u in imgs:
                        console.print(f"  {u}")
                    console.print("[dim]Install rapidocr_onnxruntime, or set XHS_OCR_PYTHON to a "
                                  "python that has it; or use --json.[/dim]")
            elif is_image_note:
                console.print(f"[dim]📷 image note · {len(imgs)} images — text is in the images "
                              "(rerun without --no-ocr to extract).[/dim]")
            media = output.get("media") or {}
            if media.get("video"):
                audio = (media.get("audio") or {}).get("path", "—")
                console.print(f"[dim]🎬 video → {media['video']['path']} · audio → "
                              f"{audio}[/dim]")
            if media.get("transcript"):
                console.print(f"\n[bold]Transcript[/bold] [dim]({media['transcript']['model']}, "
                              f"saved {media['transcript']['path']})[/dim]")
                console.print(media["transcript"]["text"])
            elif note_data.get("type") == "video" and not media:
                console.print("[dim]🎬 video note — rerun with --asr to transcribe it.[/dim]")
            console.print(
                f"\n❤️  {interact.get('likedCount', interact.get('liked_count', 0))}  "
                f"⭐ {interact.get('collectedCount', interact.get('collected_count', 0))}  "
                f"💬 {interact.get('commentCount', interact.get('comment_count', 0))}  "
                f"🔗 {interact.get('shareCount', interact.get('share_count', 0))}"
            )

            if "comments" in output and output["comments"]:
                clist = output["comments"]
                if isinstance(clist, dict):
                    clist = clist.get("comments", [])
                console.print(f"\n[bold]Comments ({len(clist)}):[/bold]")
                for c in clist[:20]:
                    if not isinstance(c, dict):
                        continue
                    u = c.get("userInfo", c.get("user_info", {}))
                    console.print(
                        f"  [green]{u.get('nickname', '') if isinstance(u, dict) else ''}[/green]: "
                        f"{c.get('content', '')}"
                    )

    except SystemExit:
        raise
    except Exception as e:
        err_console.print(f"[red]❌ Failed to get note: {e}[/red]")
        if isinstance(e, LoginError) and not xsec_token:
            # The wall message says "may need a human QR re-login"; with no token
            # that is the wrong lead. Name the actual missing input. Exit 3 = bad input.
            err_console.print(
                "[yellow]Cause: no xsec_token was supplied for this note — most likely NOT a "
                "logout (check `xhs status`). Retry with the original share link or the full "
                "URL including xsec_token=… exactly as shared.[/yellow]")
            sys.exit(3)
        sys.exit(1)
    if media_exit:
        sys.exit(media_exit)


def _read_media(output: dict, note_id: str, asr: bool, media_dir: str | None) -> int:
    """Run the --video/--asr step into ``output["media"]``. Returns the exit code
    (0 ok, 1 a step failed, 2 a prerequisite is missing); never raises, so the note
    itself is still printed when the media step fails."""
    from .media import media_dir as _media_dir
    from .media import process_video

    note = output["note"]
    video = note.get("video") or {}
    if note.get("type") != "video" or not video:
        err_console.print("[yellow]⚠️  --video/--asr: this is not a video note; "
                          "nothing to download.[/yellow]")
        output["media"] = {"error": "not a video note", "code": 2}
        return 2
    err_console.print(f"[dim]🎬 downloading video{' + transcribing' if asr else ''}…[/dim]")
    media = process_video(note_id, video, _media_dir(media_dir), asr)
    output["media"] = media
    if media.get("error"):
        err_console.print(f"[red]❌ ERROR: {media['error']}[/red]")
    return int(media.get("code") or 0)


# ===== User =====

@cli.command()
@click.argument("user_id")
@click.option("--json", "as_json", is_flag=True, help="Output raw JSON")
def user(user_id: str, as_json: bool):
    """Get user profile."""
    try:
        with _get_client() as client:
            info = client.get_user_info(user_id)

            if as_json:
                click.echo(json.dumps(info, indent=2, ensure_ascii=False))
            else:
                console.print_json(json.dumps(info, ensure_ascii=False))

    except Exception as e:
        err_console.print(f"[red]❌ Failed to get user: {e}[/red]")
        sys.exit(1)


# ===== User Posts =====

@cli.command("user-posts")
@click.argument("user_id")
@click.option("--json", "as_json", is_flag=True, help="Output raw JSON")
def user_posts(user_id: str, as_json: bool):
    """List a user's published notes."""
    try:
        with _get_client() as client:
            posts = client.get_user_posts(user_id)

            if as_json:
                click.echo(json.dumps(posts, indent=2, ensure_ascii=False))
                return

            if not posts:
                console.print("[yellow]No posts found.[/yellow]")
                return

            table = Table(title=f"User {user_id} Posts ({len(posts)} notes)")
            table.add_column("#", style="dim", width=3)
            table.add_column("Title", style="cyan", max_width=40)
            table.add_column("Likes", style="red", justify="right")
            table.add_column("Type", style="magenta", width=6)
            table.add_column("Note ID", style="dim")

            # Cache xsec_tokens from user posts for later use
            token_map = {}
            for i, item in enumerate(posts, 1):
                # Skip non-dict items (can happen from Vue reactive unwrap)
                if not isinstance(item, dict):
                    continue
                # Handle different data shapes from __INITIAL_STATE__
                note_card = item.get("note_card", item.get("noteCard", item))
                if not isinstance(note_card, dict):
                    note_card = item
                interact = note_card.get("interact_info", note_card.get("interactInfo", {}))
                note_id = item.get("id", item.get("note_id", item.get("noteId", "")))
                xsec = item.get("xsec_token", item.get("xsecToken", ""))
                note_type = note_card.get("type", "")
                # "normal" = image post, "video" = video post
                type_label = "📹" if note_type == "video" else "📷"

                if note_id and xsec:
                    token_map[note_id] = xsec

                table.add_row(
                    str(i),
                    note_card.get("display_title", note_card.get("displayTitle", ""))[:40],
                    str(interact.get("liked_count", interact.get("likedCount", "0"))),
                    type_label,
                    note_id,
                )

            if token_map:
                save_token_cache(token_map)

            console.print(table)
            console.print("\n[dim]Use `xhs read <Note ID>` to view details[/dim]")

    except Exception as e:
        err_console.print(f"[red]❌ Failed to get user posts: {e}[/red]")
        sys.exit(1)


@cli.command()
@click.argument("user_id")
@click.option("--json", "as_json", is_flag=True, help="Output raw JSON")
def followers(user_id: str, as_json: bool):
    """List a user's followers."""
    try:
        with _get_client() as client:
            users = client.get_followers(user_id)

            if as_json:
                click.echo(json.dumps(users, indent=2, ensure_ascii=False))
                return

            if not users:
                console.print("[yellow]No followers found.[/yellow]")
                return

            table = Table(title=f"Followers ({len(users)})")
            table.add_column("#", style="dim", width=4)
            table.add_column("Nickname", style="bold", max_width=20)
            table.add_column("Red ID", style="dim")
            table.add_column("User ID", style="dim")

            display_index = 0
            for u in _iter_dict_items(users):
                display_index += 1
                nickname = u.get("nickname", u.get("nick_name", ""))
                red_id = u.get("redId", u.get("red_id", ""))
                uid = u.get("userId", u.get("user_id", u.get("id", "")))
                table.add_row(str(display_index), nickname, red_id, uid)

            console.print(table)

    except Exception as e:
        err_console.print(f"[red]❌ Failed to get followers: {e}[/red]")
        sys.exit(1)


@cli.command()
@click.argument("user_id")
@click.option("--json", "as_json", is_flag=True, help="Output raw JSON")
def following(user_id: str, as_json: bool):
    """List a user's following."""
    try:
        with _get_client() as client:
            users = client.get_following(user_id)

            if as_json:
                click.echo(json.dumps(users, indent=2, ensure_ascii=False))
                return

            if not users:
                console.print("[yellow]No following found.[/yellow]")
                return

            table = Table(title=f"Following ({len(users)})")
            table.add_column("#", style="dim", width=4)
            table.add_column("Nickname", style="bold", max_width=20)
            table.add_column("Red ID", style="dim")
            table.add_column("User ID", style="dim")

            display_index = 0
            for u in _iter_dict_items(users):
                display_index += 1
                nickname = u.get("nickname", u.get("nick_name", ""))
                red_id = u.get("redId", u.get("red_id", ""))
                uid = u.get("userId", u.get("user_id", u.get("id", "")))
                table.add_row(str(display_index), nickname, red_id, uid)

            console.print(table)

    except Exception as e:
        err_console.print(f"[red]❌ Failed to get following: {e}[/red]")
        sys.exit(1)


# ===== Feed =====

@cli.command()
@click.option("--json", "as_json", is_flag=True, help="Output raw JSON")
def feed(as_json: bool):
    """Get recommended feed from explore page."""
    try:
        with _get_client() as client:
            feeds = client.get_feed()

            # Cache xsec_tokens from feed for later use
            _cache_note_tokens(feeds)

            if as_json:
                click.echo(json.dumps(feeds, indent=2, ensure_ascii=False))
                return

            if not feeds:
                console.print("[yellow]No feed items found.[/yellow]")
                return

            table = Table(title=f"Explore Feed ({len(feeds)} items)")
            table.add_column("#", style="dim", width=3)
            table.add_column("Title", style="cyan", max_width=40)
            table.add_column("Author", style="green", max_width=15)
            table.add_column("Likes", style="red", justify="right")
            table.add_column("Note ID", style="dim")

            display_index = 0
            for item in _iter_dict_items(feeds):
                card = item.get("note_card", item.get("noteCard", {}))
                if not isinstance(card, dict):
                    continue
                display_index += 1
                u = card.get("user", {})
                interact = card.get("interact_info", card.get("interactInfo", {}))
                note_id = item.get("id", "")
                table.add_row(
                    str(display_index),
                    card.get("display_title", card.get("displayTitle", ""))[:40],
                    (
                        u.get("nickname", u.get("nick_name", ""))[:15]
                        if isinstance(u, dict)
                        else ""
                    ),
                    (
                        str(interact.get("liked_count", interact.get("likedCount", "0")))
                        if isinstance(interact, dict)
                        else "0"
                    ),
                    note_id,
                )

            console.print(table)
            console.print("\n[dim]Use `xhs read <Note ID>` to view details[/dim]")

    except Exception as e:
        err_console.print(f"[red]❌ Failed to get feed: {e}[/red]")
        sys.exit(1)


# ===== Topics =====

@cli.command()
@click.argument("keyword")
@click.option("--json", "as_json", is_flag=True, help="Output raw JSON")
def topics(keyword: str, as_json: bool):
    """Search for topics/hashtags."""
    try:
        with _get_client() as client:
            results = client.search_topics(keyword)

            if as_json:
                click.echo(json.dumps(results, indent=2, ensure_ascii=False))
                return

            if not results:
                console.print("[yellow]No topics found.[/yellow]")
                return

            table = Table(title=f"Topics: {keyword} ({len(results)} results)")
            table.add_column("#", style="dim", width=3)
            table.add_column("Topic", style="cyan", max_width=30)
            table.add_column("View Count", style="yellow", justify="right")
            table.add_column("Note Count", style="green", justify="right")
            table.add_column("ID", style="dim")

            display_index = 0
            for item in _iter_dict_items(results):
                display_index += 1
                # Topics may have different structure than notes
                name = (item.get("name", "") or
                        item.get("title", "") or
                        item.get("display_title", item.get("displayTitle", "")))
                topic_id = item.get("id", item.get("topicId", item.get("topic_id", "")))
                view_count = item.get("view_count", item.get("viewCount",
                             item.get("view_num", item.get("viewNum", ""))))
                note_count = item.get("note_count", item.get("noteCount",
                             item.get("note_num", item.get("noteNum", ""))))
                table.add_row(
                    str(display_index),
                    str(name)[:30],
                    str(view_count) if view_count else "-",
                    str(note_count) if note_count else "-",
                    str(topic_id),
                )

            console.print(table)

    except Exception as e:
        err_console.print(f"[red]❌ Failed to search topics: {e}[/red]")
        sys.exit(1)


# ===== Interactions =====

@cli.command()
@click.argument("note_id")
@click.option("--xsec-token", default="", help="xsec_token from search results")
@click.option("--undo", is_flag=True, help="Unlike instead of like")
def like(note_id: str, xsec_token: str, undo: bool):
    """Like or unlike a note."""
    _guard_mutations()
    # Auto-resolve xsec_token from cache if not provided
    if not xsec_token:
        xsec_token = load_xsec_token(note_id)
    try:
        with _get_client() as client:
            if undo:
                ok = client.unlike_note(note_id, xsec_token)
            else:
                ok = client.like_note(note_id, xsec_token)
            if ok:
                action = "Unliked" if undo else "Liked"
                console.print(f"[green]✅ {action} {note_id}[/green]")
            else:
                action = "Unlike" if undo else "Like"
                err_console.print(f"[red]❌ {action} failed for {note_id}[/red]")
                sys.exit(1)
    except Exception as e:
        err_console.print(f"[red]❌ Like failed: {e}[/red]")
        sys.exit(1)


@cli.command()
@click.argument("note_id")
@click.option("--xsec-token", default="", help="xsec_token from search results")
def unlike(note_id: str, xsec_token: str):
    """Unlike a note."""
    _guard_mutations()
    if not xsec_token:
        xsec_token = load_xsec_token(note_id)
    try:
        with _get_client() as client:
            ok = client.unlike_note(note_id, xsec_token)
            if ok:
                console.print(f"[green]✅ Unliked {note_id}[/green]")
            else:
                err_console.print(f"[red]❌ Unlike failed for {note_id}[/red]")
                sys.exit(1)
    except Exception as e:
        err_console.print(f"[red]❌ Unlike failed: {e}[/red]")
        sys.exit(1)


@cli.command()
@click.argument("note_id")
@click.option("--xsec-token", default="", help="xsec_token from search results")
@click.option("--undo", is_flag=True, help="Unfavorite instead of favorite")
def favorite(note_id: str, xsec_token: str, undo: bool):
    """Favorite or unfavorite a note."""
    _guard_mutations()
    # Auto-resolve xsec_token from cache if not provided
    if not xsec_token:
        xsec_token = load_xsec_token(note_id)
    try:
        with _get_client() as client:
            if undo:
                ok = client.unfavorite_note(note_id, xsec_token)
            else:
                ok = client.favorite_note(note_id, xsec_token)
            if ok:
                action = "Unfavorited" if undo else "Favorited"
                console.print(f"[green]✅ {action} {note_id}[/green]")
            else:
                action = "Unfavorite" if undo else "Favorite"
                err_console.print(f"[red]❌ {action} failed for {note_id}[/red]")
                sys.exit(1)
    except Exception as e:
        err_console.print(f"[red]❌ Favorite failed: {e}[/red]")
        sys.exit(1)


@cli.command()
@click.argument("note_id")
@click.option("--xsec-token", default="", help="xsec_token from search results")
def unfavorite(note_id: str, xsec_token: str):
    """Unfavorite (uncollect) a note."""
    _guard_mutations()
    if not xsec_token:
        xsec_token = load_xsec_token(note_id)
    try:
        with _get_client() as client:
            ok = client.unfavorite_note(note_id, xsec_token)
            if ok:
                console.print(f"[green]✅ Unfavorited {note_id}[/green]")
            else:
                err_console.print(f"[red]❌ Unfavorite failed for {note_id}[/red]")
                sys.exit(1)
    except Exception as e:
        err_console.print(f"[red]❌ Unfavorite failed: {e}[/red]")
        sys.exit(1)


@cli.command()
@click.argument("note_id")
@click.argument("content")
@click.option("--xsec-token", default="", help="xsec_token from search results")
def comment(note_id: str, content: str, xsec_token: str):
    """Post a comment on a note."""
    _guard_mutations()
    # Auto-resolve xsec_token from cache if not provided
    if not xsec_token:
        xsec_token = load_xsec_token(note_id)
    try:
        with _get_client() as client:
            ok = client.post_comment(note_id, content, xsec_token)
            if ok:
                console.print(f"[green]✅ Comment posted on {note_id}[/green]")
            else:
                err_console.print("[red]❌ Comment failed[/red]")
                sys.exit(1)
    except Exception as e:
        err_console.print(f"[red]❌ Comment failed: {e}[/red]")
        sys.exit(1)


@cli.command()
@click.option("--max", "max_count", default=50, help="Maximum number of favorites to fetch")
@click.option("--json", "as_json", is_flag=True, help="Output raw JSON")
def favorites(max_count: int, as_json: bool):
    """List your collected (favorited) notes."""
    try:
        with _get_client() as client:
            notes = client.get_favorites(max_count=max_count)

            if as_json:
                click.echo(json.dumps(notes, indent=2, ensure_ascii=False))
                return

            if not notes:
                console.print("[yellow]No favorites found.[/yellow]")
                return

            # Cache xsec_tokens for later use
            _cache_note_tokens(notes)

            table = Table(title=f"⭐ Favorites ({len(notes)} items)")
            table.add_column("#", style="dim", width=4)
            table.add_column("Title", style="bold", max_width=40)
            table.add_column("Author", max_width=16)
            table.add_column("Likes", justify="right", width=6)
            table.add_column("Note ID", style="dim")

            # Filter to dict-only items
            dict_notes = [n for n in notes if isinstance(n, dict)]
            for i, note in enumerate(dict_notes, 1):
                nid = note.get("noteId", note.get("note_id", note.get("id", "")))
                title = note.get("displayTitle", note.get("display_title", note.get("title", "")))
                # Extract author name
                user = note.get("user", note.get("noteUser", {}))
                author = (
                    user.get("nickname", user.get("nick_name", ""))
                    if isinstance(user, dict)
                    else ""
                )
                # Extract likes
                interact = note.get("interactInfo", note.get("interact_info", {}))
                likes = (
                    interact.get("likedCount", interact.get("liked_count", ""))
                    if isinstance(interact, dict)
                    else ""
                )
                # Note type indicator
                note_type = note.get("type", note.get("noteType", ""))
                type_icon = "📹" if note_type in ("video", "1") else "📷"

                table.add_row(str(i), f"{type_icon} {title}", author, str(likes), nid)

            console.print(table)
            console.print("\nUse `xhs read <Note ID>` to view details")

    except Exception as e:
        err_console.print(f"[red]❌ Failed to get favorites: {e}[/red]")
        sys.exit(1)


@cli.command()
@click.argument("title")
@click.option("--image", "images", multiple=True, required=True,
              type=click.Path(exists=True), help="Image file to upload (can be repeated)")
@click.option("--content", default="", help="Note body/description text")
@click.option("--json", "as_json", is_flag=True, help="Output publish result JSON")
def post(title: str, images: tuple[str, ...], content: str, as_json: bool):
    """Publish a new image note.

    \b
    Examples:
        xhs post "今日咖啡" --image coffee.jpg
        xhs post "旅行日记" --image d1.jpg --image d2.jpg --content "好开心！"
    """
    import os

    _guard_mutations()

    # Resolve to absolute paths
    abs_paths = [os.path.abspath(p) for p in images]

    console.print(f"[dim]Publishing note: {title}[/dim]")
    console.print(f"[dim]Images: {', '.join(os.path.basename(p) for p in abs_paths)}[/dim]")
    if content:
        console.print(f"[dim]Content: {content[:50]}{'...' if len(content) > 50 else ''}[/dim]")

    try:
        with _get_client() as client:
            result = client.publish_note(
                title=title,
                image_paths=abs_paths,
                content=content,
                return_detail=True,
            )
            if isinstance(result, dict):
                ok = bool(result.get("success", False))
                note_id = str(result.get("note_id", ""))
            else:
                ok = bool(result)
                note_id = ""

            if as_json:
                click.echo(
                    json.dumps(
                        {"success": ok, "note_id": note_id},
                        indent=2,
                        ensure_ascii=False,
                    )
                )
                if not ok:
                    sys.exit(1)
                return

            if ok:
                if note_id:
                    console.print(
                        f"[green]✅ Note published successfully! Note ID: {note_id}[/green]"
                    )
                else:
                    console.print("[green]✅ Note published successfully![/green]")
            else:
                err_console.print("[red]❌ Publish may have failed. Check your profile.[/red]")
                sys.exit(1)
    except FileNotFoundError as e:
        err_console.print(f"[red]❌ {e}[/red]")
        sys.exit(1)
    except Exception as e:
        err_console.print(f"[red]❌ Publish failed: {e}[/red]")
        sys.exit(1)


@cli.command()
@click.argument("note_id")
@click.option("--xsec-token", default="", help="xsec_token from search results")
def delete(note_id: str, xsec_token: str):
    """Delete a note by note ID."""
    _guard_mutations()
    if not xsec_token:
        xsec_token = load_xsec_token(note_id)
    try:
        with _get_client() as client:
            ok = client.delete_note(note_id, xsec_token)
            if ok:
                console.print(f"[green]✅ Deleted {note_id}[/green]")
            else:
                err_console.print(f"[red]❌ Delete failed for {note_id}[/red]")
                sys.exit(1)
    except Exception as e:
        err_console.print(f"[red]❌ Delete failed: {e}[/red]")
        sys.exit(1)


if __name__ == "__main__":
    cli()

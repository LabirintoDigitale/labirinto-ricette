"""Ricette condivise da Pinterest (o da un sito qualsiasi) salvate nei preferiti.

Un pin può rimandare a un sito di ricette (si legge la ricetta da lì) oppure
essere un video caricato su Pinterest: in quel caso si salvano titolo,
descrizione, foto, il video (mp4) e il parlato dei sottotitoli come procedimento.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
from typing import Any
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .scraper import HEADERS, _clean, _json_ld, _types, _walk, async_get_page, parse_recipe

URL_RE = re.compile(r"https?://[^\s<>\"']+")
PIN_ID_RE = re.compile(r"/pin/(?:[^/]*?-)?(\d{6,25})(?:/|$)")
PIN_HOST_RE = re.compile(r"(^|\.)pinterest\.[a-z.]+$|^pin\.it$")
HLS_RE = re.compile(r"/videos/[^/]+/hls/(.+?)\.m3u8$")
MOBILE_HEADERS = {
    **HEADERS,
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36"
    ),
}


def first_url(text: str) -> str:
    """Il primo link in un testo condiviso ("Guarda questo Pin… https://pin.it/xxx")."""
    match = URL_RE.search(text or "")
    if not match:
        raise HomeAssistantError("Nel testo condiviso non c'è un link")
    return match.group(0).rstrip(".,;)")


def is_pinterest(url: str) -> bool:
    return bool(PIN_HOST_RE.search(urlparse(url).hostname or ""))


async def _async_check_public(hass: HomeAssistant, url: str) -> None:
    """Niente indirizzi della rete locale: il link arriva da fuori."""
    host = urlparse(url).hostname or ""
    if not host:
        raise HomeAssistantError("Link non valido")
    infos = await hass.async_add_executor_job(socket.getaddrinfo, host, 443)
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise HomeAssistantError("Questo indirizzo non è un sito pubblico")


async def _async_pin_id(hass: HomeAssistant, url: str) -> str:
    """Numero del pin, seguendo il link breve pin.it (che rimanda a pinterest.it)."""
    for _ in range(5):
        if match := PIN_ID_RE.search(urlparse(url).path):
            return match.group(1)
        session = async_get_clientsession(hass)
        async with asyncio.timeout(20):
            async with session.get(url, headers=MOBILE_HEADERS, allow_redirects=False) as resp:
                location = resp.headers.get("Location")
        if not location:
            break
        url = location
    raise HomeAssistantError("Non riesco a trovare il pin in questo link")


def _pin_object(soup: BeautifulSoup, pin_id: str) -> dict[str, Any]:
    """I dati del pin stesso (non dei pin correlati) dal JSON della pagina."""
    found: dict[str, Any] = {}

    def walk(node: Any) -> None:
        if found:
            return
        if isinstance(node, dict):
            if str(node.get("id")) == pin_id and "images" in node:
                found.update(node)
                return
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    for script in soup.find_all("script", id=re.compile("^__PWS_")):
        try:
            walk(json.loads(script.string or ""))
        except ValueError:
            continue
    return found


def parse_pin(html: str, pin_url: str, pin_id: str = "") -> dict[str, Any]:
    """Titolo, testo, foto, video, sottotitoli e link d'origine dalla pagina del pin."""
    soup = BeautifulSoup(html, "html.parser")
    post: dict[str, Any] = {}
    video: dict[str, Any] = {}
    for data in _json_ld(soup):
        for node in _walk(data):
            types = _types(node)
            if "SocialMediaPosting" in types and not post:
                post = node
            elif "VideoObject" in types and not video:
                video = node
    pin = {
        "url": pin_url,
        # "Prosciutto board ideas | Healthy recipes, Food ideas": solo la prima parte
        "title": _clean(post.get("headline") or video.get("name")).split(" | ")[0],
        "description": _clean(post.get("articleBody") or video.get("description")),
        "image": post.get("image") or video.get("thumbnailUrl") or "",
        "video": "",
        "captions": "",
        "link": "",
    }
    if pin["description"] in ("Pagina del Pin", "Video Pinterest"):
        pin["description"] = ""
    content = video.get("contentUrl") or ""
    if content.endswith(".m3u8") and (m := HLS_RE.search(content)):
        # gli stream HLS hanno quasi sempre anche l'mp4 a 720p con lo stesso nome
        content = f"https://v1.pinimg.com/videos/mc/720p/{m.group(1)}.mp4"
    if content.endswith(".mp4"):
        pin["video"] = content
    caption = video.get("caption")
    if isinstance(caption, dict) and str(caption.get("contentUrl", "")).startswith("http"):
        pin["captions"] = caption["contentUrl"]
    # link al sito della ricetta, se il pin ne ha uno
    if pin_id:
        data = _pin_object(soup, pin_id)
        link = data.get("link") or ""
        if isinstance(link, str) and link.startswith("http") and not is_pinterest(link):
            pin["link"] = link
        if not pin["description"]:
            pin["description"] = _clean(data.get("closeup_unified_description") or data.get("description"))
    return pin


def vtt_text(vtt: str) -> list[str]:
    """Il parlato dei sottotitoli WebVTT, diviso in frasi."""
    lines = [
        line.strip()
        for line in vtt.splitlines()
        if line.strip() and "-->" not in line and not line.strip().isdigit() and line.strip() != "WEBVTT"
    ]
    text = " ".join(lines)
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if len(s.strip()) > 2]


async def async_import(hass: HomeAssistant, text: str) -> dict[str, Any]:
    """Ricetta da un link condiviso: pin di Pinterest o pagina di un sito di ricette."""
    url = first_url(text)
    if not is_pinterest(url):
        await _async_check_public(hass, url)
        html, final_url = await async_get_page(hass, url)
        recipe = await hass.async_add_executor_job(parse_recipe, html, final_url)
        if not recipe["ingredients"] and not recipe["steps"]:
            raise HomeAssistantError("In questa pagina non trovo una ricetta")
        return {"kind": "web", "url": final_url, "site": urlparse(final_url).hostname or "", "recipe": recipe}

    pin_id = await _async_pin_id(hass, url)
    pin_url = f"https://www.pinterest.com/pin/{pin_id}/"
    session = async_get_clientsession(hass)
    async with asyncio.timeout(30):
        async with session.get(pin_url, headers=MOBILE_HEADERS) as resp:
            resp.raise_for_status()
            html = await resp.text()
    pin = await hass.async_add_executor_job(parse_pin, html, pin_url, pin_id)

    recipe: dict[str, Any] = {
        "url": pin_url, "title": pin["title"] or "Pin di Pinterest", "description": pin["description"],
        "image": pin["image"], "yield": "", "times": {}, "ingredients": [], "steps": [],
    }
    # Il pin rimanda a un sito: se lì c'è la ricetta, ingredienti e passaggi vengono da lì
    if pin["link"]:
        try:
            await _async_check_public(hass, pin["link"])
            page, final = await async_get_page(hass, pin["link"])
            site_recipe = await hass.async_add_executor_job(parse_recipe, page, final)
            if site_recipe["ingredients"] or site_recipe["steps"]:
                recipe.update({k: v for k, v in site_recipe.items() if v and k != "url"})
                recipe["source"] = final
        except Exception:  # noqa: BLE001 - resta il contenuto del pin
            pass
    if not recipe["steps"] and pin["captions"]:
        try:
            async with asyncio.timeout(20):
                async with session.get(pin["captions"], headers=MOBILE_HEADERS) as resp:
                    resp.raise_for_status()
                    vtt = await resp.text()
            sentences = vtt_text(vtt)
            if sentences:
                recipe["steps"] = [{"heading": "Dal video"}] + [{"text": s, "images": []} for s in sentences]
        except Exception:  # noqa: BLE001 - sottotitoli non disponibili
            pass
    if pin["video"]:
        recipe["video"] = pin["video"]
    return {"kind": "pinterest", "url": pin_url, "site": "Pinterest", "recipe": recipe}


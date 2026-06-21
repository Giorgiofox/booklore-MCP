#!/usr/bin/env python3
"""MCP server per BookLore.

Espone tool per:
  - consigliare libri (ricerca per genere / autore / voto, elenco generi)
  - organizzare la libreria (crea shelf, assegna libri a shelf)

Auth: login username/password -> JWT access token (con refresh automatico).
Config via variabili d'ambiente (vedi .env.example).
"""
from __future__ import annotations

import os
import sys
import threading
from typing import Any, Optional

import httpx
from mcp.server.fastmcp import FastMCP

# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
BASE_URL = os.environ.get("BOOKLORE_URL", "http://localhost:6060").rstrip("/")
USERNAME = os.environ.get("BOOKLORE_USERNAME", "")
PASSWORD = os.environ.get("BOOKLORE_PASSWORD", "")
VERIFY_SSL = os.environ.get("BOOKLORE_VERIFY_SSL", "true").lower() not in ("0", "false", "no")
# Cache TTL (secondi) per l'elenco completo dei libri.
BOOKS_TTL = int(os.environ.get("BOOKLORE_BOOKS_TTL", "60"))
API = f"{BASE_URL}/api/v1"

if not USERNAME or not PASSWORD:
    print("ERRORE: BOOKLORE_USERNAME / BOOKLORE_PASSWORD non impostati.", file=sys.stderr)

mcp = FastMCP("booklore")


# --------------------------------------------------------------------------- #
# Client HTTP con auth + refresh
# --------------------------------------------------------------------------- #
class BookLoreClient:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._access: Optional[str] = None
        self._refresh: Optional[str] = None
        self._client = httpx.Client(timeout=30.0, verify=VERIFY_SSL)
        # Cache libri
        self._books_cache: Optional[list[dict]] = None
        self._books_at: float = 0.0

    # -- auth ------------------------------------------------------------- #
    def _login(self) -> None:
        r = self._client.post(
            f"{API}/auth/login",
            json={"username": USERNAME, "password": PASSWORD},
        )
        r.raise_for_status()
        data = r.json()
        self._access = data["accessToken"]
        self._refresh = data.get("refreshToken")

    def _do_refresh(self) -> bool:
        if not self._refresh:
            return False
        try:
            r = self._client.post(f"{API}/auth/refresh", json={"refreshToken": self._refresh})
            r.raise_for_status()
            data = r.json()
            self._access = data["accessToken"]
            self._refresh = data.get("refreshToken", self._refresh)
            return True
        except httpx.HTTPError:
            return False

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._access}"} if self._access else {}

    def request(self, method: str, path: str, **kw) -> httpx.Response:
        """Richiesta autenticata con login lazy + retry su 401."""
        with self._lock:
            if not self._access:
                self._login()
        url = f"{API}{path}"
        r = self._client.request(method, url, headers=self._headers(), **kw)
        if r.status_code == 401:
            with self._lock:
                if not self._do_refresh():
                    self._login()
            r = self._client.request(method, url, headers=self._headers(), **kw)
        r.raise_for_status()
        return r

    # -- books cache ------------------------------------------------------ #
    def all_books(self, force: bool = False) -> list[dict]:
        import time

        now = time.monotonic()
        if not force and self._books_cache is not None and (now - self._books_at) < BOOKS_TTL:
            return self._books_cache
        r = self.request("GET", "/books", params={"withDescription": "false"})
        books = r.json()
        self._books_cache = books
        self._books_at = now
        return books


client = BookLoreClient()


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _meta(book: dict) -> dict:
    return book.get("metadata") or {}


def _eff_rating(m: dict) -> Optional[float]:
    """Voto effettivo: metadata.rating, poi Goodreads, poi Amazon."""
    for k in ("rating", "goodreadsRating", "amazonRating"):
        v = m.get(k)
        if v is not None:
            return v
    return None


def _compact(book: dict) -> dict:
    m = _meta(book)
    return {
        "id": book.get("id"),
        "title": m.get("title") or book.get("title"),
        "authors": m.get("authors") or [],
        "categories": sorted(m.get("categories") or []),
        "tags": sorted(m.get("tags") or []),
        "rating": _eff_rating(m),
        "personalRating": book.get("personalRating"),
        "readStatus": book.get("readStatus"),
        "year": (m.get("publishedDate") or "")[:4] or None,
        "series": m.get("seriesName"),
        "language": m.get("language"),
    }


def _matches(book: dict, *, genre: Optional[str], author: Optional[str],
             title: Optional[str], query: Optional[str]) -> bool:
    m = _meta(book)
    cats = {c.lower() for c in (m.get("categories") or [])}
    tags = {t.lower() for t in (m.get("tags") or [])}
    moods = {x.lower() for x in (m.get("moods") or [])}
    authors = " ".join(m.get("authors") or []).lower()
    ttl = (m.get("title") or book.get("title") or "").lower()

    if genre:
        g = genre.lower()
        if not (any(g in c for c in cats) or any(g in t for t in tags) or any(g in x for x in moods)):
            return False
    if author and author.lower() not in authors:
        return False
    if title and title.lower() not in ttl:
        return False
    if query:
        q = query.lower()
        hay = " ".join([ttl, authors, " ".join(cats), " ".join(tags), m.get("seriesName") or ""]).lower()
        if q not in hay:
            return False
    return True


# --------------------------------------------------------------------------- #
# Tools — lettura / consigli
# --------------------------------------------------------------------------- #
@mcp.tool()
def list_genres(top: int = 100) -> dict[str, Any]:
    """Elenca i generi/categorie presenti nella libreria con il numero di libri.

    Usa questo per capire di cosa parlare quando si consiglia un libro per genere.
    """
    books = client.all_books()
    counts: dict[str, int] = {}
    for b in books:
        for c in _meta(b).get("categories") or []:
            counts[c] = counts.get(c, 0) + 1
    ordered = dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].lower()))[:top])
    return {"total_books": len(books), "genres": ordered}


@mcp.tool()
def search_books(
    genre: Optional[str] = None,
    author: Optional[str] = None,
    title: Optional[str] = None,
    query: Optional[str] = None,
    min_rating: Optional[float] = None,
    unread_only: bool = False,
    limit: int = 30,
) -> dict[str, Any]:
    """Cerca libri nella libreria per consigliarli.

    Parametri (tutti opzionali, combinabili):
      - genre: cerca tra categorie/tag/moods (match parziale, case-insensitive)
      - author: match parziale sull'autore
      - title: match parziale sul titolo
      - query: testo libero su titolo/autore/categorie/serie
      - min_rating: voto minimo (metadata.rating, scala ~0-5)
      - unread_only: solo libri non ancora letti (readStatus != READ)
      - limit: numero massimo di risultati (default 30)

    Ritorna libri in forma compatta, ordinati per voto decrescente.
    """
    books = client.all_books()
    out = []
    for b in books:
        if not _matches(b, genre=genre, author=author, title=title, query=query):
            continue
        if min_rating is not None:
            r = _eff_rating(_meta(b))
            if r is None or r < min_rating:
                continue
        if unread_only and (b.get("readStatus") == "READ"):
            continue
        out.append(_compact(b))
    out.sort(key=lambda x: (x.get("rating") is None, -(x.get("rating") or 0)))
    return {"count": len(out), "books": out[:limit]}


@mcp.tool()
def get_book(book_id: int) -> dict[str, Any]:
    """Dettaglio completo di un libro (incl. descrizione e voti) dato il suo id."""
    r = client.request("GET", f"/books/{book_id}", params={"withDescription": "true"})
    b = r.json()
    m = _meta(b)
    d = _compact(b)
    d.update({
        "subtitle": m.get("subtitle"),
        "publisher": m.get("publisher"),
        "publishedDate": m.get("publishedDate"),
        "pageCount": m.get("pageCount"),
        "description": m.get("description"),
        "isbn13": m.get("isbn13"),
        "moods": sorted(m.get("moods") or []),
        "goodreadsRating": m.get("goodreadsRating"),
        "amazonRating": m.get("amazonRating"),
        "shelves": [s.get("name") for s in (b.get("shelves") or [])],
    })
    return d


# --------------------------------------------------------------------------- #
# Tools — scrittura / organizzazione
# --------------------------------------------------------------------------- #
@mcp.tool()
def list_shelves() -> dict[str, Any]:
    """Elenca tutti gli shelf (scaffali) con id, nome e numero di libri."""
    r = client.request("GET", "/shelves")
    shelves = [
        {"id": s.get("id"), "name": s.get("name"),
         "bookCount": s.get("bookCount"), "public": s.get("publicShelf")}
        for s in r.json()
    ]
    return {"count": len(shelves), "shelves": shelves}


@mcp.tool()
def create_shelf(name: str, public: bool = False) -> dict[str, Any]:
    """Crea un nuovo shelf (scaffale). Ritorna lo shelf creato (con id).

    Se esiste già uno shelf con lo stesso nome, ritorna quello esistente
    invece di crearne un duplicato.
    """
    existing = client.request("GET", "/shelves").json()
    for s in existing:
        if (s.get("name") or "").strip().lower() == name.strip().lower():
            return {"created": False, "shelf": {"id": s.get("id"), "name": s.get("name")}}
    r = client.request("POST", "/shelves", json={"name": name, "publicShelf": public})
    s = r.json()
    return {"created": True, "shelf": {"id": s.get("id"), "name": s.get("name")}}


@mcp.tool()
def add_books_to_shelf(
    book_ids: list[int],
    shelf_id: Optional[int] = None,
    shelf_name: Optional[str] = None,
    create_if_missing: bool = True,
) -> dict[str, Any]:
    """Aggiunge uno o più libri a uno shelf.

    Indica lo shelf via `shelf_id` OPPURE via `shelf_name`.
    Se passi `shelf_name` e non esiste, viene creato (a meno di create_if_missing=False).
    """
    if shelf_id is None:
        if not shelf_name:
            raise ValueError("Serve shelf_id oppure shelf_name.")
        shelves = client.request("GET", "/shelves").json()
        match = next((s for s in shelves
                      if (s.get("name") or "").strip().lower() == shelf_name.strip().lower()), None)
        if match:
            shelf_id = match["id"]
        elif create_if_missing:
            created = client.request("POST", "/shelves", json={"name": shelf_name, "publicShelf": False}).json()
            shelf_id = created["id"]
        else:
            raise ValueError(f"Shelf '{shelf_name}' non trovato.")

    if not book_ids:
        raise ValueError("book_ids vuoto.")

    payload = {
        "bookIds": list(book_ids),
        "shelvesToAssign": [shelf_id],
        "shelvesToUnassign": [],
    }
    r = client.request("POST", "/books/shelves", json=payload)
    updated = r.json()
    return {
        "shelf_id": shelf_id,
        "assigned_count": len(book_ids),
        "books": [{"id": b.get("id"), "title": (b.get("metadata") or {}).get("title") or b.get("title")}
                  for b in updated if b.get("id") in set(book_ids)],
    }


# --------------------------------------------------------------------------- #
# Tools — invio a Kindle (funzione email nativa di BookLore)
# --------------------------------------------------------------------------- #
@mcp.tool()
def list_email_recipients() -> dict[str, Any]:
    """Elenca i destinatari email configurati in BookLore (es. indirizzi @kindle.com).

    Necessario per sapere a chi inviare un libro. Indica quale è il default.
    """
    r = client.request("GET", "/email/recipients")
    recs = [
        {"id": x.get("id"), "name": x.get("name"), "email": x.get("email"),
         "default": x.get("defaultRecipient")}
        for x in r.json()
    ]
    return {"count": len(recs), "recipients": recs}


def _resolve_recipient(recipient: str) -> int:
    recs = client.request("GET", "/email/recipients").json()
    rl = recipient.strip().lower()
    match = next((x for x in recs
                  if str(x.get("id")) == recipient
                  or (x.get("name") or "").strip().lower() == rl
                  or (x.get("email") or "").strip().lower() == rl), None)
    if not match:
        names = ", ".join(f"{x.get('name')} <{x.get('email')}>" for x in recs) or "(nessuno)"
        raise ValueError(f"Destinatario '{recipient}' non trovato. Disponibili: {names}")
    return match["id"]


def _default_provider_id() -> int:
    provs = client.request("GET", "/email/providers").json()
    if not provs:
        raise ValueError("Nessun provider email configurato in BookLore (Settings -> Email).")
    return next((p["id"] for p in provs if p.get("defaultProvider")), provs[0]["id"])


@mcp.tool()
def send_to_kindle(book_id: int, recipient: Optional[str] = None) -> dict[str, Any]:
    """Invia un libro al Kindle usando la funzione email nativa di BookLore.

    - Se `recipient` è omesso: usa il provider e il destinatario di default
      configurati in BookLore (invio rapido).
    - Se `recipient` è indicato (nome, email o id): invia a quel destinatario
      usando il provider di default.

    Prerequisiti lato BookLore: un provider email (SMTP) e almeno un
    destinatario (l'indirizzo @kindle.com) devono essere configurati,
    e l'indirizzo mittente va autorizzato in Amazon (Approved Personal
    Document E-mail List).
    """
    if recipient is None:
        client.request("POST", f"/email/book/{book_id}")
        return {"sent": True, "book_id": book_id, "recipient": "default"}

    recipient_id = _resolve_recipient(recipient)
    provider_id = _default_provider_id()
    client.request("POST", "/email/book", json={
        "bookId": book_id,
        "providerId": provider_id,
        "recipientId": recipient_id,
    })
    return {"sent": True, "book_id": book_id, "recipient_id": recipient_id, "provider_id": provider_id}


if __name__ == "__main__":
    mcp.run()

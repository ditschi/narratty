"""Links of a doc as a browser opens them: web URLs as written, doc pages on the site.

A relative link to another page (``../user-guide/spec.md#overlays``) is mapped to the
published site the way mkdocs builds it: ``site_url`` plus the page's path under
``docs_dir``, with ``use_directory_urls`` (``spec/`` instead of ``spec.html``).
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass
from pathlib import Path

from narratty.spec.markdown.source import mkdocs_config


class LinkError(ValueError):
    """A link that cannot be opened in a browser view."""


def resolve_link(href: str, doc: Path) -> str:
    """The URL a browser view opens for ``href``, written in the Markdown file ``doc``."""
    if "://" in href:
        return href
    if href.startswith(("mailto:", "tel:")):
        raise LinkError(f"{href} is not a web page")
    site = _Site.of(href, doc)
    try:
        page = doc.resolve().relative_to(site.docs_dir).as_posix()
    except ValueError as error:
        raise LinkError(f"{doc} is not under docs_dir {site.docs_dir}") from error
    path, _, anchor = href.partition("#")
    target = posixpath.normpath(posixpath.join(posixpath.dirname(page), path)) if path else page
    if target.startswith(".."):
        raise LinkError(f"{href} points outside docs_dir")
    url = site.url.rstrip("/") + "/" + _page_path(target, directory_urls=site.directory_urls)
    return url + (f"#{anchor}" if anchor else "")


@dataclass(frozen=True)
class _Site:
    """What mkdocs.yml says about the published site."""

    url: str
    docs_dir: Path
    directory_urls: bool

    @classmethod
    def of(cls, href: str, doc: Path) -> _Site:
        """The site ``doc`` is published on; ``href`` names the link that needs it."""
        found = mkdocs_config(doc)
        site_url = str(found[1].get("site_url") or "") if found else ""
        if found is None or not site_url:
            raise LinkError(f"{href} is relative; set site_url in mkdocs.yml or link the full URL")
        folder, data = found
        docs_dir = (folder / str(data.get("docs_dir", "docs"))).resolve()
        return cls(site_url, docs_dir, data.get("use_directory_urls", True) is not False)


def _page_path(target: str, *, directory_urls: bool) -> str:
    """``user-guide/spec.md`` as mkdocs publishes it."""
    if not target.endswith(".md"):
        return target
    stem = target.removesuffix(".md")
    if stem == "index" or stem.endswith("/index"):
        return stem.removesuffix("index")
    if stem.endswith("/README") or stem == "README":
        return stem.removesuffix("README")
    return f"{stem}/" if directory_urls else f"{stem}.html"

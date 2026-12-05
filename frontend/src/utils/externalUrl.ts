import type { MouseEvent } from "react";

const MOBILE_UA_RE = /Android|iPhone|iPad|iPod|Mobile/i;
const APP_LAUNCH_FALLBACK_MS = 1500;

export interface ExternalLinkTarget {
  webUrl: string;
  appUrl?: string;
}

export function isMobileBrowser(): boolean {
  if (typeof navigator === "undefined") return false;
  return MOBILE_UA_RE.test(navigator.userAgent || "");
}

function stripMarkdownDecorations(text: string): string {
  return text
    .replace(/\[([^\]]+)\]\([^)]+\)/g, "$1")
    .replace(/[*_`~]/g, "")
    .replace(/^\d+\.\s*/, "")
    .trim();
}

/**
 * Resolve desktop Douyin web URLs into mobile App URL Schemes (snssdk1128://)
 * plus mobile H5 fallbacks when the Douyin App is unavailable.
 */
export function resolveExternalTarget(
  href: string,
  fallbackQuery?: string
): ExternalLinkTarget {
  if (!isMobileBrowser()) {
    return { webUrl: href };
  }

  let parsed: URL;
  try {
    parsed = new URL(href);
  } catch {
    return { webUrl: href };
  }

  const host = parsed.hostname.toLowerCase();
  if (
    host !== "www.douyin.com" &&
    host !== "douyin.com" &&
    host !== "m.douyin.com" &&
    host !== "www.iesdouyin.com" &&
    host !== "iesdouyin.com"
  ) {
    return { webUrl: href };
  }

  const path = parsed.pathname;

  const videoMatch = path.match(/^\/(?:share\/)?video\/(\d+)/);
  if (videoMatch) {
    const id = videoMatch[1];
    return {
      appUrl: `snssdk1128://aweme/detail/${id}?refer=web`,
      webUrl: `https://m.douyin.com/share/video/${id}`,
    };
  }

  const noteMatch = path.match(/^\/(?:share\/)?note\/(\d+)/);
  if (noteMatch) {
    const id = noteMatch[1];
    return {
      appUrl: `snssdk1128://aweme/detail/${id}?refer=web`,
      webUrl: `https://m.douyin.com/share/note/${id}`,
    };
  }

  const searchMatch = path.match(/^\/search\/(.+)/);
  if (searchMatch) {
    let keyword = searchMatch[1];
    try {
      keyword = decodeURIComponent(keyword);
    } catch {
      // Keep raw segment if malformed
    }
    const cleanKeyword = keyword.trim();
    if (cleanKeyword) {
      const encoded = encodeURIComponent(cleanKeyword);
      return {
        appUrl: `snssdk1128://search?keyword=${encoded}`,
        webUrl: `https://so.douyin.com/s?keyword=${encoded}`,
      };
    }
    return {
      appUrl: "snssdk1128://search",
      webUrl: "https://m.douyin.com/share/billboard/",
    };
  }

  const hotMatch = path.match(/^\/hot\/(\d+)/);
  if (hotMatch) {
    const queryFromUrl =
      parsed.searchParams.get("keyword") || parsed.searchParams.get("word") || "";
    const keyword = queryFromUrl.trim() || stripMarkdownDecorations(fallbackQuery || "");
    if (keyword) {
      const encoded = encodeURIComponent(keyword);
      return {
        appUrl: `snssdk1128://search?keyword=${encoded}`,
        webUrl: `https://so.douyin.com/s?keyword=${encoded}`,
      };
    }
    return {
      appUrl: "snssdk1128://search/trending",
      webUrl: "https://m.douyin.com/share/billboard/",
    };
  }

  return { webUrl: href };
}

export function resolveExternalHref(href: string, fallbackQuery?: string): string {
  return resolveExternalTarget(href, fallbackQuery).webUrl;
}

/**
 * On mobile browsers, try launching the Douyin App via URL Scheme first,
 * and fall back to the mobile H5 page only if the page remains active.
 */
export function handleExternalLinkClick(
  e: MouseEvent<HTMLAnchorElement>,
  href: string,
  fallbackQuery?: string
): void {
  if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) {
    return;
  }

  const target = resolveExternalTarget(href, fallbackQuery);
  if (!target.appUrl || typeof window === "undefined") {
    return;
  }

  e.preventDefault();

  let settled = false;
  let timerId = 0;

  const cleanup = () => {
    if (timerId) {
      window.clearTimeout(timerId);
      timerId = 0;
    }
    document.removeEventListener("visibilitychange", onAppOpened);
    window.removeEventListener("pagehide", onLeave);
    window.removeEventListener("blur", onLeave);
  };

  const onAppOpened = () => {
    if (document.hidden || document.visibilityState === "hidden") {
      settled = true;
      cleanup();
    }
  };

  const onLeave = () => {
    settled = true;
    cleanup();
  };

  document.addEventListener("visibilitychange", onAppOpened);
  window.addEventListener("pagehide", onLeave);
  window.addEventListener("blur", onLeave);

  timerId = window.setTimeout(() => {
    if (!settled && !document.hidden) {
      cleanup();
      window.location.href = target.webUrl;
    }
  }, APP_LAUNCH_FALLBACK_MS);

  window.location.href = target.appUrl;
}

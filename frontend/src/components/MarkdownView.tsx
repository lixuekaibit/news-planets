import React, { useCallback, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { RotateCcw, X, ZoomIn, ZoomOut } from "lucide-react";
import { handleExternalLinkClick, resolveExternalHref } from "../utils/externalUrl";

interface MarkdownViewProps {
  content: string;
}

interface PreviewImage {
  src: string;
  alt: string;
}

const MIN_SCALE = 0.5;
const MAX_SCALE = 4;
const ZOOM_STEP = 0.25;

function clampScale(value: number): number {
  return Math.min(MAX_SCALE, Math.max(MIN_SCALE, Math.round(value * 100) / 100));
}

function ImageLightbox({
  image,
  onClose,
}: {
  image: PreviewImage;
  onClose: () => void;
}) {
  const [scale, setScale] = useState(1);
  const [offset, setOffset] = useState({ x: 0, y: 0 });
  const [dragging, setDragging] = useState(false);

  const viewportRef = useRef<HTMLDivElement>(null);
  const dragStartRef = useRef({ x: 0, y: 0 });
  const didDragRef = useRef(false);

  useEffect(() => {
    setScale(1);
    setOffset({ x: 0, y: 0 });
    setDragging(false);
  }, [image.src]);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        e.stopImmediatePropagation();
        onClose();
      }
    };
    window.addEventListener("keydown", onKeyDown, true);
    return () => window.removeEventListener("keydown", onKeyDown, true);
  }, [onClose]);

  const applyScale = useCallback((updater: (prev: number) => number) => {
    setScale((prev) => {
      const next = clampScale(updater(prev));
      if (next <= 1) {
        setOffset({ x: 0, y: 0 });
      }
      return next;
    });
  }, []);

  useEffect(() => {
    const el = viewportRef.current;
    if (!el) return;

    const onWheel = (e: WheelEvent) => {
      e.preventDefault();
      const delta = e.deltaY < 0 ? 0.15 : -0.15;
      applyScale((prev) => prev + delta);
    };

    el.addEventListener("wheel", onWheel, { passive: false });
    return () => el.removeEventListener("wheel", onWheel);
  }, [applyScale]);

  useEffect(() => {
    if (!dragging) return;

    const onMouseMove = (e: MouseEvent) => {
      didDragRef.current = true;
      setOffset({
        x: e.clientX - dragStartRef.current.x,
        y: e.clientY - dragStartRef.current.y,
      });
    };

    const onMouseUp = () => {
      setDragging(false);
    };

    window.addEventListener("mousemove", onMouseMove);
    window.addEventListener("mouseup", onMouseUp);
    return () => {
      window.removeEventListener("mousemove", onMouseMove);
      window.removeEventListener("mouseup", onMouseUp);
    };
  }, [dragging]);

  const handleReset = () => {
    setScale(1);
    setOffset({ x: 0, y: 0 });
  };

  const handleBackdropClick = (e: React.MouseEvent<HTMLDivElement>) => {
    if (didDragRef.current) {
      didDragRef.current = false;
      return;
    }
    if (e.target === e.currentTarget) {
      onClose();
    }
  };

  const handleImageMouseDown = (e: React.MouseEvent<HTMLImageElement>) => {
    didDragRef.current = false;
    if (scale <= 1) return;
    e.preventDefault();
    dragStartRef.current = {
      x: e.clientX - offset.x,
      y: e.clientY - offset.y,
    };
    setDragging(true);
  };

  const handleImageDoubleClick = (e: React.MouseEvent<HTMLImageElement>) => {
    e.stopPropagation();
    applyScale((prev) => (prev === 1 ? 2 : 1));
  };

  return createPortal(
    <div
      role="dialog"
      aria-modal="true"
      aria-label={image.alt || "图片预览"}
      onClick={handleBackdropClick}
      className="fixed inset-0 z-[100] flex flex-col bg-black/85 backdrop-blur-md select-none"
    >
      {/* Top toolbar */}
      <div
        onClick={(e) => e.stopPropagation()}
        className="flex items-center justify-between gap-4 px-4 sm:px-6 py-3.5 border-b border-white/10 bg-black/40"
      >
        <div className="min-w-0 truncate text-xs text-slate-300">
          {image.alt || "图片预览"}
        </div>

        <div className="flex items-center gap-1.5 shrink-0">
          <span className="min-w-[52px] text-center font-mono text-xs text-[#a6eef7]">
            {Math.round(scale * 100)}%
          </span>
          <button
            type="button"
            disabled={scale <= MIN_SCALE}
            onClick={() => applyScale((prev) => prev - ZOOM_STEP)}
            className="flex h-8 w-8 items-center justify-center rounded-full bg-white/10 text-slate-200 hover:bg-white/20 transition cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
            title="缩小 (-25%)"
            aria-label="缩小"
          >
            <ZoomOut className="h-4 w-4" />
          </button>
          <button
            type="button"
            disabled={scale >= MAX_SCALE}
            onClick={() => applyScale((prev) => prev + ZOOM_STEP)}
            className="flex h-8 w-8 items-center justify-center rounded-full bg-white/10 text-slate-200 hover:bg-white/20 transition cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
            title="放大 (+25%)"
            aria-label="放大"
          >
            <ZoomIn className="h-4 w-4" />
          </button>
          <button
            type="button"
            onClick={handleReset}
            className="inline-flex h-8 items-center gap-1 rounded-full bg-white/10 px-3 text-xs text-slate-200 hover:bg-white/20 transition cursor-pointer"
            title="重置为 1:1"
            aria-label="重置为 1:1"
          >
            <RotateCcw className="h-3.5 w-3.5" />
            <span>1:1</span>
          </button>
          <button
            type="button"
            onClick={onClose}
            className="ml-1 flex h-8 w-8 items-center justify-center rounded-full bg-white/10 text-slate-200 hover:bg-white/20 hover:text-white transition cursor-pointer"
            title="关闭预览 (Esc)"
            aria-label="关闭预览"
          >
            <X className="h-4 w-4" />
          </button>
        </div>
      </div>

      {/* Image viewport */}
      <div
        ref={viewportRef}
        onClick={handleBackdropClick}
        className="flex-1 overflow-hidden flex items-center justify-center p-4 sm:p-8"
      >
        <img
          src={image.src}
          alt={image.alt}
          draggable={false}
          onMouseDown={handleImageMouseDown}
          onDoubleClick={handleImageDoubleClick}
          onClick={(e) => e.stopPropagation()}
          style={{
            transform: `translate(${offset.x}px, ${offset.y}px) scale(${scale})`,
          }}
          className={`max-h-full max-w-full object-contain rounded-lg shadow-2xl ${
            dragging ? "" : "transition-transform duration-150 ease-out"
          } ${scale > 1 ? (dragging ? "cursor-grabbing" : "cursor-grab") : "cursor-zoom-in"}`}
        />
      </div>
    </div>,
    document.body
  );
}

function isSafeHref(href: string): boolean {
  return href.startsWith("https://") || href.startsWith("http://");
}

function isSafeMediaSrc(src: string): boolean {
  return (
    src.startsWith("https://") ||
    src.startsWith("http://") ||
    src.startsWith("/api/media/")
  );
}

type TableAlign = "left" | "center" | "right";

const ESCAPED_PIPE_TOKEN = "\u0000PIPE\u0000";

function splitTableRow(line: string): string[] {
  const safe = line.trim().replace(/\\\|/g, ESCAPED_PIPE_TOKEN);
  const stripped = safe.replace(/^\|/, "").replace(/\|$/, "");
  return stripped
    .split("|")
    .map((cell) => cell.replaceAll(ESCAPED_PIPE_TOKEN, "|").trim());
}

function parseTableSeparator(line: string): TableAlign[] | null {
  if (!line.includes("|")) return null;
  const cells = splitTableRow(line);
  if (cells.length === 0) return null;

  const alignments: TableAlign[] = [];
  for (const cell of cells) {
    if (!/^:?-{1,}:?$/.test(cell)) {
      return null;
    }
    if (cell.startsWith(":") && cell.endsWith(":")) {
      alignments.push("center");
    } else if (cell.endsWith(":")) {
      alignments.push("right");
    } else {
      alignments.push("left");
    }
  }
  return alignments;
}

function isTableStart(lines: string[], index: number): boolean {
  if (index + 1 >= lines.length) return false;
  const headerLine = lines[index].trim();
  const sepLine = lines[index + 1].trim();
  if (!headerLine.includes("|")) return false;
  return parseTableSeparator(sepLine) !== null;
}

function alignClass(align: TableAlign | undefined): string {
  if (align === "center") return "text-center";
  if (align === "right") return "text-right";
  return "text-left";
}

function renderInline(
  text: string,
  onImageClick: (src: string, alt: string) => void,
  fallbackQuery?: string
): React.ReactNode[] {
  const nodes: React.ReactNode[] = [];
  // Matches ![alt](src), [label](url), **bold**, `code`, *italic*
  const pattern =
    /(!\[([^\]]*)\]\(([^)\s]+)\)|\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)|\*\*([^*]+)\*\*|`([^`]+)`|\*([^*]+)\*)/g;
  let lastIndex = 0;
  let match: RegExpExecArray | null;
  let key = 0;

  while ((match = pattern.exec(text)) !== null) {
    if (match.index > lastIndex) {
      nodes.push(text.slice(lastIndex, match.index));
    }
    if (match[3] !== undefined && isSafeMediaSrc(match[3])) {
      const src = match[3];
      const alt = match[2] || "图片";
      nodes.push(
        <img
          key={key++}
          src={src}
          alt={alt}
          loading="lazy"
          decoding="async"
          title="点击放大查看"
          onClick={() => onImageClick(src, alt)}
          className="my-2 max-h-[480px] rounded-xl border border-white/12 object-contain cursor-zoom-in hover:brightness-105 transition"
        />
      );
    } else if (match[4] && match[5] && isSafeHref(match[5])) {
      const rawHref = match[5];
      nodes.push(
        <a
          key={key++}
          href={resolveExternalHref(rawHref, fallbackQuery)}
          target="_blank"
          rel="noopener noreferrer"
          onClick={(e) => handleExternalLinkClick(e, rawHref, fallbackQuery)}
          className="text-[#79dce8] underline decoration-[#79dce8]/40 underline-offset-4 hover:text-white hover:decoration-white transition"
        >
          {match[4]}
        </a>
      );
    } else if (match[6]) {
      nodes.push(
        <strong key={key++} className="font-semibold text-white">
          {match[6]}
        </strong>
      );
    } else if (match[7]) {
      nodes.push(
        <code
          key={key++}
          className="rounded bg-white/10 px-1.5 py-0.5 text-[12px] font-mono text-[#a6eef7]"
        >
          {match[7]}
        </code>
      );
    } else if (match[8]) {
      nodes.push(
        <em key={key++} className="italic text-slate-200">
          {match[8]}
        </em>
      );
    }
    lastIndex = pattern.lastIndex;
  }

  if (lastIndex < text.length) {
    nodes.push(text.slice(lastIndex));
  }
  return nodes;
}

export function MarkdownView({ content }: MarkdownViewProps) {
  const [previewImage, setPreviewImage] = useState<PreviewImage | null>(null);

  const openPreview = useCallback((src: string, alt: string) => {
    setPreviewImage({ src, alt });
  }, []);

  const lines = content.replace(/\r\n/g, "\n").split("\n");
  const elements: React.ReactNode[] = [];
  let i = 0;
  let key = 0;
  let currentSectionTopic = "";

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();

    if (!trimmed) {
      i++;
      continue;
    }

    // Fenced code block
    if (trimmed.startsWith("```")) {
      const codeLines: string[] = [];
      i++;
      while (i < lines.length && !lines[i].trim().startsWith("```")) {
        codeLines.push(lines[i]);
        i++;
      }
      i++; // skip closing fence
      elements.push(
        <pre
          key={key++}
          className="my-3 overflow-x-auto rounded-xl bg-black/40 border border-white/10 p-3.5 text-xs font-mono text-slate-200 leading-relaxed"
        >
          <code>{codeLines.join("\n")}</code>
        </pre>
      );
      continue;
    }

    // Horizontal rule
    if (/^(-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      elements.push(<hr key={key++} className="my-4 border-white/12" />);
      i++;
      continue;
    }

    // Standalone image block
    const imgMatch = trimmed.match(/^!\[([^\]]*)\]\(([^)\s]+)\)$/);
    if (imgMatch && isSafeMediaSrc(imgMatch[2])) {
      const src = imgMatch[2];
      const alt = imgMatch[1] || "图片";
      elements.push(
        <figure
          key={key++}
          className="my-3.5 overflow-hidden rounded-2xl border border-white/12 bg-black/25 p-1.5"
        >
          <img
            src={src}
            alt={alt}
            loading="lazy"
            decoding="async"
            title="点击放大查看"
            onClick={() => openPreview(src, alt)}
            className="mx-auto max-h-[480px] w-auto rounded-xl object-contain cursor-zoom-in hover:brightness-105 transition"
          />
        </figure>
      );
      i++;
      continue;
    }

    // Headings
    const hMatch = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (hMatch) {
      const level = hMatch[1].length;
      if (level <= 2) {
        currentSectionTopic = "";
      } else {
        currentSectionTopic = hMatch[2];
      }
      const body = renderInline(hMatch[2], openPreview, currentSectionTopic);
      if (level === 1) {
        elements.push(
          <h1
            key={key++}
            className="mt-1 mb-3 text-lg sm:text-xl font-semibold text-white leading-snug"
          >
            {body}
          </h1>
        );
      } else if (level === 2) {
        elements.push(
          <h2
            key={key++}
            className="mt-5 mb-2 text-sm sm:text-[15px] font-semibold text-[#a6eef7] tracking-wide flex items-center gap-2"
          >
            <span className="h-3.5 w-1 rounded-full bg-[#79dce8]" />
            <span>{body}</span>
          </h2>
        );
      } else {
        elements.push(
          <h3 key={key++} className="mt-3.5 mb-1.5 text-sm font-semibold text-white/95">
            {body}
          </h3>
        );
      }
      i++;
      continue;
    }

    // Blockquote
    if (trimmed.startsWith(">")) {
      const quoteLines: string[] = [];
      while (i < lines.length && lines[i].trim().startsWith(">")) {
        quoteLines.push(lines[i].trim().replace(/^>\s?/, ""));
        i++;
      }
      elements.push(
        <blockquote
          key={key++}
          className="my-3 border-l-2 border-[#79dce8]/60 bg-white/[0.04] rounded-r-xl px-4 py-2.5 text-xs sm:text-sm text-slate-200/90 leading-relaxed"
        >
          {renderInline(quoteLines.join(" "), openPreview)}
        </blockquote>
      );
      continue;
    }

    // Unordered list
    if (/^[-*+]\s+/.test(trimmed)) {
      const listItems: string[] = [];
      while (i < lines.length && /^[-*+]\s+/.test(lines[i].trim())) {
        listItems.push(lines[i].trim().replace(/^[-*+]\s+/, ""));
        i++;
      }
      elements.push(
        <ul key={key++} className="my-2.5 space-y-1.5 pl-4 list-disc marker:text-[#79dce8]">
          {listItems.map((li, idx) => (
            <li key={idx} className="text-xs sm:text-[13.5px] text-slate-200/90 leading-relaxed">
              {renderInline(li, openPreview)}
            </li>
          ))}
        </ul>
      );
      continue;
    }

    // Ordered list
    if (/^\d+\.\s+/.test(trimmed)) {
      const listItems: string[] = [];
      while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
        listItems.push(lines[i].trim().replace(/^\d+\.\s+/, ""));
        i++;
      }
      elements.push(
        <ol key={key++} className="my-2.5 space-y-1.5 pl-5 list-decimal marker:text-[#79dce8]">
          {listItems.map((li, idx) => (
            <li key={idx} className="text-xs sm:text-[13.5px] text-slate-200/90 leading-relaxed">
              {renderInline(li, openPreview)}
            </li>
          ))}
        </ol>
      );
      continue;
    }

    // GFM Table
    if (isTableStart(lines, i)) {
      const headers = splitTableRow(lines[i]);
      const alignments = parseTableSeparator(lines[i + 1]) || [];
      i += 2;
      const rows: string[][] = [];
      while (
        i < lines.length &&
        lines[i].trim() &&
        lines[i].includes("|") &&
        !lines[i].trim().startsWith("#") &&
        !lines[i].trim().startsWith(">") &&
        !lines[i].trim().startsWith("```")
      ) {
        rows.push(splitTableRow(lines[i]));
        i++;
      }

      elements.push(
        <div
          key={key++}
          className="my-3.5 overflow-x-auto rounded-2xl border border-white/12 bg-black/25"
        >
          <table className="w-full border-collapse text-xs sm:text-[13px]">
            <thead>
              <tr className="border-b border-white/12 bg-white/[0.08] text-[#a6eef7]">
                {headers.map((header, colIdx) => (
                  <th
                    key={colIdx}
                    className={`px-3.5 py-2.5 font-semibold whitespace-nowrap ${alignClass(
                      alignments[colIdx]
                    )}`}
                  >
                    {renderInline(header, openPreview)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((row, rowIdx) => {
                const rowTopic = row.length >= 2 ? row[1] ?? "" : "";
                return (
                <tr
                  key={rowIdx}
                  className="border-b border-white/[0.06] last:border-b-0 hover:bg-white/[0.06] transition-colors"
                >
                  {headers.map((_, colIdx) => (
                    <td
                      key={colIdx}
                      className={`px-3.5 py-2 text-slate-200/90 ${alignClass(
                        alignments[colIdx]
                      )}`}
                    >
                      {renderInline(row[colIdx] ?? "", openPreview, rowTopic)}
                    </td>
                  ))}
                </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      );
      continue;
    }

    // Regular paragraph
    const paraLines: string[] = [trimmed];
    i++;
    while (
      i < lines.length &&
      lines[i].trim() &&
      !lines[i].trim().startsWith("#") &&
      !lines[i].trim().startsWith(">") &&
      !lines[i].trim().startsWith("```") &&
      !/^[-*+]\s+/.test(lines[i].trim()) &&
      !/^\d+\.\s+/.test(lines[i].trim()) &&
      !/^!\[[^\]]*\]\([^)\s]+\)$/.test(lines[i].trim()) &&
      !/^(-{3,}|\*{3,}|_{3,})$/.test(lines[i].trim()) &&
      !isTableStart(lines, i)
    ) {
      paraLines.push(lines[i].trim());
      i++;
    }
    elements.push(
      <p key={key++} className="my-2.5 text-xs sm:text-[13.5px] text-slate-200/90 leading-relaxed">
        {renderInline(paraLines.join(" "), openPreview, currentSectionTopic)}
      </p>
    );
  }

  return (
    <div className="markdown-body">
      {elements}
      {previewImage && (
        <ImageLightbox image={previewImage} onClose={() => setPreviewImage(null)} />
      )}
    </div>
  );
}

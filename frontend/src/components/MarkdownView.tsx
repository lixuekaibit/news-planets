import React from "react";

interface MarkdownViewProps {
  content: string;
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

function renderInline(text: string): React.ReactNode[] {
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
      nodes.push(
        <img
          key={key++}
          src={match[3]}
          alt={match[2] || "图片"}
          loading="lazy"
          className="my-2 max-h-[480px] rounded-xl border border-white/12 object-contain"
        />
      );
    } else if (match[4] && match[5] && isSafeHref(match[5])) {
      nodes.push(
        <a
          key={key++}
          href={match[5]}
          target="_blank"
          rel="noopener noreferrer"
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
  const lines = content.replace(/\r\n/g, "\n").split("\n");
  const elements: React.ReactNode[] = [];
  let i = 0;
  let key = 0;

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
      elements.push(
        <figure
          key={key++}
          className="my-3.5 overflow-hidden rounded-2xl border border-white/12 bg-black/25 p-1.5"
        >
          <img
            src={imgMatch[2]}
            alt={imgMatch[1] || "图片"}
            loading="lazy"
            className="mx-auto max-h-[480px] w-auto rounded-xl object-contain"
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
      const body = renderInline(hMatch[2]);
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
          {renderInline(quoteLines.join(" "))}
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
              {renderInline(li)}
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
              {renderInline(li)}
            </li>
          ))}
        </ol>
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
      !/^(-{3,}|\*{3,}|_{3,})$/.test(lines[i].trim())
    ) {
      paraLines.push(lines[i].trim());
      i++;
    }
    elements.push(
      <p key={key++} className="my-2.5 text-xs sm:text-[13.5px] text-slate-200/90 leading-relaxed">
        {renderInline(paraLines.join(" "))}
      </p>
    );
  }

  return <div className="markdown-body">{elements}</div>;
}

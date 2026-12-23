import React from 'react';

const MARK_TAG_RE = /(<mark>|<\/mark>)/gi;

/**
 * Safely render search titles/snippets containing <mark>...</mark> highlights
 * as React nodes, eliminating XSS risk from untrusted crawled HTML.
 */
export function renderHighlightedText(text?: string | null): React.ReactNode {
  if (!text) return null;
  const parts = text.split(MARK_TAG_RE);
  const nodes: React.ReactNode[] = [];
  let inMark = false;

  parts.forEach((part, idx) => {
    const lower = part.toLowerCase();
    if (lower === '<mark>') {
      inMark = true;
      return;
    }
    if (lower === '</mark>') {
      inMark = false;
      return;
    }
    if (!part) return;
    if (inMark) {
      nodes.push(
        <mark key={idx} className="bg-[#f3d9a4]/60 text-inherit rounded px-0.5">
          {part}
        </mark>
      );
    } else {
      nodes.push(<React.Fragment key={idx}>{part}</React.Fragment>);
    }
  });

  return nodes;
}

/**
 * Allow only http/https destinations so javascript: or data: URIs cannot execute.
 */
export function getSafeHttpUrl(rawUrl?: string | null): string {
  if (!rawUrl) return '#';
  try {
    const parsed = new URL(rawUrl.trim());
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
      return parsed.href;
    }
  } catch {
    // Reject malformed URLs
  }
  return '#';
}

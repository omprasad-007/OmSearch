import { describe, it, expect } from 'vitest';
import { render } from '@testing-library/react';
import { renderHighlightedText, getSafeHttpUrl } from './safeHighlight';

describe('safeHighlight utilities', () => {
  it('renders <mark> segments safely as React mark elements', () => {
    const { container } = render(
      <p>{renderHighlightedText('Learn <mark>Python</mark> and <mark>FastAPI</mark> today.')}</p>
    );
    const marks = container.querySelectorAll('mark');
    expect(marks.length).toBe(2);
    expect(marks[0].textContent).toBe('Python');
    expect(marks[1].textContent).toBe('FastAPI');
    expect(container.textContent).toBe('Learn Python and FastAPI today.');
  });

  it('neutralizes injected script and img onerror payloads as literal text', () => {
    const payload = '<script>alert(1)</script><img src=x onerror=alert(2)><mark>Safe</mark>';
    const { container } = render(<div>{renderHighlightedText(payload)}</div>);
    expect(container.querySelector('script')).toBeNull();
    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelectorAll('mark').length).toBe(1);
    expect(container.textContent).toContain('<script>alert(1)</script>');
    expect(container.textContent).toContain('<img src=x onerror=alert(2)>');
  });

  it('returns null for null/undefined/empty strings', () => {
    expect(renderHighlightedText(null)).toBeNull();
    expect(renderHighlightedText(undefined)).toBeNull();
    expect(renderHighlightedText('')).toBeNull();
  });

  it('allows only http and https URLs and blocks javascript/data/vbscript URIs', () => {
    expect(getSafeHttpUrl('https://docs.python.org/3/')).toBe('https://docs.python.org/3/');
    expect(getSafeHttpUrl('http://example.com/page?a=1')).toBe('http://example.com/page?a=1');
    expect(getSafeHttpUrl('javascript:alert(1)')).toBe('#');
    expect(getSafeHttpUrl('JAVASCRIPT:alert(1)')).toBe('#');
    expect(getSafeHttpUrl('data:text/html,<script>alert(1)</script>')).toBe('#');
    expect(getSafeHttpUrl('vbscript:msgbox(1)')).toBe('#');
    expect(getSafeHttpUrl('not a valid url')).toBe('#');
    expect(getSafeHttpUrl('')).toBe('#');
    expect(getSafeHttpUrl(null)).toBe('#');
  });
});

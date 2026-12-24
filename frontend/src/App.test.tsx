import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import App from './App';
import * as api from './api';

describe('OM Search Frontend', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.history.pushState({}, '', '/');
    // Default mock stats
    vi.spyOn(api, 'fetchStats').mockResolvedValue({
      total_documents: 40,
      index_name: 'om_documents_v1',
      index_alias: 'om_documents',
      status: 'online',
      domains_count: 8,
      top_domains: [{ domain: 'en.wikipedia.org', doc_count: 30 }],
    });
  });

  it('renders OM Search homepage with brand emblem and editorial headline', () => {
    render(<App />);
    expect(screen.getAllByText('OM Search').length).toBeGreaterThan(0);
    expect(screen.getByText(/Find what matters/i)).toBeDefined();
    expect(screen.getByText(/Search the web/i)).toBeDefined();
  });

  it('renders search omnibar and suggestion examples', () => {
    render(<App />);
    const input = screen.getByPlaceholderText(/Search anything on the web/i);
    expect(input).toBeDefined();
    expect(screen.getByText('Quantum mechanics')).toBeDefined();
  });

  it('executes search and displays results on submit', async () => {
    vi.spyOn(api, 'fetchSearch').mockResolvedValue({
      query: 'python',
      total: 1,
      page: 1,
      size: 10,
      total_pages: 1,
      took_ms: 18.0,
      is_early_index: true,
      results: [
        {
          id: 'test1',
          url: 'https://docs.python.org/3/tutorial',
          canonical_url: 'https://docs.python.org/3/tutorial',
          domain: 'docs.python.org',
          title: 'Python Tutorial',
          snippet: 'An informal introduction to Python.',
          language: 'en',
          score: 3.5,
          document_type: 'documentation',
          highlights: [],
        },
      ],
    });

    render(<App />);
    const input = screen.getByPlaceholderText(/Search anything on the web/i);
    fireEvent.change(input, { target: { value: 'python' } });
    fireEvent.submit(input.closest('form')!);

    await waitFor(() => {
      expect(screen.getByText('Python Tutorial')).toBeDefined();
      expect(screen.getByText(/docs.python.org/i)).toBeDefined();
      expect(screen.getByText(/1 results for "python"/i)).toBeDefined();
    });
  });

  it('displays empty state when no documents match query', async () => {
    vi.spyOn(api, 'fetchSearch').mockResolvedValue({
      query: 'nonexistentterm',
      total: 0,
      page: 1,
      size: 10,
      total_pages: 0,
      took_ms: 2.1,
      is_early_index: true,
      results: [],
    });

    render(<App />);
    const input = screen.getByPlaceholderText(/Search anything on the web/i);
    fireEvent.change(input, { target: { value: 'nonexistentterm' } });
    fireEvent.submit(input.closest('form')!);

    await waitFor(() => {
      expect(screen.getByText(/No indexed results found/i)).toBeDefined();
    });
  });

  it('hydrates filters from URL params and displays Knowledge Summary card with headings outline', async () => {
    window.history.pushState(
      {},
      '',
      '/?q=Quantum+mechanics&p=1&mode=keyword&domain=en.wikipedia.org&lang=en&to=2026-12-31&safe=false'
    );
    const searchSpy = vi.spyOn(api, 'fetchSearch').mockResolvedValue({
      query: 'Quantum mechanics',
      total: 1,
      page: 1,
      size: 10,
      total_pages: 1,
      took_ms: 9.5,
      is_early_index: true,
      results: [
        {
          id: 'wiki-qm',
          url: 'https://en.wikipedia.org/wiki/Quantum_mechanics',
          canonical_url: 'https://en.wikipedia.org/wiki/Quantum_mechanics',
          domain: 'en.wikipedia.org',
          title: 'Quantum mechanics',
          snippet: 'Quantum mechanics is a fundamental theory in physics.',
          language: 'en',
          score: 1.85,
          document_type: 'encyclopedia',
          headings: ['History', 'Mathematical formulation', 'Applications'],
          highlights: [],
          published_at: '2026-01-10T00:00:00Z',
        },
      ],
    });

    render(<App />);
    await waitFor(() => {
      expect(searchSpy).toHaveBeenCalledWith(
        'Quantum mechanics',
        1,
        10,
        'en.wikipedia.org',
        expect.objectContaining({
          mode: 'keyword',
          domain: 'en.wikipedia.org',
          lang: 'en',
          dateTo: '2026-12-31',
          safeSearch: false,
        })
      );
      expect(screen.getByLabelText('Knowledge Summary')).toBeDefined();
      expect(screen.getByText('Section Outline')).toBeDefined();
      expect(screen.getByText('Mathematical formulation')).toBeDefined();
    });
  });

  it('shows actionable zero-result recovery chips for active filters, quotes, and non-hybrid mode', async () => {
    window.history.pushState({}, '', '/?q=%22obscure+phrase%22&mode=keyword&domain=example.org');
    vi.spyOn(api, 'fetchSearch').mockResolvedValue({
      query: '"obscure phrase"',
      total: 0,
      page: 1,
      size: 10,
      total_pages: 0,
      took_ms: 1.2,
      is_early_index: true,
      results: [],
    });

    render(<App />);
    await waitFor(() => {
      expect(screen.getByText(/No indexed results found/i)).toBeDefined();
      expect(screen.getAllByText('Clear filters').length).toBeGreaterThanOrEqual(2);
      expect(screen.getByText('Switch to Hybrid')).toBeDefined();
      expect(screen.getByText('Search without quotes')).toBeDefined();
    });
  });
});

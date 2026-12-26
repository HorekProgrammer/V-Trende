import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import HomePage from '../../src/pages/HomePage';

global.fetch = vi.fn();

describe('Интеграционный тест: Лента на главной странице', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    delete window.__VCHARTE_INITIAL_DATA__;
  });

  it('сохраняет рейтинг из SSR после недоступности API', async () => {
    window.__VCHARTE_INITIAL_DATA__ = {
      homeFeed: {
        global: [{ key: '1', title: 'Лидер рейтинга', rank: 1 }],
        new: [], legendary: [], top3: [],
      },
    };
    global.fetch.mockRejectedValueOnce(new Error('API unavailable'));

    await act(async () => {
      render(<MemoryRouter><HomePage /></MemoryRouter>);
    });

    expect(global.fetch).toHaveBeenCalledWith('/api/v1/feed', expect.anything());
    expect(screen.getAllByText('Лидер рейтинга').length).toBeGreaterThan(0);
    expect(document.querySelector('.data-state--error')).not.toBeInTheDocument();
  });

  it('должен показывать загрузку, а затем карточки трендов', async () => {
    const mockFeedData = {
      global: [{ key: '1', title: 'Тестовый тренд 1', subtitle: 'Музыка', rank: 1 }],
      new: [], legendary: [], top3: []
    };

    global.fetch.mockResolvedValue({
      ok: true,
      json: () => Promise.resolve(mockFeedData),
    });

    render(
      <MemoryRouter>
        <HomePage />
      </MemoryRouter>
    );

    expect(screen.getByText('Загрузка…')).toBeInTheDocument();

    const trendTitles = await screen.findAllByText('Тестовый тренд 1');
    expect(trendTitles.length).toBeGreaterThan(0);
  });
});

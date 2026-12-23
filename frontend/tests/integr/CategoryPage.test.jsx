import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Routes, Route } from 'react-router-dom';
import CategoryPage from '../../src/pages/CategoryPage';

globalThis.fetch = vi.fn();

describe('Интеграционный тест: Страница категории и фильтрация', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    delete window.__VCHARTE_INITIAL_DATA__;
  });

  const setupFetchMock = (items = []) => {
    globalThis.fetch.mockImplementation((url) => {
      if (url.includes('/weeks')) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve([]) });
      }
      if (url.includes('/trends')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ weekStart: '2026-11-16', items }),
        });
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
    });
  };

  it('должен запрашивать данные с сортировкой по новизне при клике на фильтр', async () => {
    setupFetchMock([{ key: '1', title: 'Тестовая игра', genre: 'Экшен' }]);

    render(
      <MemoryRouter initialEntries={['/category/games']}>
        <Routes>
          <Route path="/category/:name" element={<CategoryPage />} />
        </Routes>
      </MemoryRouter>
    );

    await screen.findByText('Тестовая игра');
    await userEvent.click(screen.getByText('По новизне'));

    await waitFor(() => {
      expect(globalThis.fetch).toHaveBeenCalledWith(
        expect.stringContaining('sort=new'),
        expect.anything()
      );
    });
  });

  it('должен фильтровать карточки при выборе жанра', async () => {
    setupFetchMock([
      { key: '1', title: 'Игра Экшен', genre: 'Экшен' },
      { key: '2', title: 'Игра Стратегия', genre: 'Стратегия' },
    ]);

    render(
      <MemoryRouter initialEntries={['/category/games']}>
        <Routes>
          <Route path="/category/:name" element={<CategoryPage />} />
        </Routes>
      </MemoryRouter>
    );

    expect(await screen.findByText('Игра Экшен')).toBeInTheDocument();
    expect(screen.getByText('Игра Стратегия')).toBeInTheDocument();

    await userEvent.click(screen.getByText('Экшен'));

    expect(screen.queryByText('Игра Стратегия')).not.toBeInTheDocument();
    expect(screen.getByText('Игра Экшен')).toBeInTheDocument();
  });

  it('должен показывать заглушку, если нет данных', async () => {
    setupFetchMock([]); 

    render(
      <MemoryRouter initialEntries={['/category/games']}>
        <Routes>
          <Route path="/category/:name" element={<CategoryPage />} />
        </Routes>
      </MemoryRouter>
    );

    expect(await screen.findByText('В этой категории пока нет данных')).toBeInTheDocument();
  });

  it('открывает архив из SSR и листает только опубликованные недели', async () => {
    window.__VCHARTE_INITIAL_DATA__ = {
      'publishedWeeks:games': ['2026-11-30', '2026-11-16', '2026-11-09'],
      'category:games:2026-11-16': {
        weekStart: '2026-11-16',
        items: [{ key: '17', title: 'Игра из архива' }],
      },
    };
    globalThis.fetch.mockResolvedValue({
      ok: true,
      json: async () => ({ weekStart: '2026-11-09', items: [{ key: '18', title: 'Другая неделя' }] }),
    });

    render(
      <MemoryRouter initialEntries={['/category/games?week=2026-11-16']}>
        <Routes>
          <Route path="/category/:name" element={<CategoryPage />} />
        </Routes>
      </MemoryRouter>
    );

    expect(screen.getByText('Игра из архива')).toBeInTheDocument();
    expect(globalThis.fetch).not.toHaveBeenCalled();
    expect(document.querySelector('link[rel="canonical"]').href)
      .toBe('https://vcharte.com/category/games?week=2026-11-16');
    expect(screen.getByRole('link', { name: 'Следующая неделя' }))
      .toHaveAttribute('href', '/category/games');
    const older = screen.getByRole('link', { name: 'Предыдущая неделя' });
    expect(older).toHaveAttribute('href', '/category/games?week=2026-11-09');
    const archive = within(screen.getByRole('navigation', { name: 'Архив по неделям' }));
    expect(archive.getAllByRole('link').map((link) => link.getAttribute('href'))).toEqual([
      '/category/games', '/category/games?week=2026-11-16', '/category/games?week=2026-11-09',
    ]);
    expect(archive.getAllByRole('link')[1]).toHaveAttribute('aria-current', 'page');
    await userEvent.click(archive.getAllByRole('link')[2]);
    expect(await screen.findByText('Другая неделя')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Предыдущая неделя' })).toBeDisabled();
    expect(document.querySelector('link[rel="canonical"]').href)
      .toBe('https://vcharte.com/category/games?week=2026-11-09');
  });
});

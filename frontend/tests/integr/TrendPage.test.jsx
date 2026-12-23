import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, fireEvent, render, screen } from '@testing-library/react';
import { Link, MemoryRouter, Routes, Route } from 'react-router-dom';
import DetailPage from '../../src/pages/DetailPage'; 

global.fetch = vi.fn();

describe('Интеграционный тест: Страница детального просмотра тренда', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    delete window.__VCHARTE_INITIAL_DATA__;
  });

  it('сохраняет SSR-данные при ошибке API и загружает другой тренд при SPA-переходе', async () => {
    const trend = { key: '123', title: 'Первый тренд', sphere: 'music', rank: 1, history: [] };
    window.__VCHARTE_INITIAL_DATA__ = { 'trend:123': trend };
    global.fetch.mockRejectedValueOnce(new Error('API unavailable'));
    global.fetch.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ ...trend, key: '456', title: 'Второй тренд' }),
    });

    await act(async () => {
      render(
        <MemoryRouter initialEntries={['/trend/123']}>
          <Link to="/trend/456">Открыть второй</Link>
          <Routes>
            <Route path="/trend/:id" element={<DetailPage />} />
          </Routes>
        </MemoryRouter>
      );
    });
    expect(screen.getByRole('heading', { name: 'Первый тренд' })).toBeInTheDocument();
    fireEvent.click(screen.getByText('Открыть второй'));
    expect(await screen.findByRole('heading', { name: 'Второй тренд' })).toBeInTheDocument();
    expect(global.fetch.mock.calls.map(([url]) => url)).toEqual(['/api/v1/trends/123', '/api/v1/trends/456']);
  });

  it.each([
    { ok: false, status: 404 },
    { ok: true, status: 200, json: async () => null },
  ])('сохраняет данные выбранной недели после ответа API %j', async (response) => {
    const trend = { key: '123', title: 'Архивный тренд', sphere: 'music', rank: 7, history: [] };
    window.__VCHARTE_INITIAL_DATA__ = { 'trend:123:2026-11-16': trend };
    global.fetch.mockResolvedValueOnce(response);

    await act(async () => {
      render(
        <MemoryRouter initialEntries={['/trend/123?week=2026-11-16']}>
          <Routes><Route path="/trend/:id" element={<DetailPage />} /></Routes>
        </MemoryRouter>
      );
    });

    expect(global.fetch).toHaveBeenCalledWith('/api/v1/trends/123?week=2026-11-16', expect.anything());
    expect(screen.getByRole('heading', { name: 'Архивный тренд' })).toBeInTheDocument();
    expect(screen.queryByText('Тренд не найден')).not.toBeInTheDocument();
  });

  it('должен загружать данные тренда по ID и отображать заголовок', async () => {
    global.fetch.mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({
        key: '123',
        title: 'Тестовый Тренд',
        subtitle: 'Описание тренда',
        sphere: 'music', 
        rank: 1,
        history: [{ weekStart: '2026-11-16', rank: 1 }]
      }),
    });

    render(
      <MemoryRouter initialEntries={['/trend/123']}>
        <Routes>
          <Route path="/trend/:id" element={<DetailPage />} />
        </Routes>
      </MemoryRouter>
    );

    const trendTitle = await screen.findByText('Тестовый Тренд');
    expect(trendTitle).toBeInTheDocument();

    expect(global.fetch).toHaveBeenCalledWith(
      expect.stringContaining('/api/v1/trends/123'), 
      expect.anything()
    );
  });

  it('различает последнее место выбывшего тренда и место за выбранную неделю', async () => {
    const history = [
      { weekStart: '2026-11-16', rank: 84 },
      { weekStart: '2026-11-23', rank: 86 },
      { weekStart: '2026-11-30', rank: null },
    ];
    const item = { key: '123', title: 'Knightica', sphere: 'games', history, weeks: 2, peak: 84 };
    global.fetch.mockResolvedValueOnce({ ok: true, json: async () => ({ ...item, ...history[1] }) })
      .mockResolvedValueOnce({ ok: true, json: async () => ({ ...item, ...history[0] }) });
    render(
      <MemoryRouter initialEntries={['/trend/123']}>
        <Routes><Route path="/trend/:id" element={<DetailPage />} /></Routes>
      </MemoryRouter>
    );
    expect(await screen.findByText('Сейчас вне чарта')).toBeInTheDocument();
    expect(screen.getByText('Последняя позиция за 23–29 ноября 2026')).toBeInTheDocument();
    expect(screen.queryByText('Текущая позиция')).not.toBeInTheDocument();
    expect(document.querySelector('meta[name="description"]').content).toContain('последняя позиция за 23–29 ноября 2026 — #86');
    fireEvent.click(screen.getByRole('button', { name: 'Предыдущая неделя' }));
    expect(await screen.findByText('Позиция за 16–22 ноября 2026')).toBeInTheDocument();
    expect(screen.getByText('Сейчас вне чарта')).toBeInTheDocument();
    expect(document.querySelector('meta[name="description"]').content).toContain('позиция за 16–22 ноября 2026 — #84');
  });

  it('должен показывать ошибку, если тренд не найден', async () => {
    global.fetch.mockResolvedValue({
      ok: false,
      status: 404,
    });

    render(
      <MemoryRouter initialEntries={['/trend/999']}>
        <Routes>
          <Route path="/trend/:id" element={<DetailPage />} />
        </Routes>
      </MemoryRouter>
    );

    const errorMessage = await screen.findByText('Тренд не найден'); 
    expect(errorMessage).toBeInTheDocument();
  });
});

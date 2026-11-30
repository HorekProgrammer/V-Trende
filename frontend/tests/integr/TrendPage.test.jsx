import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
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

    render(
      <MemoryRouter initialEntries={['/trend/123']}>
        <Link to="/trend/456">Открыть второй</Link>
        <Routes>
          <Route path="/trend/:id" element={<DetailPage />} />
        </Routes>
      </MemoryRouter>
    );
    expect(screen.getByRole('heading', { name: 'Первый тренд' })).toBeInTheDocument();
    await vi.waitFor(() => expect(global.fetch).toHaveBeenCalledTimes(1));
    expect(screen.getByRole('heading', { name: 'Первый тренд' })).toBeInTheDocument();
    fireEvent.click(screen.getByText('Открыть второй'));
    expect(await screen.findByRole('heading', { name: 'Второй тренд' })).toBeInTheDocument();
    expect(global.fetch.mock.calls.map(([url]) => url)).toEqual(['/api/v1/trends/123', '/api/v1/trends/456']);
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

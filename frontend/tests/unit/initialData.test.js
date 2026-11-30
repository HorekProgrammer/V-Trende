import { describe, it, expect } from 'vitest';
import { apiFailureResult, categoryDataKey, homeFeedKey, initialApiResult, trendDataKey } from '../../src/api/initialData.js';

describe('initialData (Кэш и SSR)', () => {
  it('должен возвращать встроенные данные как начальный результат', () => {
    const feed = { weekStart: '2026-11-16', global: [{ title: 'Лидер' }] };
    expect(initialApiResult('/feed', { homeFeed: feed }, homeFeedKey)).toEqual({
      path: '/feed',
      data: feed,
      error: null,
    });
  });

  it('должен выбирать данные по типу, категории, ID и неделе', () => {
    const category = { items: [{ title: 'Игра' }] };
    const trend = { title: 'Игра', rank: 1 };
    const data = {
      'category:games': category,
      'trend:42': trend,
      'trend:42:2026-11-16': { ...trend, rank: 2 },
    };
    const categoryPath = '/categories/games/trends?sort=popular&limit=100';
    expect(initialApiResult(categoryPath, data, categoryDataKey('games', 'popular')).data).toEqual(category);
    expect(initialApiResult(categoryPath, data, categoryDataKey('games', 'new')).data).toBeNull();
    expect(initialApiResult(categoryPath, data, categoryDataKey('games', 'popular', '2026-11-16')).data).toBeNull();
    expect(initialApiResult('/trends/42', data, trendDataKey('42')).data).toEqual(trend);
    expect(initialApiResult('/trends/42?week=2026-11-16', data, trendDataKey('42', '2026-11-16')).data.rank).toBe(2);
    expect(initialApiResult('/trends/43', data, trendDataKey('43')).data).toBeNull();
  });

  it('должен сохранять старые данные при ошибке сети', () => {
    const feed = { weekStart: '2026-11-16', global: [{ title: 'Лидер' }] };
    const current = { path: '/feed', data: feed, error: null };
    expect(apiFailureResult(current, '/feed', new Error('network unavailable'))).toBe(current);
  });

  it('должен возвращать ошибку, если резервных данных нет', () => {
    const error = new Error('network unavailable');
    expect(apiFailureResult({ path: null, data: null, error: null }, '/feed', error)).toEqual({
      path: '/feed',
      data: null,
      error,
    });
  });
});

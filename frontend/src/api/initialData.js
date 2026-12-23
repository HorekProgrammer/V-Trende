export const homeFeedKey = 'homeFeed';
export const publishedWeeksKey = (category) => `publishedWeeks:${category}`;

export const categoryDataKey = (category, sort, week) =>
  sort === 'popular' ? `category:${category}${week ? `:${week}` : ''}` : null;

export const trendDataKey = (id, week) =>
  `trend:${id}${week ? `:${week}` : ''}`;

export function initialApiResult(path, initialData, key) {
  const data = key == null ? null : initialData?.[key];
  return data
    ? { path, data, error: null }
    : { path: null, data: null, error: null };
}


export function apiFailureResult(current, path, error) {
  if (current.path === path && current.data) return current;
  return { path, data: null, error };
}

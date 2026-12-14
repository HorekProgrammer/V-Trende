const MONTHS = 
[
  'января', 'февраля', 'марта', 'апреля', 'мая', 'июня',
  'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря',
];

export function formatWeek(iso, withYear = false)
{
  if (!iso) return '';
  const start = new Date(`${iso}T00:00:00`);
  const end = new Date(start);
  end.setDate(end.getDate() + 6);

  const endYear = withYear ? ` ${end.getFullYear()}` : '';
  const startYear = withYear && start.getFullYear() !== end.getFullYear() ? ` ${start.getFullYear()}` : '';
  if (start.getMonth() === end.getMonth())
  {
    return `${start.getDate()}–${end.getDate()} ${MONTHS[end.getMonth()]}${endYear}`;
  }
  return `${start.getDate()} ${MONTHS[start.getMonth()]}${startYear} – ${end.getDate()} ${MONTHS[end.getMonth()]}${endYear}`;
}

export function formatDate(iso) 
{
  if (!iso) return '';
  const [y, m, d] = iso.split('-');
  return `${d}/${m}/${y.slice(2)}`;
}

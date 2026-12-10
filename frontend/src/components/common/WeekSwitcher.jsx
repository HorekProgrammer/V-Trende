
import { formatWeek } from '../../utils/dates';
import { Link } from 'react-router-dom';
import './WeekSwitcher.css';

function Chevron({ dir }) 
{
  return (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" aria-hidden="true">
      <path
        d={dir === 'left' ? 'M15 6l-6 6 6 6' : 'M9 6l6 6-6 6'}
        stroke="currentColor"
        strokeWidth="2.4"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

function WeekArrow({ direction, week, onSelect, weekHref }) {
  const label = direction === 'left' ? 'Предыдущая неделя' : 'Следующая неделя';
  const icon = <Chevron dir={direction} />;
  if (week && weekHref) {
    return <Link className="week-arrow" to={weekHref(week)} aria-label={label}>{icon}</Link>;
  }
  return (
    <button type="button" className="week-arrow" disabled={!week} aria-label={label}
      onClick={() => onSelect(week)}>
      {icon}
    </button>
  );
}

export default function WeekSwitcher({ weeks, value, onChange, weekHref })
{
  if (!weeks || weeks.length === 0) return null;

  const current = value && weeks.includes(value) ? value : weeks[0];
  const index = weeks.indexOf(current);
  const older = weeks[index + 1];
  const newer = weeks[index - 1];

  const select = (week) => onChange(week === weeks[0] ? null : week);

  return (
    <div className="week-switcher">
      <WeekArrow direction="left" week={older} onSelect={select} weekHref={weekHref} />

      <span className="week-label">
        Неделя: {formatWeek(current)}
      </span>

      <WeekArrow direction="right" week={newer} onSelect={select} weekHref={weekHref} />
    </div>
  );
}

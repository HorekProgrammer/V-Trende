import { useEffect, useMemo, useState } from 'react';
import { apiGet } from './client';
import { apiFailureResult, initialApiResult } from './initialData';


export function useApi(path, initialKey = null, { revalidateInitial = true } = {})
{
  const initial = useMemo(
    () => initialApiResult(path, window.__VCHARTE_INITIAL_DATA__, initialKey),
    [path, initialKey],
  );
  const hasInitial = initial.path === path && initial.data !== null;
  const [result, setResult] = useState(initial);

  useEffect(() => {
    if (!path || (hasInitial && !revalidateInitial)) return undefined;

    const controller = new AbortController();
    apiGet(path, controller.signal)
      .then((data) => {
        if (!controller.signal.aborted) setResult({ path, data, error: null });
      })
      .catch((error) => {
        if (controller.signal.aborted || error.name === 'AbortError') return;
        setResult((current) => apiFailureResult(current.path === path ? current : initial, path, error));
      });

    return () => controller.abort();
  }, [path, initial, hasInitial, revalidateInitial]);

  const visible = result.path !== path && hasInitial ? initial : result;
  const ready = visible.path === path;
  return {
    data: visible.data,
    error: ready ? visible.error : null,
    loading: Boolean(path) && !ready,
  };
}

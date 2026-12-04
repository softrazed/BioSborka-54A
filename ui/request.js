function errorText(data, status) {
  const detail = data?.detail;
  if (status >= 500) return 'Сервис временно недоступен. Повторите попытку.';
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) return 'Проверьте обязательные поля и допустимые значения.';
  return 'Не удалось получить данные. Повторите попытку.';
}

export async function api(path, {timeout = 15000, signal, ...options} = {}) {
  const timer = AbortSignal.timeout(timeout);
  const requestSignal = signal ? AbortSignal.any([signal, timer]) : timer;
  try {
    const response = await fetch('/api' + path, {...options, signal:requestSignal});
    const hasJSON = response.headers.get('Content-Type')?.includes('application/json');
    const data = hasJSON ? await response.json() : null;
    if (!response.ok) {
      const error = new Error(errorText(data, response.status));
      error.status = response.status;
      throw error;
    }
    return data;
  } catch (error) {
    if (signal?.aborted) throw error;
    if (timer.aborted) throw new Error('Время ожидания истекло. Повторите попытку.');
    if (error instanceof TypeError || error instanceof SyntaxError) {
      throw new Error('Не удалось связаться с сервисом. Повторите попытку.');
    }
    throw error;
  }
}

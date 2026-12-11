export function apiErrorMessage(error: unknown): string {
  if (error && typeof error === 'object' && 'data' in error) {
    const data = error.data;
    if (data && typeof data === 'object' && 'detail' in data) {
      if (typeof data.detail === 'string') return data.detail;
      if (Array.isArray(data.detail)) return 'Сервер отклонил запрос. Проверьте, что загружены ВКР и методичка.';
    }
    if (data && typeof data === 'object' && 'message' in data && typeof data.message === 'string') return data.message;
  }
  if (error && typeof error === 'object' && 'status' in error && error.status === 'TIMEOUT_ERROR') return 'Сервер не ответил вовремя. Повторите запрос.';
  return 'Не удалось связаться с сервисом. Попробуйте ещё раз.';
}

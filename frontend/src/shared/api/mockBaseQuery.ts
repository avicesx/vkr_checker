import type { BaseQueryFn, FetchArgs, FetchBaseQueryError } from '@reduxjs/toolkit/query';
import { universities } from '../../data/catalog';
import type { CheckStatus } from '../../entities/check/types';
const jobs = new Map<string, { started: number; fail: boolean }>();
const error = (status: number, message: string) => ({ error: { status, data: { message } } });
export const mockBaseQuery: BaseQueryFn<string | FetchArgs, unknown, FetchBaseQueryError> = async (arg, api) => {
  const request = typeof arg === 'string' ? { url: arg } : arg;
  if (api.signal.aborted) return error(499, 'Запрос отменён.');
  if (request.url === 'universities') return { data: universities };
  if (request.url === 'checks' && request.method === 'POST') {
    const aborted = await new Promise<boolean>(resolve => {
      const onAbort = () => { clearTimeout(timer); resolve(true); };
      const timer = setTimeout(() => { api.signal.removeEventListener('abort', onAbort); resolve(false); }, 400);
      api.signal.addEventListener('abort', onAbort, { once: true });
    });
    if (aborted) return error(499, 'Запрос отменён.');
    const now = Date.now();
    for (const [id, job] of jobs) if (now - job.started > 60_000) jobs.delete(id);
    const id = crypto.randomUUID();
    jobs.set(id, { started: now, fail: request.headers instanceof Headers && request.headers.get('X-Demo-Fail') === 'true' });
    return { data: { id, status: 'uploaded', created_at: new Date(now).toISOString() } };
  }
  if (request.url.startsWith('checks/')) {
    const id = request.url.slice('checks/'.length);
    const job = jobs.get(id);
    if (!job) return error(404, 'Проверка не найдена. Запустите её повторно.');
    const progress = Math.min(100, Math.floor((Date.now() - job.started) / 30));
    const data: CheckStatus = { id, created_at: new Date(job.started).toISOString(), progress, status: progress < 100 ? 'processing' : job.fail ? 'failed' : 'completed',
      message: progress < 100 ? undefined : job.fail ? 'Не удалось завершить проверку. Попробуйте ещё раз.' : 'Тестовая проверка завершена. Анализ документа не выполнялся.' };
    return { data };
  }
  return error(404, 'Неизвестный запрос.');
};
